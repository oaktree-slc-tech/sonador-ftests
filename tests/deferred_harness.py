'''	Deployment control for the load and fault tests of deferred resource deletion
	(oak-tree/medical-imaging/sonador-ftests#5, sections 4 and 5).

	The tests change the deployment they run against: they stop, pause and kill Orthanc instances,
	slow or stop the store and the database, change an instance's configuration and restart it. The
	deployment is described by a JSON file named in `SONADOR_FTESTS_DEPLOYMENT`; only the containers
	and files it names are touched. A case that needs a control the file does not describe is skipped
	and says which. Run these tests only against a disposable deployment.

	    {
	      "docker": ["docker"],
	      "instances": [
	        {"name": "orthanc-1", "container": "orthanc-1", "url": "http://orthanc-1:8042",
	         "config": "/cfg/orthanc-1.json", "parts": ["deletion-jobs"]}
	      ],
	      "database": {"url": "postgresql+psycopg2://...", "container": "orthanc-db"},
	      "store": {"kind": "s3", "endpoint": "http://minio:9000", "bucket": "orthanc-test",
	                "access_key": "...", "secret_key": "...", "proxy": {"mode": "/proxy/mode", "log": "/proxy/log"}},
	      "token": "<administrator api token for the Orthanc routes>"
	    }

	*	`docker`: the command that controls containers (the test process needs access to the daemon).
	*	`instances[].config`: the instance's configuration file as the test process sees it. The tests
		write it and restart the instance; the content found at the start is restored afterwards.
	*	`instances[].parts`: what the instance runs (`deletion-jobs`, `queued-removal`).
	*	`store.proxy`: a `faultproxy.py` between the instances and the store: its mode file and its log
		of request starts. Without it, the cases that slow or stop the store are skipped.
	*	`database.container`: the database container, paused to interrupt the database.
	*	`store.admin`: `{"container": "<MinIO container>", "alias": "<mc alias>", "user": "...", "secret":
		"..."}`, for the cases that change the store's access rules: the instances are switched to that
		MinIO user for the case, and their configuration is restored afterwards.
	*	`barrier.dir`: the directory shared with the instances that load `barrier/sitecustomize.py`
		(test-only): a worker stops there after recording a step and before its native delete call.
'''
import contextlib, copy, json, os, subprocess, threading, time, unittest

import requests

ENV = 'SONADOR_FTESTS_DEPLOYMENT'


class NotDescribed(unittest.SkipTest):
	pass


def wait_for(predicate, timeout, step=0.5, message=None):
	'''	@returns the first true value of `predicate()`; raises AssertionError at `timeout` seconds
	'''
	end = time.monotonic() + timeout
	last = None
	while True:
		try:
			last = predicate()
		except Exception as err:          # a predicate that cannot be evaluated yet
			last = err
			if not isinstance(err, (requests.RequestException, OSError)):
				raise
		else:
			if last:
				return last
		if time.monotonic() >= end:
			raise AssertionError('%s (after %ss; last %r)' % (message or 'condition not reached', timeout, last))
		time.sleep(step)


