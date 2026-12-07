#!/usr/bin/env python3
'''	An HTTP/1.1 proxy that the fault tests put between the Orthanc instances and the store (or another
	backend). Requests from the client are framed: each one is read through the end of its headers before
	anything is decided about it, its body is forwarded by `Content-Length` or chunked framing, and the
	next request on a persistent connection is framed in turn. Responses are forwarded as they arrive.

	Before each request is forwarded, the mode is read from a file:

	*	`pass`: forward;
	*	`slow <seconds>`: wait before forwarding each request;
	*	`hang`: hold every request until the mode changes;
	*	`hang <text> ...`: hold only the requests whose request line and headers contain one of the texts,
		for example `DELETE+/bucket/key` (a `+` stands for a space; `a&b` needs both `a` and `b`, and `!a`
		needs `a` absent: `DELETE+/bucket/key&!Boto3` holds the deletion of one key by any client but the
		Python SDK). `peer:<address>` needs the request to come from that client address, so that one
		instance's requests can be held while the others pass. A held request is checked again as the
		mode changes;
	*	`reset`: close connections as their next request arrives; `reset <text> ...` only those whose
		request matches, as for `hang`;
	*	`deny <status> <text> ...`: answer the matching requests with that status and an empty body, without
		forwarding them, keeping the connection open: a definite failure, that a client reports at once
		where it retries a reset connection (the Google Cloud C++ client retries one for minutes). A 3xx
		status carries `Location:` the request's own target, a redirect a client may follow;
	*	`refuse`: close new connections at once.

	With a log path it creates the log at start and appends one line per request, written once, when the
	request's headers are complete: `<epoch seconds> <client address> <request line> | <user agent>`. A
	request whose headers or body framing cannot be read is logged as `<epoch seconds> <client address> MALFORMED
	<reason>` and its connection is closed; a test that reads the log treats such a line as failed evidence.
	A held request whose client gives up (closes its connection) is logged when the proxy sees it, as
	`<epoch seconds> <client address> ABANDONED <seconds held> <request line> | <user agent>`, so that a
	test can tell how long the client waited before its own timeout ended the request. A held request
	that is forwarded when the hold ends is logged then, as `<epoch seconds> <client address> RELEASED
	<seconds held> <request line> | <user agent>`: the time it reached the backend.
	A denied request is logged as `<epoch seconds> <client address> DENIED <status> <request line> | <user
	agent>`.

	    faultproxy.py <listen port> <target host> <target port> <mode file> [<log file>]
'''
import select, socket, sys, threading, time

MAX_HEAD = 65536


class ClientClosed(Exception):
	'''	The client closed its connection before its request's body ended: it gave up, the request is
		not malformed
	'''


class Malformed(Exception):
	pass


class Reader(object):
	'''	Buffered reads from a client socket, so that a request split across packets, or several requests
		in one packet, are framed alike
	'''
	def __init__(self, sock):
		self.sock, self.buf = sock, b''

	def fill(self):
		chunk = self.sock.recv(65536)
		if not chunk:
			return False
		self.buf += chunk
		return True

	def head(self):
		'''	@returns the request line and headers through the blank line, or None at a clean end of the connection
		'''
		while b'\r\n\r\n' not in self.buf:
			if len(self.buf) > MAX_HEAD:
				raise Malformed('headers longer than %d bytes' % MAX_HEAD)
			if not self.fill():
				if self.buf.strip():
					raise Malformed('connection closed inside the headers')
				return None
		end = self.buf.index(b'\r\n\r\n') + 4
		head, self.buf = self.buf[:end], self.buf[end:]
		return head

	def exactly(self, n):
		'''	Yields the next `n` bytes as they arrive
		'''
		while n > 0:
			if not self.buf and not self.fill():
				raise ClientClosed('connection closed inside the body')
			part, self.buf = self.buf[:n], self.buf[n:]
			n -= len(part)
			yield part

	def line(self):
		while b'\r\n' not in self.buf:
			if len(self.buf) > MAX_HEAD:
				raise Malformed('chunk size line not terminated')
			if not self.fill():
				raise ClientClosed('connection closed inside a chunked body')
		end = self.buf.index(b'\r\n') + 2
		line, self.buf = self.buf[:end], self.buf[end:]
		return line

	def chunked(self):
		'''	Yields a chunked body, framing included, through its last chunk and trailers
		'''
		while True:
			size_line = self.line()
			yield size_line
			try:
				size = int(size_line.split(b';', 1)[0].strip(), 16)
			except ValueError:
				raise Malformed('invalid chunk size')
			if size == 0:
				while True:
					trailer = self.line()
					yield trailer
					if trailer == b'\r\n':
						return
			for part in self.exactly(size + 2):
				yield part


def parse(head):
	'''	@returns (request line, {lower-case header name: value})
	'''
	lines = head[:-4].split(b'\r\n')
	request = lines[0].decode('latin-1')
	parts = request.split(' ')
	if len(parts) != 3 or not parts[2].startswith('HTTP/'):
		raise Malformed('invalid request line %r' % request[:120])
	headers = {}
	for h in lines[1:]:
		name, sep, value = h.partition(b':')
		if not sep:
			raise Malformed('invalid header line %r' % h[:120])
		headers[name.strip().lower().decode('latin-1')] = value.strip().decode('latin-1')
	return request, headers


def body(reader, headers):
	if 'chunked' in headers.get('transfer-encoding', '').lower():
		return reader.chunked()
	length = headers.get('content-length')
	if length is None:
		return iter(())
	try:
		n = int(length)
	except ValueError:
		raise Malformed('invalid Content-Length %r' % length)
	return reader.exactly(n)


