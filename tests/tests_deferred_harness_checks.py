'''	Checks of the evidence the load and fault tests rely on (oak-tree/medical-imaging/sonador-ftests#5).
	They need no deployment: the store proxy runs in this process against a local socket server, and the
	store and load inputs are synthetic.
'''
import json, os, socket, tempfile, threading, time, unittest

from tests import faultproxy
from tests.deferred_harness import Deployment, parse_starts


class Upstream(object):
	'''	A backend that records the bytes it receives and answers nothing
	'''
	def __init__(self):
		self.server = faultproxy.listen(0, '127.0.0.1')
		self.port = self.server.getsockname()[1]
		self.received = b''
		self.lock = threading.Lock()
		threading.Thread(target=self.accept, daemon=True).start()

	def accept(self):
		while True:
			try:
				conn, _ = self.server.accept()
			except OSError:
				return
			threading.Thread(target=self.read, args=(conn,), daemon=True).start()

	def read(self, conn):
		while True:
			try:
				chunk = conn.recv(65536)
			except OSError:
				return
			if not chunk:
				return
			with self.lock:
				self.received += chunk

	def bytes(self):
		with self.lock:
			return self.received


class ProxyFraming(unittest.TestCase):
	def setUp(self):
		self.dir = tempfile.mkdtemp()
		self.mode_path, self.log_path = os.path.join(self.dir, 'mode'), os.path.join(self.dir, 'log')
		self.set('pass')
		self.upstream = Upstream()
		proxy = faultproxy.Proxy('127.0.0.1', self.upstream.port, self.mode_path, self.log_path)
		server = faultproxy.listen(0, '127.0.0.1')
		self.port = server.getsockname()[1]
		threading.Thread(target=proxy.serve, args=(server,), daemon=True).start()

	def set(self, mode):
		with open(self.mode_path, 'w') as f:
			f.write(mode)

	def connect(self):
		return socket.create_connection(('127.0.0.1', self.port))

	def send(self, conn, *parts):
		for p in parts:
			conn.sendall(p)
			time.sleep(0.05)

	def until(self, condition, timeout=5):
		end = time.time() + timeout
		while time.time() < end:
			if condition():
				return True
			time.sleep(0.02)
		return False

	def test_a_request_line_split_inside_its_method_is_recorded_once_and_forwarded_whole(self):
		request = b'DELETE /bucket/key HTTP/1.1\r\nHost: store\r\nUser-Agent: aws-sdk-cpp/1\r\n\r\n'
		conn = self.connect()
		self.send(conn, request[:2], request[2:9], request[9:40], request[40:])
		self.assertTrue(self.until(lambda: self.upstream.bytes() == request))
		starts = parse_starts(self.log_path)
		self.assertEqual([(s[2], s[3]) for s in starts], [('DELETE /bucket/key HTTP/1.1', 'aws-sdk-cpp/1')])

	def test_requests_on_one_connection_are_each_recorded_once_and_a_body_like_a_request_is_not(self):
		fake = b'GET /not-a-request HTTP/1.1\r\nHost: x\r\n\r\n'
		first = b'PUT /bucket/a HTTP/1.1\r\nHost: store\r\nContent-Length: %d\r\n\r\n' % len(fake) + fake
		second = b'HEAD /bucket/b HTTP/1.1\r\nHost: store\r\n\r\n'
		chunked = (b'POST /bucket?delete HTTP/1.1\r\nHost: store\r\nTransfer-Encoding: chunked\r\n\r\n'
			b'5\r\nGET /\r\n0\r\n\r\n')
		third = b'GET /bucket/c HTTP/1.1\r\nHost: store\r\n\r\n'
		conn = self.connect()
		self.send(conn, first + second[:7], second[7:] + chunked + third)
		expected = first + second + chunked + third
		self.assertTrue(self.until(lambda: self.upstream.bytes() == expected))
		self.assertEqual([s[2] for s in parse_starts(self.log_path)],
			['PUT /bucket/a HTTP/1.1', 'HEAD /bucket/b HTTP/1.1', 'POST /bucket?delete HTTP/1.1', 'GET /bucket/c HTTP/1.1'])

	def test_the_sdk_exclusion_reads_a_user_agent_that_arrives_in_a_later_fragment(self):
		self.set('hang DELETE+/bucket/key&!Boto3')
		sdk = b'DELETE /bucket/key HTTP/1.1\r\nHost: store\r\nUser-Agent: Boto3/1.44\r\n\r\n'
		conn = self.connect()
		self.send(conn, sdk[:30], sdk[30:])
		self.assertTrue(self.until(lambda: self.upstream.bytes() == sdk), "the SDK's request was held")

		native = b'DELETE /bucket/key HTTP/1.1\r\nHost: store\r\nUser-Agent: aws-sdk-cpp/1\r\n\r\n'
		other = self.connect()
		self.send(other, native[:30], native[30:])
		time.sleep(0.5)
		self.assertEqual(self.upstream.bytes(), sdk, "the native client's request was not held")
		self.set('pass')
		self.assertTrue(self.until(lambda: self.upstream.bytes() == sdk + native))

	def test_a_denied_request_is_answered_by_the_proxy_and_the_next_one_on_its_connection_is_forwarded(self):
		from tests.deferred_harness import parse_abandoned
		self.set('deny 403 DELETE+/bucket/key&!Boto3')
		native = b'DELETE /bucket/key HTTP/1.1\r\nHost: store\r\nUser-Agent: gl-cpp/2\r\nContent-Length: 3\r\n\r\nabc'
		after = b'GET /bucket/other HTTP/1.1\r\nHost: store\r\nUser-Agent: gl-cpp/2\r\n\r\n'
		conn = self.connect()
		conn.settimeout(5)
		self.send(conn, native)
		self.assertTrue(conn.recv(4096).startswith(b'HTTP/1.1 403 '))
		self.send(conn, after)
		self.assertTrue(self.until(lambda: self.upstream.bytes() == after), 'the denied request reached the backend, or the next did not')
		denied = parse_abandoned(self.log_path, kind='DENIED')
		self.assertEqual([(d[2], d[3]) for d in denied], [(403, 'DELETE /bucket/key HTTP/1.1')])
		self.assertEqual([s[2] for s in parse_starts(self.log_path)], ['DELETE /bucket/key HTTP/1.1', 'GET /bucket/other HTTP/1.1'])

		sdk = b'DELETE /bucket/key HTTP/1.1\r\nHost: store\r\nUser-Agent: Boto3/1.44\r\n\r\n'
		self.send(self.connect(), sdk)
		self.assertTrue(self.until(lambda: self.upstream.bytes() == after + sdk), "the SDK's request was denied")

	def test_a_denied_redirect_points_back_at_the_request(self):
		self.set('deny 307 POST+/bucket?delete')
		conn = self.connect()
		conn.settimeout(5)
		self.send(conn, b'POST /bucket?delete HTTP/1.1\r\nHost: store\r\nUser-Agent: aws-sdk-cpp/1\r\nContent-Length: 0\r\n\r\n')
		answer = conn.recv(4096)
		self.assertTrue(answer.startswith(b'HTTP/1.1 307 '), answer)
		self.assertIn(b'\r\nLocation: /bucket?delete\r\n', answer)
		self.assertEqual(self.upstream.bytes(), b'', 'the redirected request reached the backend')

	def test_a_denied_request_that_waits_for_100_continue_is_answered_at_once(self):
		from tests.deferred_harness import parse_abandoned
		self.set('deny 307 POST+/bucket?delete')
		conn = self.connect()
		conn.settimeout(5)
		started = time.time()
		self.send(conn, b'POST /bucket?delete HTTP/1.1\r\nHost: store\r\nExpect: 100-continue\r\nContent-Length: 3\r\n\r\n')
		answer = conn.recv(4096)
		self.assertLess(time.time() - started, 0.5, 'the answer waited for a body the client holds back')
		self.assertTrue(answer.startswith(b'HTTP/1.1 307 ') and b'Connection: close' in answer, answer)
		self.assertEqual(conn.recv(4096), b'', 'the connection was not closed')
		self.assertEqual(len(parse_abandoned(self.log_path, kind='DENIED')), 1)
		self.assertEqual(self.upstream.bytes(), b'')

	def test_a_held_request_whose_client_gives_up_is_recorded_with_the_time_it_was_held(self):
		from tests.deferred_harness import parse_abandoned
		self.set('hang HEAD+/bucket/k')
		conn = self.connect()
		self.send(conn, b'HEAD /bucket/k HTTP/1.1\r\nHost: store\r\nUser-Agent: Boto3/1.44\r\n\r\n')
		time.sleep(0.6)
		conn.close()
		self.assertTrue(self.until(lambda: parse_abandoned(self.log_path)))
		[(t, peer, held, line, agent)] = parse_abandoned(self.log_path)
		self.assertEqual((line, agent), ('HEAD /bucket/k HTTP/1.1', 'Boto3/1.44'))
		self.assertTrue(0.5 <= held <= 1.5, held)
		self.assertEqual(self.upstream.bytes(), b'', 'an abandoned request was forwarded')
		self.assertEqual(len(parse_starts(self.log_path)), 1)

	def test_a_peer_token_holds_one_client_and_lets_another_pass(self):
		self.assertTrue(faultproxy.matches(['hang', 'Boto3&peer:10.0.0.4'], b'GET / HTTP/1.1\r\nUser-Agent: Boto3\r\n\r\n', 'hang', '10.0.0.4'))
		self.assertFalse(faultproxy.matches(['hang', 'Boto3&peer:10.0.0.4'], b'GET / HTTP/1.1\r\nUser-Agent: Boto3\r\n\r\n', 'hang', '10.0.0.5'))
		self.assertTrue(faultproxy.matches(['hang', 'Boto3&!peer:10.0.0.4'], b'GET / HTTP/1.1\r\nUser-Agent: Boto3\r\n\r\n', 'hang', '10.0.0.5'))
		self.set('hang HEAD&peer:127.0.0.1')
		conn = self.connect()
		self.send(conn, b'HEAD /bucket/k HTTP/1.1\r\nHost: store\r\n\r\n')
		time.sleep(0.4)
		self.assertEqual(self.upstream.bytes(), b'', 'the request of the named client was not held')

	def test_a_held_request_reaches_the_backend_when_it_is_released(self):
		from tests.deferred_harness import FaultProxy
		self.set('hang POST')
		conn = self.connect()
		request = b'POST /bucket?delete HTTP/1.1\r\nHost: store\r\nContent-Length: 0\r\n\r\n'
		self.send(conn, request)
		time.sleep(0.5)
		released = time.time()
		self.set('pass')
		self.assertTrue(self.until(lambda: self.upstream.bytes() == request))
		proxy = FaultProxy({'mode': self.mode_path, 'log': self.log_path})
		[(t, peer, held, line, agent)] = proxy.released()
		self.assertGreaterEqual(held, 0.4)
		[(arrived, _, _, _)] = proxy.arrivals()
		self.assertGreaterEqual(arrived, released - 0.1, 'the arrival is not the end of the hold')
		self.assertLess(proxy.starts()[0][0], arrived)

	def test_a_client_that_sent_its_body_and_gave_up_is_seen_to_give_up(self):
		from tests.deferred_harness import parse_abandoned
		self.set('hang POST')
		conn = self.connect()
		self.send(conn, b'POST /bucket?delete HTTP/1.1\r\nHost: store\r\nExpect: 100-continue\r\nContent-Length: 5\r\n\r\n', b'hello')
		time.sleep(0.4)
		conn.close()
		self.assertTrue(self.until(lambda: parse_abandoned(self.log_path)), 'a close behind the body was not seen')
		self.assertEqual(self.upstream.bytes(), b'')

	def test_a_client_that_closes_inside_its_body_after_a_hold_is_abandoned_not_malformed(self):
		from tests.deferred_harness import parse_abandoned
		self.set('hang POST')
		conn = self.connect()
		self.send(conn, b'POST /bucket?delete HTTP/1.1\r\nHost: store\r\nContent-Length: 50\r\n\r\n', b'part')
		self.set('pass')                             # released while the body is incomplete
		time.sleep(0.2)
		conn.close()
		self.assertTrue(self.until(lambda: parse_abandoned(self.log_path)), 'the close inside the body was not recorded')
		self.assertNotIn('MALFORMED', open(self.log_path).read())
		self.assertEqual([s[2] for s in parse_starts(self.log_path)], ['POST /bucket?delete HTTP/1.1'])

	def test_a_request_that_cannot_be_framed_fails_the_evidence(self):
		conn = self.connect()
		self.send(conn, b'NOT A REQUEST\r\n\r\n')
		self.assertTrue(self.until(lambda: 'MALFORMED' in open(self.log_path).read()))
		with self.assertRaises(AssertionError):
			parse_starts(self.log_path)

	def test_a_missing_or_unreadable_log_is_not_zero_requests(self):
		with self.assertRaises(AssertionError):
			parse_starts(os.path.join(self.dir, 'absent'))
		path = os.path.join(self.dir, 'garbled')
		with open(path, 'w') as f:
			f.write('garbled line\n')
		with self.assertRaises(AssertionError):
			parse_starts(path)
		empty = os.path.join(self.dir, 'empty')
		open(empty, 'w').close()
		self.assertEqual(parse_starts(empty), [])


