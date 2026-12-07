'''	Workload and report for the load tests of deferred resource deletion
	(oak-tree/medical-imaging/sonador-ftests#5, section 4).

	While a series is removed, foreground users browse, retrieve, upload, change unrelated resources
	and send overlapping deletions. Every request is timed. The report gives, together, the absolute
	latency and error rate of each operation, the offered load, the growth of the queue and of the open
	jobs, and the time each job took.

	The limits that decide a pass are not set here. They come from the baseline measurement of
	oak-tree/medical-imaging/imaging-development-env#107, in the JSON file named by
	`SONADOR_FTESTS_LOAD_LIMITS`:

	    {
	      "foreground_p95_seconds": 0.8,        # each foreground operation, during removal
	      "foreground_p99_seconds": 2.0,
	      "foreground_error_rate": 0.001,
	      "baseline": {"<operation>": {"p95_seconds": 0.3, "p99_seconds": 0.6}},   # for the change from baseline
	      "supported_deferred_requests_per_minute": 30,
	      "max_job_age_seconds": 3600,
	      "max_running_jobs": 1,
	      "max_storage_requests_per_second": 5
	    }

	A run without limits is reported as not judged and never passes. With limits, each case needs the
	limits and observations listed in `REQUIRED`: a missing or invalid limit, an operation measured too few
	times, a failed or missing sample, or a user thread that did not stop makes the case incomplete, and it
	fails.
'''
import json, math, os, random, statistics, threading, time, uuid

import requests

LIMITS_ENV = 'SONADOR_FTESTS_LOAD_LIMITS'
REPORT_ENV = 'SONADOR_FTESTS_LOAD_REPORT'


def load_limits():
	path = os.environ.get(LIMITS_ENV)
	if not path:
		return None
	with open(path) as f:
		return json.load(f)


def percentile(values, p):
	if not values:
		return None
	values = sorted(values)
	k = (len(values) - 1) * p
	lo, hi = int(k), min(int(k) + 1, len(values) - 1)
	return values[lo] + (values[hi] - values[lo]) * (k - lo)


class Recorder(object):
	'''	Latency and outcome of each operation, and periodic samples of the deployment's state
	'''
	def __init__(self):
		self.lock = threading.Lock()
		self.ops = {}
		self.samples = []
		self.sample_failures = []
		self.started = time.time()

	def record(self, op, seconds, ok, status=None):
		with self.lock:
			o = self.ops.setdefault(op, {'latency': [], 'errors': 0, 'count': 0, 'statuses': {}})
			o['count'] += 1
			o['latency'].append(seconds)
			if not ok:
				o['errors'] += 1
			o['statuses'][str(status)] = o['statuses'].get(str(status), 0) + 1

	def timed(self, op, fn, ok=lambda r: r.status_code < 400):
		started = time.monotonic()
		try:
			r = fn()
		except requests.RequestException as err:
			self.record(op, time.monotonic() - started, False, type(err).__name__)
			return None
		self.record(op, time.monotonic() - started, ok(r), r.status_code)
		return r

	def sample(self, **values):
		with self.lock:
			self.samples.append(dict(values, t=round(time.time() - self.started, 1)))

	def sample_failed(self, err):
		with self.lock:
			self.sample_failures.append('%s: %s' % (type(err).__name__, str(err)[:200]))

	def growth(self):
		'''	The smallest and largest sampled value of each quantity, with the first and last
		'''
		out = {}
		for key in sorted({k for s in self.samples for k in s if k != 't'}):
			values = [s[key] for s in self.samples if s.get(key) is not None]
			if values:
				out[key] = {'first': values[0], 'last': values[-1], 'min': min(values), 'max': max(values)}
		return out

	def summary(self):
		elapsed = max(time.time() - self.started, 1e-6)
		out = {}
		for op, o in sorted(self.ops.items()):
			lat = o['latency']
			out[op] = {'count': o['count'], 'offered_per_second': round(o['count'] / elapsed, 3),
				'errors': o['errors'], 'error_rate': round(o['errors'] / o['count'], 5) if o['count'] else None,
				'p50_seconds': percentile(lat, 0.5), 'p95_seconds': percentile(lat, 0.95), 'p99_seconds': percentile(lat, 0.99),
				'max_seconds': max(lat) if lat else None, 'statuses': o['statuses']}
		return out


FOREGROUND = ('browse-studies', 'browse-series', 'retrieve-instance', 'qido-studies', 'upload', 'modify-label')