class Container(object):
	def __init__(self, deployment, name):
		self.deployment, self.name = deployment, name

	def _run(self, *args, check=True):
		out = subprocess.run(self.deployment.docker + list(args) + [self.name], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
		if check and out.returncode != 0:
			raise RuntimeError('%s %s: %s' % (' '.join(args), self.name, out.stdout.decode(errors='replace').strip()))
		return out.stdout.decode(errors='replace')

	def stop(self):
		self._run('stop', '-t', '10')

	def start(self):
		self._run('start')

	def restart(self):
		self._run('restart', '-t', '10')

	def kill(self):
		self._run('kill', '-s', 'KILL')

	def pause(self):
		self._run('pause')

	def unpause(self):
		self._run('unpause', check=False)

	def state(self):
		out = subprocess.run(self.deployment.docker + ['inspect', '-f', '{{.State.Status}}', self.name], stdout=subprocess.PIPE)
		return out.stdout.decode().strip()

	def address(self, network=None):
		fmt = '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}'
		out = subprocess.run(self.deployment.docker + ['inspect', '-f', fmt, self.name], stdout=subprocess.PIPE)
		return out.stdout.decode().split()

	def hostname(self):
		out = subprocess.run(self.deployment.docker + ['inspect', '-f', '{{.Config.Hostname}}', self.name], stdout=subprocess.PIPE)
		return out.stdout.decode().strip()

	def logs(self, since):
		out = subprocess.run(self.deployment.docker + ['logs', '--since', since, self.name], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
		return out.stdout.decode(errors='replace')


class Instance(object):
	def __init__(self, deployment, spec):
		self.deployment, self.spec = deployment, spec
		self.name, self.url = spec['name'], spec['url'].rstrip('/')
		self.container = Container(deployment, spec['container'])
		self.parts = set(spec.get('parts') or ())
		self._original = None

	def get(self, path, **kw):
		return requests.get(self.url + path, headers=self.deployment.headers(), timeout=kw.pop('timeout', 30), **kw)

	def post(self, path, **kw):
		return requests.post(self.url + path, headers=self.deployment.headers(kw.pop('headers', None)), timeout=kw.pop('timeout', 60), **kw)

	def delete(self, path, **kw):
		return requests.delete(self.url + path, headers=self.deployment.headers(kw.pop('headers', None)), timeout=kw.pop('timeout', 120), **kw)

	def c_store(self, data, timeout=120):
		'''	Sends the DICOM file `data` to the instance's DICOM listener (`dicom`: {"port", "aet"}, and
			optionally "host"; needs pynetdicom). @returns the status of the C-STORE response, or None
			when the association ended without one
		'''
		dicom = self.spec.get('dicom')
		if not dicom:
			raise NotDescribed('%s has no DICOM listener in %s' % (self.name, ENV))
		try:
			from pynetdicom import AE
		except ImportError:
			raise NotDescribed('C-STORE needs pynetdicom')
		import io, pydicom
		from urllib.parse import urlparse
		ds = pydicom.dcmread(io.BytesIO(data))
		ae = AE(ae_title='FTESTS5')
		ae.acse_timeout = ae.dimse_timeout = ae.network_timeout = timeout
		ae.add_requested_context(ds.SOPClassUID, ds.file_meta.TransferSyntaxUID)
		assoc = ae.associate(dicom.get('host') or urlparse(self.url).hostname, int(dicom['port']), ae_title=dicom.get('aet', 'ORTHANC'))
		if not assoc.is_established:
			raise AssertionError('no association with %s' % self.name)
		try:
			status = assoc.send_c_store(ds)
			return int(status.Status) if status and 'Status' in status else None
		finally:
			assoc.release()

	def up(self):
		try:
			return self.get('/system', timeout=3).status_code == 200
		except requests.RequestException:
			return False

	def wait_up(self, timeout=180):
		wait_for(self.up, timeout, 1, 'instance %s did not answer' % self.name)
		# The plugin's runtime starts after the REST API answers
		if 'deletion-jobs' in self.parts:
			wait_for(lambda: self.get('/sonador/storage', timeout=5).status_code in (200, 404), 60, 1)
			time.sleep(3)

	def config(self):
		if not self.spec.get('config'):
			raise NotDescribed('instance %s has no configuration file in %s' % (self.name, ENV))
		with open(self.spec['config']) as f:
			return json.load(f)

	def reconfigure(self, change, restart=True):
		'''	Write the configuration `change(config)` returns (or the changed config, if it returns None)
			and restart the instance. The first configuration seen is restored by `restore()`.
		'''
		current = self.config()
		if self._original is None:
			self._original = copy.deepcopy(current)
		working = copy.deepcopy(current)
		updated = change(working)
		with open(self.spec['config'], 'w') as f:
			json.dump(updated if updated is not None else working, f, indent=2)
		if restart:
			self.container.restart()
			self.wait_up()

	def restore(self, restart=True):
		if self._original is None:
			return
		with open(self.spec['config'], 'w') as f:
			json.dump(self._original, f, indent=2)
		self._original = None
		if restart:
			if self.container.state() == 'paused':
				self.container.unpause()
			if self.container.state() != 'running':
				self.container.start()
			else:
				self.container.restart()
			self.wait_up()


def parse_starts(log_path, since=0.0, match=None):
	if not log_path:
		raise NotDescribed('the store proxy has no request log')
	out = []
	try:
		f = open(log_path)
	except FileNotFoundError:
		raise AssertionError('the proxy request log %s does not exist: is the proxy running?' % log_path)
	with f:
		for n, line in enumerate(f, 1):
			try:
				t, peer, rest = line.rstrip('\n').split(' ', 2)
				t = float(t)
			except ValueError:
				raise AssertionError('line %d of the proxy request log cannot be read: %r' % (n, line[:200]))
			if t < since:
				continue
			if rest.startswith('MALFORMED '):
				raise AssertionError('the proxy could not frame a request from %s: %s' % (peer, rest[10:]))
			if rest.split(' ', 1)[0] in ('ABANDONED', 'RELEASED', 'DENIED'):
				continue
			first, sep, agent = rest.partition(' | ')
			if not sep:
				raise AssertionError('line %d of the proxy request log has no user agent field: %r' % (n, line[:200]))
			if match is None or match in first:
				out.append((t, peer, first, agent))
	return out


def parse_abandoned(log_path, since=0.0, kind='ABANDONED'):
	'''	Held requests whose client gave up (or, with kind RELEASED, that were forwarded when the hold
		ended): [(time, client address, seconds held, request line, user agent)]. With kind DENIED, the
		requests the proxy answered itself, the third field being the status
	'''
	out = []
	for line in open(log_path):
		parts = line.rstrip('\n').split(' ', 3)
		if len(parts) == 4 and parts[2] == kind and float(parts[0]) >= since:
			held, _, rest = parts[3].partition(' ')
			first, _, agent = rest.partition(' | ')
			out.append((float(parts[0]), parts[1], float(held), first, agent))
	return out


class FaultProxy(object):
	'''	The proxy of `faultproxy.py` between the instances and a backend
	'''
	def __init__(self, spec):
		self.mode_path, self.log_path = spec['mode'], spec.get('log')

	def set(self, mode):
		with open(self.mode_path, 'w') as f:
			f.write(mode)

	@contextlib.contextmanager
	def mode(self, mode):
		self.set(mode)
		try:
			yield self
		finally:
			self.set('pass')

	def starts(self, since=0.0, match=None):
		'''	Requests recorded after `since` (epoch seconds): [(time, client address, request line, user agent)]

			The proxy creates its log when it starts, so a missing log, a line that cannot be read, or a
			request the proxy could not frame (`MALFORMED`) fails the evidence: none of them is zero requests.
		'''
		return parse_starts(self.log_path, since, match)

	def abandoned(self, since=0.0):
		if not self.log_path:
			raise NotDescribed('the store proxy has no request log')
		return parse_abandoned(self.log_path, since)

	def released(self, since=0.0):
		if not self.log_path:
			raise NotDescribed('the store proxy has no request log')
		return parse_abandoned(self.log_path, since, 'RELEASED')

	def denied(self, since=0.0):
		'''	Requests the proxy answered itself in `deny` mode: [(time, client address, status, request line, user agent)]
		'''
		if not self.log_path:
			raise NotDescribed('the store proxy has no request log')
		return parse_abandoned(self.log_path, since, 'DENIED')

	def arrivals(self, since=0.0, match=None):
		'''	When each request reached the backend: its start, or for a held request the end of its hold.
			Forwarding only: a bound on request starts is read from `starts()`, the client's send times
		'''
		held = {}
		for t, peer, seconds, line, agent in self.released(since):
			held.setdefault((peer, line), []).append(t)
		out = []
		for t, peer, line, agent in self.starts(since, match):
			later = [r for r in held.get((peer, line), []) if r >= t]
			if later:
				held[(peer, line)].remove(later[0])
				t = later[0]
			out.append((t, peer, line, agent))
		return sorted(out)


class Barrier(object):
	'''	The recorded-step barrier of `barrier/sitecustomize.py`
	'''
	def __init__(self, spec):
		self.dir = spec['dir']

	def arm(self):
		for name in os.listdir(self.dir):
			if name.startswith('reached-'):
				os.remove(os.path.join(self.dir, name))
		open(os.path.join(self.dir, 'hold'), 'w').close()

	def reached(self):
		'''	{worker epoch: [instance ids of the recorded step]} for every worker waiting at the barrier
		'''
		out = {}
		for name in os.listdir(self.dir):
			if name.startswith('reached-'):
				with open(os.path.join(self.dir, name)) as f:
					out[name[len('reached-'):]] = json.load(f)
		return out

	def release(self):
		try:
			os.remove(os.path.join(self.dir, 'hold'))
		except FileNotFoundError:
			pass


class Database(object):
	def __init__(self, deployment, spec):
		self.spec = spec
		self.container = Container(deployment, spec['container']) if spec.get('container') else None
		self._engine = None

	@property
	def engine(self):
		if self._engine is None:
			from sqlalchemy import create_engine
			self._engine = create_engine(self.spec['url'], pool_pre_ping=True, isolation_level='AUTOCOMMIT')
		return self._engine

	def rows(self, sql, **params):
		from sqlalchemy import text
		with self.engine.connect() as conn:
			return [tuple(r) for r in conn.execute(text(sql), params)]

	def value(self, sql, **params):
		rows = self.rows(sql, **params)
		return rows[0][0] if rows else None

	def autocommit(self, *statements):
		'''	Statements that cannot run in a transaction block (`ALTER SYSTEM`), each on its own
		'''
		from sqlalchemy import text
		with self.engine.connect().execution_options(isolation_level='AUTOCOMMIT') as conn:
			for sql in statements:
				conn.execute(text(sql))

	@contextlib.contextmanager
	def holding(self, sql, **params):
		'''	Run `sql` (a lock: `SELECT ... FOR UPDATE`, `LOCK TABLE ...`) in a transaction kept open for the
			block, so that a process that needs the lock waits at that statement
		'''
		from sqlalchemy import create_engine, text
		engine = create_engine(self.spec['url'])
		conn = engine.connect()
		tx = conn.begin()
		try:
			conn.execute(text(sql), params)
			yield conn
		finally:
			try:
				tx.rollback()
			finally:
				conn.close()
				engine.dispose()

	@contextlib.contextmanager
	def interrupted(self):
		if self.container is None:
			raise NotDescribed('the database has no container in %s' % ENV)
		self.container.pause()
		try:
			yield
		finally:
			self.container.unpause()


class Deployment(object):
	def __init__(self, spec):
		self.spec = spec
		self.docker = spec.get('docker') or ['docker']
		self.instances = [Instance(self, i) for i in spec.get('instances') or []]
		self.database = Database(self, spec['database']) if spec.get('database') else None
		store = spec.get('store') or {}
		self.store = store
		self.store_proxy = FaultProxy(store['proxy']) if store.get('proxy') else None
		self.barrier = Barrier(spec['barrier']) if spec.get('barrier') else None

	@classmethod
	def load(cls):
		path = os.environ.get(ENV)
		if not path:
			raise NotDescribed('%s is not set: no deployment to control' % ENV)
		with open(path) as f:
			return cls(json.load(f))

	def headers(self, extra=None):
		h = {'Authorization': 'api-token %s' % self.spec['token']} if self.spec.get('token') else {}
		h.update(extra or {})
		return h

	def running(self, part, count=1):
		'''	Instances that run `part`; skips the case when fewer than `count` are described
		'''
		found = [i for i in self.instances if part in i.parts]
		if len(found) < count:
			raise NotDescribed('%d instance(s) with %s needed, %d described' % (count, part, len(found)))
		return found

	def needs_database(self):
		if self.database is None:
			raise NotDescribed('no database in %s' % ENV)
		return self.database

	def needs_barrier(self):
		if self.barrier is None:
			raise NotDescribed('no recorded-step barrier in %s (barrier/sitecustomize.py, test deployments only)' % ENV)
		return self.barrier

	def needs_store_proxy(self):
		if self.store_proxy is None:
			raise NotDescribed('no store proxy in %s' % ENV)
		return self.store_proxy

	def s3(self):
		if self.store.get('kind') != 's3':
			raise NotDescribed('the store is not described as S3')
		import boto3
		from botocore.config import Config
		return boto3.client('s3', endpoint_url=self.store['endpoint'], aws_access_key_id=self.store['access_key'],
			aws_secret_access_key=self.store['secret_key'], region_name=self.store.get('region', 'us-east-1'),
			config=Config(s3={'addressing_style': 'path'}, retries={'max_attempts': 1}))

	@property
	def storage(self):
		'''	The store, whatever its kind (`deferred_store`)
		'''
		from tests.deferred_store import store_of
		return store_of(self.store)

	def object_present(self, name, bucket=None):
		'''	True when the store holds the object, False only on a definite not-found answer. A refused or
			failed lookup is raised: it is not evidence of absence.
		'''
		if self.store.get('kind') == 's3':
			from tests.tests_deferred_deletion import object_present
			return object_present(self.s3(), bucket or self.store['bucket'], name)
		return self.storage.present(name, bucket)

	def mc(self, *args, stdin=None):
		admin = self.store.get('admin') or {}
		if not admin.get('container'):
			raise NotDescribed("store.admin is not described: the case changes the store's access rules")
		out = subprocess.run(self.docker + ['exec', '-i', admin['container'], 'mc'] + list(args),
			input=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
		return out.stdout

	def restricted_store(self, instances, deny_delete=(), deny_versioning=False, restart=True):
		'''	Switch the instances to the MinIO user of `store.admin`, whose rules allow everything on the
			bucket except what is denied. Returns `rules(deny_delete=(), deny_versioning=False)`, which
			changes the denials without a restart.
		'''
		import uuid
		admin = self.store['admin'] if self.store.get('admin') else self.mc()
		alias, bucket = admin.get('alias', 'local'), self.store['bucket']
		self.mc('admin', 'user', 'add', alias, admin['user'], admin['secret'])

		def rules(deny_delete=(), deny_versioning=False):
			stmts = [{'Effect': 'Allow', 'Action': ['s3:*'], 'Resource': ['arn:aws:s3:::%s' % bucket, 'arn:aws:s3:::%s/*' % bucket]}]
			if deny_delete:
				stmts.append({'Effect': 'Deny', 'Action': ['s3:DeleteObject'], 'Resource': ['arn:aws:s3:::%s/%s' % (bucket, k) for k in deny_delete]})
			if deny_versioning:
				stmts.append({'Effect': 'Deny', 'Action': ['s3:GetBucketVersioning'], 'Resource': ['arn:aws:s3:::%s' % bucket]})
			name = 'ftests-%s' % uuid.uuid4().hex[:8]
			self.mc('admin', 'policy', 'create', alias, name, '/dev/stdin', stdin=json.dumps({'Version': '2012-10-17', 'Statement': stmts}))
			info = self.mc('admin', 'user', 'info', alias, admin['user'], '--json')
			try:
				attached = json.loads(info).get('policyName') or ''
			except ValueError:
				attached = ''
			for old in [p for p in attached.split(',') if p]:
				self.mc('admin', 'policy', 'detach', alias, old, '--user', admin['user'])
			self.mc('admin', 'policy', 'attach', alias, name, '--user', admin['user'])
			time.sleep(1)

		rules(deny_delete, deny_versioning)
		for n in instances:
			n.reconfigure(lambda c: c['S3'].update({'aws_access_key_id': admin['user'], 'aws_secret_access_key': admin['secret']}), restart=restart)
		return rules

	def restore(self):
		'''	Undo every change of the case: proxy back to pass, database and instances running, configurations restored
		'''
		if self.store_proxy is not None:
			self.store_proxy.set('pass')
		if self.barrier is not None:
			self.barrier.release()
		if self.database is not None and self.database.container is not None:
			self.database.container.unpause()
		def bring_back(i):
			if i.container.state() == 'paused':
				i.container.unpause()
			if i._original is not None:
				i.restore()
			elif i.container.state() != 'running':
				i.container.start()
				i.wait_up()
		each(bring_back, self.instances)


def each(action, items):
	'''	`action` on every item, the first failure raised after all were tried: an instance that does not
		come back must not leave the others on a changed configuration
	'''
	failures = []
	for item in items:
		try:
			action(item)
		except Exception as err:
			failures.append(err)
	if failures:
		raise failures[0]


def restore_all(instances):
	each(lambda i: i.restore(), instances)


class Background(object):
	'''	A function run on a thread, its result or error kept for the case to read
	'''
	def __init__(self, fn, *args, **kw):
		self.result, self.error = None, None
		self.thread = threading.Thread(target=self._run, args=(fn, args, kw), daemon=True)
		self.thread.start()

	def _run(self, fn, args, kw):
		try:
			self.result = fn(*args, **kw)
		except Exception as err:
			self.error = err

	def alive(self):
		return self.thread.is_alive()

	def join(self, timeout=None):
		self.thread.join(timeout)
		if self.thread.is_alive():
			raise AssertionError('background call still running after %ss' % timeout)
		if self.error is not None:
			raise self.error
		return self.result