class StoreAbsence(unittest.TestCase):
	'''	Only a definite not-found answer is absence; a refused, failed or unreachable lookup is raised
	'''
	def deployment(self, error):
		class S3(object):
			def head_object(self, **kw):
				if error:
					raise error
		d = Deployment({'store': {'kind': 's3', 'bucket': 'b'}})
		d.s3 = lambda: S3()
		return d

	def test_not_found_is_absence_and_other_answers_are_raised(self):
		try:
			from botocore.exceptions import ClientError, EndpointConnectionError
		except ImportError:
			self.skipTest('needs botocore')
		err = lambda code, status: ClientError({'Error': {'Code': code}, 'ResponseMetadata': {'HTTPStatusCode': status}}, 'HeadObject')
		self.assertTrue(self.deployment(None).object_present('k'))
		self.assertFalse(self.deployment(err('404', 404)).object_present('k'))
		self.assertFalse(self.deployment(err('NoSuchKey', 404)).object_present('k'))
		for error in (err('AccessDenied', 403), err('InternalError', 500), err('SlowDown', 503), EndpointConnectionError(endpoint_url='http://store')):
			with self.subTest(type(error).__name__ + ' ' + str(getattr(error, 'response', {}).get('Error', {}).get('Code', ''))):
				with self.assertRaises(type(error)):
					self.deployment(error).object_present('k')