class Workload(object):
	'''	Foreground users and overlapping deletions against one instance (or a load balancer)

		@input node: a `deferred_harness.Instance`
		@input browse_ids (list): study ids to browse and change, unrelated to the series being removed
		@input instance_ids (list): instance ids to retrieve, unrelated to the series being removed
	'''
	def __init__(self, node, recorder, browse_ids, instance_ids, users=4, think=0.2, upload=True, modify=True):
		self.node, self.rec, self.browse_ids, self.instance_ids = node, recorder, browse_ids, instance_ids
		self.users, self.think, self.upload, self.modify = users, think, upload, modify
		self.stop = threading.Event()
		self.threads = []
		self.uploaded = []

	def user(self, n):
		from tests.tests_deferred_deletion import synthetic_study
		rnd = random.Random(n)
		while not self.stop.is_set():
			choice = rnd.random()
			if choice < 0.3:
				self.rec.timed('browse-studies', lambda: self.node.get('/studies?since=0&limit=50&expand'))
			elif choice < 0.5 and self.browse_ids:
				sid = rnd.choice(self.browse_ids)
				self.rec.timed('browse-series', lambda: self.node.get('/studies/%s/series' % sid))
			elif choice < 0.7 and self.instance_ids:
				iid = rnd.choice(self.instance_ids)
				self.rec.timed('retrieve-instance', lambda: self.node.get('/instances/%s/file' % iid, timeout=60))
			elif choice < 0.8:
				self.rec.timed('qido-studies', lambda: self.node.get('/dicom-web/studies?limit=20'))
			elif choice < 0.9 and self.upload:
				data = synthetic_study('FTL-' + uuid.uuid4().hex[:8], per_series=1)[0]
				r = self.rec.timed('upload', lambda: self.node.post('/instances', data=data, headers={'Content-Type': 'application/dicom'}))
				if r is not None and r.status_code == 200:
					self.uploaded.append(r.json()['ParentStudy'])
			elif self.modify and self.browse_ids:
				sid = rnd.choice(self.browse_ids)
				self.rec.timed('modify-label', lambda: requests.put(self.node.url + '/studies/%s/labels/ftload' % sid,
					headers=self.node.deployment.headers(), timeout=30))
			self.stop.wait(self.think)

	def start(self):
		for n in range(self.users):
			t = threading.Thread(target=self.user, args=(n,), daemon=True)
			t.start()
			self.threads.append(t)

	def finish(self):
		'''	@returns the number of user threads that did not stop: their operations are not complete evidence
		'''
		self.stop.set()
		for t in self.threads:
			t.join(120)
		return len([t for t in self.threads if t.is_alive()])


# What each case needs before it can pass: the limits it is judged by, the foreground operations
# that must have been measured, and the observations that must have been made
REQUIRED = {
	'large-series': {
		'limits': ('foreground_p95_seconds', 'foreground_p99_seconds', 'foreground_error_rate', 'max_job_age_seconds', 'max_running_jobs'),
		'operations': FOREGROUND,
		'observations': ('jobs', 'running'),
	},
	'above-supported-load': {
		'limits': ('foreground_p95_seconds', 'foreground_p99_seconds', 'foreground_error_rate', 'supported_deferred_requests_per_minute'),
		'operations': ('browse-studies', 'browse-series', 'retrieve-instance', 'qido-studies', 'modify-label'),
		'observations': ('offered_per_minute', 'refused', 'jobs', 'growth'),
		'growth': ('open_jobs', 'pending_objects'),
	},
	'several-instances': {
		'limits': ('max_running_jobs', 'max_storage_requests_per_second', 'max_job_age_seconds'),
		'operations': (),
		'observations': ('jobs', 'running', 'storage_rate', 'storage_requests'),
	},
}
MIN_OPERATIONS = 20         # measurements of each required foreground operation
MIN_SAMPLES = 3             # samples of the deployment's state, for every case


