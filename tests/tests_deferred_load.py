'''	Load tests for deferred resource deletion (oak-tree/medical-imaging/sonador-ftests#5, section 4).

	They run against the deployment of `SONADOR_FTESTS_DEPLOYMENT` (see `deferred_harness`), which
	should hold an archive of realistic size; its statistics are part of the report. The workload and the
	report are in `deferred_load`. Settings:

	*	`SONADOR_FTESTS_LOAD_LIMITS`: the agreed limits (oak-tree/medical-imaging/imaging-development-env#107).
		Without them each case still runs and reports, and is skipped as not judged: it never passes.
	*	`SONADOR_FTESTS_LOAD_REPORT`: a file the reports are appended to, one JSON object per case.
	*	`SONADOR_FTESTS_LOAD_SERIES`: the series sizes to remove, comma separated (default 1000,2000,10000).
	*	`SONADOR_FTESTS_LOAD_USERS`: foreground users (default 4).
'''
import os, threading, time, uuid, unittest
from concurrent.futures import ThreadPoolExecutor

from tests.deferred_harness import Deployment, NotDescribed, wait_for
from tests.deferred_load import Recorder, Workload, judge, baseline_change, load_limits, write_report
from tests.tests_deferred_deletion import synthetic_study

OPEN = "state NOT IN ('purged', 'cancelled', 'superseded')"


class LoadBase(unittest.TestCase):
	INSTANCES = 1

	def setUp(self):
		self.d = Deployment.load()
		self.nodes = self.d.running('deletion-jobs', self.INSTANCES)
		self.db = self.d.needs_database()
		self.limits = load_limits()
		self.users = int(os.environ.get('SONADOR_FTESTS_LOAD_USERS') or 4)
		self.addCleanup(self.d.restore)
		# Each case starts with no open job, and leaves none: the admission limit counts them all
		self.no_open_jobs()
		self.addCleanup(self.no_open_jobs)

	def no_open_jobs(self):
		wait_for(lambda: not self.db.value('SELECT count(*) FROM sonador_deletion_job WHERE ' + OPEN),
			int(os.environ.get('SONADOR_FTESTS_LOAD_TIMEOUT') or 7200), 5, 'open jobs did not close')

	def stage_series(self, size, node=None):
		'''	A new study whose one series holds `size` instances, uploaded in parallel
		'''
		node = node or self.nodes[0]
		files = synthetic_study('FTLS-' + uuid.uuid4().hex[:8], series=1, per_series=size)

		def put(data):
			r = node.post('/instances', data=data, headers={'Content-Type': 'application/dicom'}, timeout=120)
			r.raise_for_status()
			return r.json()
		with ThreadPoolExecutor(8) as pool:
			answers = list(pool.map(put, files))
		return answers[0]['ParentStudy'], answers[0]['ParentSeries'], [a['ID'] for a in answers]

	def archive(self, node=None):
		node = node or self.nodes[0]
		stats = node.get('/statistics').json()
		r = node.get('/studies?since=0&limit=200')
		r.raise_for_status()
		studies = r.json()
		instances = []
		for sid in studies[:40]:
			instances += node.get('/studies/%s/instances' % sid).json()[:2]
		return stats, studies, [i['ID'] for i in instances]

	def sampler(self, rec, stop, proxy=None):
		def run():
			while not stop.is_set():
				try:
					values = {
						'open_jobs': self.db.value('SELECT count(*) FROM sonador_deletion_job WHERE ' + OPEN),
						'running_jobs': self.db.value("SELECT count(*) FROM sonador_deletion_job WHERE state = 'removing' AND owner_epoch IS NOT NULL"),
						'pending_objects': self.db.value("SELECT count(*) FROM sonador_deletion_object o JOIN sonador_deletion_job j ON j.id = o.job_id WHERE o.object_state = 'pending' AND j." + OPEN),
					}
					q = self.nodes[0].get('/s3/deferred-delete/status', timeout=10)
					if q.status_code == 200:
						values['queue_length'] = q.json().get('QueueLength')
					rec.sample(**values)
				except Exception as err:
					# A failed sample is kept: with limits, it makes the case incomplete
					rec.sample_failed(err)
				stop.wait(2)
		t = threading.Thread(target=run, daemon=True)
		t.start()
		return t

	def defer(self, node, path):
		return node.delete(path, headers={'Prefer': 'respond-async'})

	def job_times(self, ids):
		out = []
		for jid in ids:
			row = self.db.rows('SELECT state, extract(epoch FROM (coalesce(completion_at, now()) - created_at)) FROM sonador_deletion_job WHERE id = :j', j=jid)
			if row:
				out.append({'id': jid, 'state': row[0][0], 'seconds': float(row[0][1])})
		return out

	@staticmethod
	def running_peak(rec):
		'''	The most jobs seen running at once, or None without samples (never zero by default)
		'''
		values = [s['running_jobs'] for s in rec.samples if s.get('running_jobs') is not None]
		return max(values) if values else None

	def conclude(self, name, rec, unfinished_threads=0, **extra):
		summary = rec.summary()
		verdict, reasons = judge(name, summary, self.limits, dict(extra, growth=rec.growth()), samples=len(rec.samples),
			sample_failures=rec.sample_failures, unfinished_threads=unfinished_threads)
		report = write_report(name, dict(extra, verdict=verdict, reasons=reasons, operations=summary,
			change_from_baseline=baseline_change(summary, self.limits), growth=rec.growth(), samples=rec.samples,
			sample_failures=rec.sample_failures, unfinished_threads=unfinished_threads, limits=self.limits))
		if verdict == 'not-judged':
			raise unittest.SkipTest('measured, not judged: %s' % '; '.join(reasons))
		self.assertEqual(verdict, 'pass', '; '.join(reasons))
		return report