class LoadVerdict(unittest.TestCase):
	'''	A load case passes only on complete evidence measured against every limit it needs
	'''
	LIMITS = {'foreground_p95_seconds': 0.8, 'foreground_p99_seconds': 2.0, 'foreground_error_rate': 0.001,
		'max_job_age_seconds': 3600, 'max_running_jobs': 1, 'max_storage_requests_per_second': 100,
		'supported_deferred_requests_per_minute': 30}

	def op(self, count=50, p95=0.2, p99=0.4, errors=0.0):
		return {'count': count, 'p95_seconds': p95, 'p99_seconds': p99, 'error_rate': errors}

	def foreground(self, ops=None, **kw):
		from tests.deferred_load import FOREGROUND
		return {op: self.op(**kw) for op in (ops or FOREGROUND)}

	def jobs(self, state='purged', seconds=60):
		return [{'id': 'j1', 'state': state, 'seconds': seconds}]

	def growth(self):
		return {k: {'first': 0, 'last': 2, 'min': 0, 'max': 5} for k in ('open_jobs', 'pending_objects', 'running_jobs')}

	def judge(self, case, summary, limits, observations, samples=10, **kw):
		from tests.deferred_load import judge
		return judge(case, summary, limits, observations, samples=samples, **kw)

	def test_complete_evidence_passes_and_a_limit_exceeded_fails(self):
		obs = {'jobs': self.jobs(), 'running': 1}
		self.assertEqual(self.judge('large-series', self.foreground(), self.LIMITS, obs)[0], 'pass')
		self.assertEqual(self.judge('large-series', self.foreground(p95=1.5), self.LIMITS, obs)[0], 'fail')
		self.assertEqual(self.judge('large-series', self.foreground(), self.LIMITS, dict(obs, running=2))[0], 'fail')

	def test_without_limits_the_case_is_not_judged(self):
		self.assertEqual(self.judge('large-series', self.foreground(), None, {'jobs': self.jobs(), 'running': 1})[0], 'not-judged')

	def test_an_empty_foreground_summary_with_one_limit_cannot_pass(self):
		verdict, reasons = self.judge('large-series', {}, {'max_running_jobs': 1}, {'running': 0, 'jobs': self.jobs()})
		self.assertEqual(verdict, 'incomplete', reasons)

	def test_missing_running_samples_with_a_zero_storage_rate_cannot_pass(self):
		verdict, reasons = self.judge('several-instances', {}, self.LIMITS,
			{'jobs': self.jobs(), 'running': None, 'storage_rate': 0, 'storage_requests': 0}, samples=0)
		self.assertEqual(verdict, 'incomplete', reasons)

	def test_partial_or_invalid_limits_cannot_pass(self):
		obs = {'jobs': self.jobs(), 'running': 1}
		partial = {k: v for k, v in self.LIMITS.items() if k != 'foreground_p99_seconds'}
		self.assertEqual(self.judge('large-series', self.foreground(), partial, obs)[0], 'incomplete')
		for bad in ('fast', -1, True, None):
			with self.subTest(bad=bad):
				self.assertEqual(self.judge('large-series', self.foreground(), dict(self.LIMITS, foreground_p95_seconds=bad), obs)[0], 'incomplete')

	def test_failed_observations_cannot_pass(self):
		obs = {'jobs': self.jobs(), 'running': 1}
		cases = {
			'an operation measured too rarely': dict(summary=self.foreground(count=3)),
			'an operation missing': dict(summary=self.foreground(ops=('browse-studies',))),
			'a failed sample': dict(sample_failures=['OperationalError: too many clients']),
			'too few samples': dict(samples=1),
			'a user thread still running': dict(unfinished_threads=1),
			'an unfinished job': dict(observations=dict(obs, jobs=self.jobs(state='removing'))),
			'no jobs': dict(observations=dict(obs, jobs=[])),
		}
		for label, kw in cases.items():
			with self.subTest(label):
				summary = kw.pop('summary', self.foreground())
				observations = kw.pop('observations', obs)
				self.assertEqual(self.judge('large-series', summary, self.LIMITS, observations, **kw)[0], 'incomplete')

	def test_overload_without_state_samples_or_growth_cannot_pass(self):
		ops = ('browse-studies', 'browse-series', 'retrieve-instance', 'qido-studies', 'modify-label')
		obs = {'jobs': self.jobs(), 'offered_per_minute': 200.0, 'refused': 5, 'growth': self.growth()}
		self.assertEqual(self.judge('above-supported-load', self.foreground(ops=ops), self.LIMITS, obs)[0], 'pass')
		cases = {
			'no samples': dict(samples=0, observations=dict(obs, growth={})),
			'too few samples': dict(samples=2),
			'no growth': dict(observations=dict(obs, growth={})),
			'the open jobs not sampled': dict(observations=dict(obs, growth={'pending_objects': self.growth()['pending_objects']})),
		}
		for label, kw in cases.items():
			with self.subTest(label):
				observations = kw.pop('observations', obs)
				verdict, reasons = self.judge('above-supported-load', self.foreground(ops=ops), self.LIMITS, observations, **kw)
				self.assertEqual(verdict, 'incomplete', reasons)

	def test_non_finite_limits_and_measurements_cannot_pass(self):
		nan, inf = float('nan'), float('inf')
		obs = {'jobs': self.jobs(), 'running': 1}
		cases = {
			'a NaN limit': dict(limits=dict(self.LIMITS, foreground_p95_seconds=nan), summary=self.foreground(p95=100.0)),
			'an infinite limit': dict(limits=dict(self.LIMITS, max_job_age_seconds=inf)),
			'a NaN p95': dict(summary=self.foreground(p95=nan)),
			'an infinite error rate': dict(summary=self.foreground(errors=inf)),
			'a NaN running count': dict(observations=dict(obs, running=nan)),
			'a NaN job time': dict(observations=dict(obs, jobs=self.jobs(seconds=nan))),
		}
		for label, kw in cases.items():
			with self.subTest(label):
				verdict, reasons = self.judge('large-series', kw.get('summary', self.foreground()), kw.get('limits', self.LIMITS),
					kw.get('observations', obs))
				self.assertEqual(verdict, 'incomplete', reasons)

	def test_above_the_supported_load_needs_an_offered_rate_above_the_supported_rate(self):
		ops = ('browse-studies', 'browse-series', 'retrieve-instance', 'qido-studies', 'modify-label')
		obs = {'jobs': self.jobs(), 'offered_per_minute': 200.0, 'refused': 5, 'growth': self.growth()}
		self.assertEqual(self.judge('above-supported-load', self.foreground(ops=ops), self.LIMITS, obs)[0], 'pass')
		verdict, reasons = self.judge('above-supported-load', self.foreground(ops=ops), self.LIMITS, dict(obs, offered_per_minute=20.0))
		self.assertEqual(verdict, 'fail', reasons)
		self.assertEqual(self.judge('above-supported-load', self.foreground(ops=ops), self.LIMITS, dict(obs, offered_per_minute=None))[0], 'incomplete')
		# Zero refusals is a measurement: the case fails, it is not incomplete
		self.assertEqual(self.judge('above-supported-load', self.foreground(ops=ops), self.LIMITS, dict(obs, refused=0))[0], 'fail')