def finite_number(value):
	return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def evidence_problems(case, summary, limits, observations, samples=0, sample_failures=(), unfinished_threads=0):
	'''	What prevents a judgement: missing or invalid limits, operations measured too few times, missing
		observations, failed or too few samples, and user threads that did not stop
	'''
	need = REQUIRED[case]
	problems = []
	for key in need['limits']:
		value = limits.get(key)
		if value is None:
			problems.append('limit %s is missing' % key)
		elif not finite_number(value) or value < 0:
			problems.append('limit %s is not a finite non-negative number: %r' % (key, value))
	for op in need['operations']:
		s = summary.get(op) or {}
		count = s.get('count', 0)
		if count < MIN_OPERATIONS:
			problems.append('operation %s was measured %d times (at least %d needed)' % (op, count, MIN_OPERATIONS))
		for key in ('p95_seconds', 'p99_seconds', 'error_rate'):
			if count and not finite_number(s.get(key)):
				problems.append('operation %s has no finite %s: %r' % (op, key, s.get(key)))
	for key in need['observations']:
		value = observations.get(key)
		if value is None or (isinstance(value, (list, dict)) and not value):
			problems.append('observation %s is missing' % key)
		elif isinstance(value, (int, float)) and not finite_number(value):
			problems.append('observation %s is not a finite number: %r' % (key, value))
	if 'jobs' in need['observations']:
		jobs = observations.get('jobs') or []
		unfinished = [j['id'] for j in jobs if j.get('state') != 'purged']
		if unfinished:
			problems.append('jobs did not reach purged: %s' % ', '.join(unfinished))
		untimed = [j['id'] for j in jobs if j.get('state') == 'purged' and not finite_number(j.get('seconds'))]
		if untimed:
			problems.append('jobs without a finite duration: %s' % ', '.join(untimed))
	for key in need.get('growth', ()):
		g = (observations.get('growth') or {}).get(key) or {}
		if not all(finite_number(g.get(k)) for k in ('first', 'last', 'min', 'max')):
			problems.append('the growth of %s was not sampled' % key)
	if samples < MIN_SAMPLES:
		problems.append('the deployment was sampled %d times (at least %d needed)' % (samples, MIN_SAMPLES))
	if sample_failures:
		problems.append('%d samples failed, first: %s' % (len(sample_failures), sample_failures[0]))
	if unfinished_threads:
		problems.append('%d foreground user threads did not stop' % unfinished_threads)
	if 'storage_requests' in need['observations'] and not observations.get('storage_requests'):
		problems.append('no storage request was observed')
	return problems


def judge(case, summary, limits, observations, samples=0, sample_failures=(), unfinished_threads=0):
	'''	@returns (verdict, reasons). The verdict is "not-judged" without limits (a measurement only),
		"incomplete" when the evidence a pass needs is missing, otherwise "pass" or "fail"
	'''
	if not limits:
		return 'not-judged', ['no limits were supplied (%s); oak-tree/medical-imaging/imaging-development-env#107 sets them' % LIMITS_ENV]
	problems = evidence_problems(case, summary, limits, observations, samples, sample_failures, unfinished_threads)
	if problems:
		return 'incomplete', problems
	need, reasons = REQUIRED[case], []
	for op in need['operations']:
		s = summary[op]
		for key, limit in (('p95_seconds', 'foreground_p95_seconds'), ('p99_seconds', 'foreground_p99_seconds'), ('error_rate', 'foreground_error_rate')):
			if limit in need['limits'] and s[key] > limits[limit]:
				reasons.append('%s %s %.4g above %s %.4g' % (op, key, s[key], limit, limits[limit]))
	if 'max_job_age_seconds' in need['limits']:
		for j in observations['jobs']:
			if j['seconds'] > limits['max_job_age_seconds']:
				reasons.append('job %s took %.0fs, above max_job_age_seconds' % (j['id'], j['seconds']))
	if 'max_running_jobs' in need['limits'] and observations['running'] > limits['max_running_jobs']:
		reasons.append('%d jobs ran at once, above max_running_jobs %d' % (observations['running'], limits['max_running_jobs']))
	if 'max_storage_requests_per_second' in need['limits'] and observations['storage_rate'] > limits['max_storage_requests_per_second']:
		reasons.append('storage requests %.2f/s, above max_storage_requests_per_second' % observations['storage_rate'])
	if 'supported_deferred_requests_per_minute' in need['limits']:
		if observations['offered_per_minute'] <= limits['supported_deferred_requests_per_minute']:
			reasons.append('the offered rate %.1f/min did not exceed the supported rate %.1f/min: the case did not test above the supported load'
				% (observations['offered_per_minute'], limits['supported_deferred_requests_per_minute']))
		if not observations['refused']:
			reasons.append('no request was refused above the supported load')
	return ('fail' if reasons else 'pass'), reasons


def baseline_change(summary, limits):
	base = (limits or {}).get('baseline') or {}
	out = {}
	for op, s in summary.items():
		b = base.get(op)
		if b:
			out[op] = {k: (s[k] - b[k]) if s.get(k) is not None and b.get(k) is not None else None for k in ('p95_seconds', 'p99_seconds')}
	return out


def write_report(name, report):
	path = os.environ.get(REPORT_ENV)
	report = dict(report, case=name, written_at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
	if path:
		with open(path, 'a') as f:
			f.write(json.dumps(report) + '\n')
	return report