def closed(sock, reader):
	'''	True when the client has closed its connection. What it sent meanwhile (a body after `Expect:
		100-continue`, the next request) is kept in the reader's buffer, so that a close behind it is seen
	'''
	try:
		while True:
			readable, _, _ = select.select([sock], [], [], 0)
			if not readable:
				return False
			chunk = sock.recv(65536)
			if not chunk:
				return True
			reader.buf += chunk
	except (OSError, ValueError):            # ValueError: the socket was closed meanwhile
		return True


def matches(m, head, verb, peer=None):
	if m[0] != verb:
		return False
	if len(m) == 1:
		return True

	def part(p):
		negate, p = p.startswith('!'), p.lstrip('!')
		found = (peer == p[5:]) if p.startswith('peer:') else (p.replace('+', ' ').encode() in head)
		return not found if negate else found
	return any(all(part(p) for p in t.split('&')) for t in m[1:])


class Proxy(object):
	def __init__(self, host, port, mode_path, log_path=None):
		self.host, self.port, self.mode_path, self.log_path = host, port, mode_path, log_path
		self.log_lock = threading.Lock()
		if log_path:
			open(log_path, 'a').close()

	def mode(self):
		try:
			with open(self.mode_path) as f:
				return f.read().split() or ['pass']
		except OSError:
			return ['pass']

	def log(self, peer, text):
		if self.log_path:
			with self.log_lock, open(self.log_path, 'a') as f:
				f.write('%.6f %s %s\n' % (time.time(), peer, text))

	@staticmethod
	def close(*socks):
		for s in socks:
			try:
				s.shutdown(socket.SHUT_RDWR)
			except OSError:
				pass
			s.close()

	def requests(self, client, upstream, peer):
		'''	Frames the client's requests, decides on each, and forwards it
		'''
		reader = Reader(client)
		try:
			while True:
				try:
					head = reader.head()
					if head is None:
						break
					request, headers = parse(head)
				except Malformed as err:
					self.log(peer, 'MALFORMED %s' % err)
					break
				self.log(peer, '%s | %s' % (request, headers.get('user-agent', '')))
				m, held = self.mode(), time.time()
				while matches(m, head, 'hang', peer):
					if closed(client, reader):
						self.log(peer, 'ABANDONED %.3f %s | %s' % (time.time() - held, request, headers.get('user-agent', '')))
						return
					time.sleep(0.05)
					m = self.mode()
				if time.time() - held > 0.1:
					self.log(peer, 'RELEASED %.3f %s | %s' % (time.time() - held, request, headers.get('user-agent', '')))
				if m[0] == 'slow':
					time.sleep(float(m[1]))
				elif m[0] == 'refuse' or matches(m, head, 'reset', peer):
					break
				elif m[0] == 'deny' and len(m) > 2 and matches(['deny'] + m[2:], head, 'deny', peer):
					# A client waiting for 100-continue is answered at once and the connection closed, as
					# a server may; otherwise the body is read first and the connection kept
					waiting = '100-continue' in headers.get('expect', '').lower()
					if not waiting:
						try:
							for _ in body(reader, headers):
								pass
						except ClientClosed:
							self.log(peer, 'ABANDONED %.3f %s | %s' % (time.time() - held, request, headers.get('user-agent', '')))
							break
						except Malformed as err:
							self.log(peer, 'MALFORMED %s' % err)
							break
					self.log(peer, 'DENIED %s %s | %s' % (m[1], request, headers.get('user-agent', '')))
					target = request.split(' ')[1] if len(request.split(' ')) > 2 else '/'
					location = 'Location: %s\r\n' % target if m[1].startswith('3') else ''
					close = 'Connection: close\r\n' if waiting else ''
					client.sendall(('HTTP/1.1 %s Denied\r\n%s%sContent-Length: 0\r\nContent-Type: text/plain\r\n\r\n' % (m[1], location, close)).encode())
					if waiting:
						break
					continue
				upstream.sendall(head)
				try:
					for part in body(reader, headers):
						upstream.sendall(part)
				except ClientClosed:
					self.log(peer, 'ABANDONED %.3f %s | %s' % (time.time() - held, request, headers.get('user-agent', '')))
					break
				except Malformed as err:
					self.log(peer, 'MALFORMED %s' % err)
					break
		except OSError:
			pass
		finally:
			self.close(client, upstream)

	def responses(self, upstream, client):
		try:
			while True:
				chunk = upstream.recv(65536)
				if not chunk:
					break
				client.sendall(chunk)
		except OSError:
			pass
		finally:
			self.close(upstream, client)

	def serve(self, server):
		while True:
			client, address = server.accept()
			if self.mode()[0] == 'refuse':
				self.close(client)
				continue
			try:
				upstream = socket.create_connection((self.host, self.port), timeout=10)
				upstream.settimeout(None)
			except OSError:
				self.close(client)
				continue
			threading.Thread(target=self.requests, args=(client, upstream, address[0]), daemon=True).start()
			threading.Thread(target=self.responses, args=(upstream, client), daemon=True).start()


def listen(port, host='0.0.0.0'):
	server = socket.socket()
	server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
	server.bind((host, port))
	server.listen(256)
	return server


def main(argv):
	listen_port, host, port, mode_path = int(argv[1]), argv[2], int(argv[3]), argv[4]
	Proxy(host, port, mode_path, argv[5] if len(argv) > 5 else None).serve(listen(listen_port))


if __name__ == '__main__':
	main(sys.argv)