class FakeAdmin(object):
	'''	A stand-in for the Sonador admin site: a login with a CSRF cookie, an index that redirects an
		anonymous session, and a configuration page served only to the authorized user. `everything`
		replaces every answer with that status.
	'''
	FORM = ('<form><input type="hidden" name="csrfmiddlewaretoken" value="t">'
		'<input type="hidden" name="settings-TOTAL_FORMS" value="1"><input type="hidden" name="settings-INITIAL_FORMS" value="1">'
		'<input type="hidden" name="settings-0-Key" value="DeferredDelete.TakeoverHoldReleaseSeconds">'
		'<input type="number" name="settings-0-Value" value="3600"></form>')

	def __init__(self, users, everything=None, form=True):
		import http.server, urllib.parse
		fake = self
		self.users, self.everything, self.form, self.posts = users, everything, form, []

		class Handler(http.server.BaseHTTPRequestHandler):
			def log_message(self, *a):
				pass

			def user(self):
				cookie = self.headers.get('Cookie', '')
				return next((c.split('=', 1)[1] for c in cookie.split('; ') if c.startswith('sessionid=')), None)

			def answer(self, status, body='', headers=()):
				if fake.everything:
					status, headers = fake.everything, [('Location', '/admin/login/')]
				self.send_response(status)
				for h in headers:
					self.send_header(*h)
				self.send_header('Content-Length', str(len(body)))
				self.end_headers()
				self.wfile.write(body.encode())

			def do_GET(self):
				if self.path.startswith('/admin/login/'):
					return self.answer(200, 'login', [('Set-Cookie', 'csrftoken=t; Path=/')])
				if self.path == '/admin/':
					return self.answer(200 if self.user() else 302, 'index', [('Location', '/admin/login/')])
				if self.path.startswith('/admin/config/'):
					user = self.user()
					if not user:
						return self.answer(302, '', [('Location', '/admin/login/')])
					if fake.users.get(user, {}).get('role') in ('authorized', 'view-only') or self.path.endswith('/own/'):
						return self.answer(200, fake.FORM if fake.form else 'no form here')
					return self.answer(403, 'forbidden')
				self.answer(404, 'not found')

			def do_POST(self):
				length = int(self.headers.get('Content-Length') or 0)
				data = urllib.parse.parse_qs(self.rfile.read(length).decode())
				if self.path.startswith('/admin/login/'):
					u = fake.users.get(data.get('username', [''])[0])
					if u and u['password'] == data.get('password', [''])[0]:
						return self.answer(302, '', [('Location', '/admin/'), ('Set-Cookie', 'sessionid=%s; Path=/' % data['username'][0])])
					return self.answer(200, 'login failed')
				fake.posts.append(data)
				user = self.user()
				self.answer(302 if fake.users.get(user, {}).get('role') == 'authorized' else 403, '')

		self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
		threading.Thread(target=self.server.serve_forever, daemon=True).start()
		self.url = 'http://127.0.0.1:%d/admin/config/' % self.server.server_address[1]

	def close(self):
		self.server.shutdown()