class LoadTests(LoadBase):

	def test_large_series_are_removed_while_foreground_users_work(self):
		sizes = [int(s) for s in (os.environ.get('SONADOR_FTESTS_LOAD_SERIES') or '1000,2000,10000').split(',') if s]
		node = self.nodes[0]
		stats, studies, instances = self.archive()
		staged = [self.stage_series(n) for n in sizes]
		rec = Recorder()
		work = Workload(node, rec, studies, instances, users=self.users)
		stop = threading.Event()
		self.sampler(rec, stop)
		work.start()
		jobs = []
		try:
			for (study, series, ids), size in zip(staged, sizes):
				r = rec.timed('defer-series', lambda: self.defer(node, '/series/' + series), ok=lambda r: r.status_code == 202)
				self.assertEqual(r.status_code, 202, r.text[:300])
				jid = r.json()['ID']
				jobs.append(jid)
				# Overlapping requests: the same series again, and its study
				again = rec.timed('defer-series-again', lambda: self.defer(node, '/series/' + series), ok=lambda r: r.status_code == 202)
				self.assertEqual(again.json().get('ID'), jid, 'a repeated request returned another job')
				parent = rec.timed('defer-parent-study', lambda: self.defer(node, '/studies/' + study), ok=lambda r: r.status_code in (202, 409))
				if parent is not None and parent.status_code == 202:
					jobs.append(parent.json()['ID'])
			wait_for(lambda: not self.db.value('SELECT count(*) FROM sonador_deletion_job WHERE id = ANY(:ids) AND ' + OPEN, ids=jobs),
				int(os.environ.get('SONADOR_FTESTS_LOAD_TIMEOUT') or 7200), 5, 'the jobs did not finish')
		finally:
			unfinished = work.finish()
			stop.set()
		self.conclude('large-series', rec, unfinished_threads=unfinished, sizes=sizes, archive=stats, jobs=self.job_times(jobs),
			users=self.users, running=self.running_peak(rec))

	def test_above_the_supported_load_new_requests_are_refused_and_browsing_holds(self):
		node = self.nodes[0]
		stats, studies, instances = self.archive()
		limit = (self.limits or {}).get('supported_deferred_requests_per_minute')
		open_limit = node.config()['Sonador']['DeferredDelete'].get('MaxOpenJobs', 100)
		count = max(open_limit * 2, int(limit * 3) if limit else 0, 10)
		targets = [self.upload_small(node) for _ in range(count)]
		rec = Recorder()
		work = Workload(node, rec, studies, instances, users=self.users, upload=False)
		stop = threading.Event()
		self.sampler(rec, stop)
		work.start()
		refused, accepted = [], []
		burst_started = time.monotonic()
		try:
			for sid in targets:
				r = rec.timed('defer-study-burst', lambda: self.defer(node, '/studies/' + sid), ok=lambda r: r.status_code in (202, 503))
				if r is not None and r.status_code == 503:
					self.assertTrue(r.headers.get('Retry-After'), 'a refusal without Retry-After')
					self.assertEqual(r.json().get('Reason'), 'admission-limit', r.text[:300])
					refused.append(sid)
				elif r is not None and r.status_code == 202:
					accepted.append(r.json()['ID'])
			# The rate actually offered: the requests over the time it took to send them
			burst_minutes = max(time.monotonic() - burst_started, 1e-3) / 60.0
			self.assertTrue(refused, 'no request was refused above the supported load')
			for sid in refused:
				self.assertEqual(node.get('/studies/' + sid).status_code, 200, 'a refused request removed its study')
			wait_for(lambda: not self.db.value('SELECT count(*) FROM sonador_deletion_job WHERE id = ANY(:ids) AND ' + OPEN, ids=accepted), 3600, 5)
		finally:
			unfinished = work.finish()
			stop.set()
		self.conclude('above-supported-load', rec, unfinished_threads=unfinished, archive=stats, offered_requests=len(targets),
			offered_per_minute=round(len(targets) / burst_minutes, 1), refused=len(refused), accepted=len(accepted),
			jobs=self.job_times(accepted))

	def upload_small(self, node):
		sid = None
		for data in synthetic_study('FTLB-' + uuid.uuid4().hex[:8], per_series=2):
			sid = node.post('/instances', data=data, headers={'Content-Type': 'application/dicom'}).json()['ParentStudy']
		return sid