class AdminPageChecks(unittest.TestCase):
	USERS = {'su': {'role': 'authorized', 'password': 'p'}, 'staff': {'role': 'staff-without-permission', 'password': 'p'},
		'viewer': {'role': 'view-only', 'password': 'p'}}

	def site(self, **kw):
		site = FakeAdmin(self.USERS, **kw)
		self.addCleanup(site.close)
		from tests.tests_deferred_faults import AdminPage
		return site, AdminPage(site.url)

	def test_a_signed_in_control_reads_a_valid_change_and_a_refused_user_gets_403(self):
		site, page = self.site()
		change = page.change_request(page.login('su', 'p'))
		self.assertEqual(change['settings-0-Value'], '4200')
		self.assertEqual(change['settings-0-Key'], 'DeferredDelete.TakeoverHoldReleaseSeconds')
		staff = page.login('staff', 'p')
		self.assertEqual(page.get(staff).status_code, 403)
		self.assertEqual(page.post(staff, change).status_code, 403)
		self.assertEqual(site.posts[-1]['settings-0-Value'], ['4200'])
		self.assertEqual(site.posts[-1]['csrfmiddlewaretoken'], ['t'])

	def test_a_view_only_user_reads_the_page_and_its_change_is_refused(self):
		site, page = self.site()
		change = page.change_request(page.login('su', 'p'))
		viewer = page.login('viewer', 'p')
		self.assertEqual(page.get(viewer).status_code, 200)
		self.assertEqual(page.post(viewer, change).status_code, 403)

	def test_an_invalid_login_is_not_a_signed_in_user(self):
		site, page = self.site()
		with self.assertRaises(AssertionError):
			page.login('staff', 'wrong')

	def test_redirects_everywhere_cannot_pass(self):
		site, page = self.site(everything=302)
		with self.assertRaises(AssertionError):
			page.login('staff', 'p')

	def test_a_page_without_the_form_cannot_give_a_change(self):
		site, page = self.site(form=False)
		with self.assertRaises(AssertionError):
			page.change_request(page.login('su', 'p'))

	def test_the_user_list_needs_the_control_and_a_staff_user_without_the_permission(self):
		from tests.tests_deferred_faults import admin_page_users
		good = [{'label': 'a', 'role': 'authorized'}, {'label': 's', 'role': 'staff-without-permission'}]
		self.assertEqual(len(admin_page_users(json.dumps(good))), 2)
		self.assertEqual(len(admin_page_users(json.dumps(good + [{'label': 'v', 'role': 'view-only'}]))), 3)
		for users in ([], good[1:], good[:1], good + [{'label': 'b', 'role': 'authorized'}],
				[good[0], {'label': 's', 'role': 'staff'}]):
			with self.subTest(roles=[u.get('role') for u in users]):
				with self.assertRaises(AssertionError):
					admin_page_users(json.dumps(users))



class RetainedCopies(unittest.TestCase):
	'''	A kept copy holds the object's data: an S3 delete marker is not one
	'''
	def store(self, versions, markers, bodies):
		import io
		from tests.deferred_store import S3Store

		class Client(object):
			def list_object_versions(self, Bucket, Prefix):
				return {'Versions': versions, 'DeleteMarkers': markers}

			def get_object(self, Bucket, Key, VersionId):
				return {'Body': io.BytesIO(bodies[VersionId])}

		store = S3Store({'kind': 's3', 'bucket': 'b', 'endpoint': 'http://x', 'access_key': 'a', 'secret_key': 's'})
		store.client = lambda: Client()
		return store

	def test_a_delete_marker_alone_is_no_copy(self):
		store = self.store([], [{'Key': 'k', 'VersionId': 'm1', 'IsLatest': True}], {})
		self.assertEqual(store.retained_copies('k'), 0)
		self.assertEqual(store.retained_copies('k', content=b'data'), 0)

	def test_a_version_counts_only_with_the_written_data(self):
		store = self.store([{'Key': 'k', 'VersionId': 'v1'}, {'Key': 'k-other', 'VersionId': 'v2'}],
			[{'Key': 'k', 'VersionId': 'm1', 'IsLatest': True}], {'v1': b'data', 'v2': b'data'})
		self.assertEqual(store.retained_copies('k'), 1)
		self.assertEqual(store.retained_copies('k', content=b'data'), 1)
		self.assertEqual(store.retained_copies('k', content=b'other'), 0)