class MultiInstanceLoadTests(LoadBase):
	INSTANCES = 2

	def test_running_jobs_and_the_storage_rate_stay_within_the_deployment_limits(self):
		proxy = self.d.needs_store_proxy()
		stats, studies, instances = self.archive()
		# Two series per instance, within the admission limit, so that every request is accepted
		open_limit = self.nodes[0].config()['Sonador']['DeferredDelete'].get('MaxOpenJobs', 100)
		targets = [n for _ in range(2) for n in self.nodes][:open_limit]
		staged = [self.stage_series(200, node=n) for n in targets]
		rec = Recorder()
		stop = threading.Event()
		self.sampler(rec, stop)
		since = time.time()
		jobs = []
		try:
			for node, (study, series, ids) in zip(targets, staged):
				r = rec.timed('defer-series', lambda: self.defer(node, '/series/' + series), ok=lambda r: r.status_code == 202)
				self.assertEqual(r.status_code, 202, r.text[:300])
				jobs.append(r.json()['ID'])
			wait_for(lambda: not self.db.value('SELECT count(*) FROM sonador_deletion_job WHERE id = ANY(:ids) AND ' + OPEN, ids=jobs), 3600, 5)
		finally:
			stop.set()
		starts = sorted(s[0] for s in proxy.starts(since) if s[2].startswith('DELETE ') or '?delete' in s[2])
		peak = 0
		for i, t in enumerate(starts):
			peak = max(peak, len([u for u in starts[i:] if u - t < 1.0]))
		running = self.running_peak(rec)
		self.assertIsNotNone(running, 'the running jobs were never sampled')
		self.assertTrue(starts, 'no storage removal request was observed by the proxy')
		configured = self.nodes[0].config()['Sonador']['DeferredDelete'].get('MaxRunningJobs', 1)
		self.assertLessEqual(running, configured, 'more jobs ran at once than MaxRunningJobs allows')
		self.conclude('several-instances', rec, archive=stats, jobs=self.job_times(jobs), running=running,
			storage_rate=peak, storage_requests=len(starts), instances=[n.name for n in self.nodes])