class StoreNaming(unittest.TestCase):
	'''	The names each storage plugin gives the object of an attachment (Orthanc Team BaseStorage::GetPath)
	'''
	U = '0123abcd-0000-1111-2222-333344445555'

	def test_orthanc_s3_names_by_bare_uuid(self):
		from tests.deferred_store import object_name
		self.assertEqual(object_name(self.U, 1), self.U)

	def test_orthanc_team_flat_names_carry_the_type_extension_root_and_encryption(self):
		from tests.deferred_store import object_name
		team = lambda t, **kw: object_name(self.U, t, plugin='orthanc-team', **kw)
		self.assertEqual(team(1), self.U + '.dcm')
		self.assertEqual(team(2), self.U + '.json')
		self.assertEqual(team(3), self.U + '.dcm.head')
		self.assertEqual(team(4301), self.U + '.unk')
		self.assertEqual(team(1, root='/archive/'), 'archive/' + self.U + '.dcm')
		self.assertEqual(team(1, encryption=True), self.U + '.dcm.enc')

	def test_orthanc_team_legacy_names_are_two_levels_of_the_uuid(self):
		from tests.deferred_store import object_name
		self.assertEqual(object_name(self.U, 1, plugin='orthanc-team', structure='legacy'), '01/23/' + self.U)
		self.assertEqual(object_name(self.U, 1, plugin='orthanc-team', structure='legacy', root='r'), 'r/01/23/' + self.U)

	def test_store_changes_follow_the_plugin(self):
		from tests.deferred_store import store_of
		s3 = store_of({'kind': 's3', 'bucket': 'b'})
		self.assertEqual([l for l, _ in s3.changes('o')], ['bucket'])
		c = {'S3': {'s3_bucket': 'b'}}
		s3.point_at('o')(c)
		self.assertEqual(c['S3']['s3_bucket'], 'o')
		azure = store_of({'kind': 'azure', 'bucket': 'b', 'connection_string': 'x'})
		self.assertEqual([l for l, _ in azure.changes('o')], ['bucket', 'root path', 'naming'])
		c = {'AzureBlobStorage': {'ContainerName': 'b', 'StorageStructure': 'flat'}}
		for _, change in azure.changes('o'):
			change(c)
		self.assertEqual(c['AzureBlobStorage'], {'ContainerName': 'o', 'RootPath': 'ftests-other', 'StorageStructure': 'legacy'})
		self.assertEqual(store_of({'kind': 'gcs', 'bucket': 'b', 'endpoint': 'x'}).delete_token('a b.dcm'), 'DELETE+/storage/v1/b/b/o/a%20b.dcm')


if __name__ == '__main__':
	unittest.main()
