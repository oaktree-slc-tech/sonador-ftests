'''	Fault tests for deferred resource deletion (oak-tree/medical-imaging/sonador-ftests#5, section 5).

	Each case changes the deployment described by `SONADOR_FTESTS_DEPLOYMENT` (see `deferred_harness`)
	and restores it afterwards. Run them only against a disposable deployment: they kill and pause
	instances, slow and stop the store, pause the database, change configurations and write to the
	plugin's tables.

	Precise timing comes from the database, not from sleeps: a case that needs a worker stopped at a
	known point takes a row lock the worker's next statement needs (`Database.holding`), so the worker
	waits there; the case then pauses or kills it. The plugin is unchanged.

	The settings these cases assume for the deployment (short times, so that a case finishes in minutes):
	`OwnershipSeconds` 15, `SelfCheckSeconds` 10, `RequestTimeoutSeconds` 5, `PurgeGraceSeconds` 5,
	`MaxOpenJobs` 5, at least two instances with deletion jobs and the worker.
'''
import json, time, uuid, unittest

import requests

from sqlalchemy import text

from tests.deferred_harness import Deployment, NotDescribed, Background, restore_all, wait_for
from tests.tests_deferred_deletion import synthetic_study

OPEN_STATES = ('accepted', 'removing', 'paused', 'removed', 'failed-retryable', 'failed-permanent', 'conflict')
HOLD_RELEASE_KEY = 'DeferredDelete.TakeoverHoldReleaseSeconds'


class Study(object):
	def __init__(self, id, instances, files):
		self.id, self.instances, self.files = id, instances, files


class FaultBase(unittest.TestCase):
	PART = 'deletion-jobs'
	INSTANCES = 2

	def setUp(self):
		self.d = Deployment.load()
		self.nodes = self.d.running(self.PART, self.INSTANCES)
		self.db = self.d.needs_database()
		self.avoid = set()            # instances whose Python views wait on a held native call
		self.addCleanup(self.d.restore)
		self.addCleanup(self.release_open_work)
		self.store_active()

	def store_active(self):
		'''	Each case starts with the storage provider active on its instances. An index entry whose object
			is not in the store (left by an earlier interrupted case) fails the self-check of every instance,
			and would otherwise be reported as a refusal by every case that follows.
		'''
		for n in self.nodes:
			wait_for(lambda: n.get('/sonador/storage').json().get('Active'), 60, 2,
				'the storage provider of %s is not active before the case: %r' % (n.name, n.get('/sonador/storage').json()))

	def remove_left_study(self, study_id):
		'''	Removes a study through the core, with the instances still configured as the case left them,
			if the case did not remove it
		'''
		self.release_open_work()
		node = self.live_node()
		if node.get('/studies/' + study_id).status_code == 200:
			node.delete('/studies/' + study_id)

	def live_node(self, but=None):
		for n in self.nodes:
			if n is not but and n.name not in self.avoid and n.container.state() == 'running' and n.up():
				return n
		raise AssertionError('no instance answers')

	# Data

	def upload(self, node=None, series=1, per_series=2, files=None):
		node = node or self.live_node()
		files = files or synthetic_study('FT5-' + uuid.uuid4().hex[:8], series=series, per_series=per_series)
		ids, study = [], None
		for data in files:
			r = self.store(node, data)
			self.assertEqual(r.status_code, 200, r.text[:300])
			body = r.json()
			ids.append(body['ID'])
			study = body['ParentStudy']
		return Study(study, ids, files)

	def store(self, node, data):
		return node.post('/instances', data=data, headers={'Content-Type': 'application/dicom'})

	def sibling(self, data):
		'''	A new instance (new SOP Instance UID) in the series of `data`: an upload that writes, unlike a
			repeat of a stored instance, which Orthanc answers without writing
		'''
		import io
		import pydicom
		from pydicom.uid import generate_uid
		ds = pydicom.dcmread(io.BytesIO(data))
		ds.SOPInstanceUID = ds.file_meta.MediaStorageSOPInstanceUID = generate_uid()
		buf = io.BytesIO()
		ds.save_as(buf)
		return buf.getvalue()

	def present(self, node, instance_id):
		return node.get('/instances/' + instance_id).status_code == 200

	def hang_deletes(self, instance_ids):
		'''	The proxy mode that holds Orthanc's DELETE requests for these instances' objects only. The
			storage provider's requests (the Python SDK) pass: they are the job's own checks and removals.
		'''
		keys = self.keys(instance_ids)
		return 'hang ' + ' '.join(self.d.storage.hold_native_deletes(keys)) if keys else 'hang DELETE+/-none-'

	def keys(self, instance_ids, fresh=False):
		'''	The names of the objects of the instances' DICOM files, as the storage plugin names them. Names
			read once are remembered, so that they are still known after the index rows are removed.
		'''
		known = self.__dict__.setdefault('_keys', {})
		missing = [i for i in instance_ids if fresh or i not in known]
		if missing:
			for publicid, key in self.db.rows('''SELECT r.publicid, a.uuid FROM attachedfiles a JOIN resources r ON r.internalid = a.id
					WHERE r.publicid = ANY(:ids) AND a.filetype = 1''', ids=missing):
				known[publicid] = self.d.storage.name(key)
		return [known[i] for i in instance_ids if i in known]

	def object_present(self, key):
		return self.d.object_present(key)

	# Jobs, read from the database while a native call may be held

	def defer(self, node, study_id, expect=202):
		r = node.delete('/studies/' + study_id, headers={'Prefer': 'respond-async'})
		self.assertEqual(r.status_code, expect, r.text[:300])
		return r.json().get('ID') if expect == 202 else r

	def state(self, job_id):
		return self.db.value('SELECT state FROM sonador_deletion_job WHERE id = :j', j=job_id)

	def wait_state(self, job_id, states, timeout=120):
		states = (states,) if isinstance(states, str) else tuple(states)
		try:
			return wait_for(lambda: (lambda s: s if s in states else None)(self.state(job_id)), timeout, 1)
		except AssertionError:
			raise AssertionError('job %s did not reach %s in %ss: state %s, owner %s, holds %r, objects %r' % (
				job_id, '/'.join(states), timeout, self.state(job_id), self.owner_epoch(job_id), self.holds(job_id),
				self.db.rows('SELECT index_state, object_state, count(*) FROM sonador_deletion_object WHERE job_id = :j GROUP BY 1, 2', j=job_id)))

	def job(self, job_id):
		r = self.live_node().get('/sonador/deletions/' + job_id)
		self.assertEqual(r.status_code, 200, r.text[:300])
		return r.json()

	def holds(self, job_id):
		return [dict(zip(('Epoch', 'Step', 'LateStep', 'ReleasedBy', 'ReleasedAt'), r)) for r in self.db.rows(
			'''SELECT epoch, step, late_step, coalesce(released_by, ''), released_at FROM sonador_deletion_hold
			WHERE job_id = :j ORDER BY id''', j=job_id)]

	def unreleased(self, job_id):
		return [h for h in self.holds(job_id) if not h['ReleasedAt']]

	def owner_epoch(self, job_id):
		return self.db.value('SELECT owner_epoch FROM sonador_deletion_job WHERE id = :j', j=job_id)

	def node_of(self, epoch):
		'''	The described instance of a process epoch: one of the case's instances, or another instance
			of the deployment
		'''
		host = self.db.value('SELECT hostname FROM sonador_deferred_process WHERE epoch = :e', e=epoch)
		return next((n for n in self.nodes + [i for i in self.d.instances if i not in self.nodes]
			if host in (n.name, n.spec['container'], n.url.split('//')[1].split(':')[0])), None)

	def executing(self, job_id):
		return [r[0] for r in self.db.rows('''SELECT owner_publicid FROM sonador_deletion_object
			WHERE job_id = :j AND index_state = 'executing' ''', j=job_id)]

	def taken_over(self, job_id, former):
		return wait_for(lambda: (lambda e: e if e and e != former else None)(self.owner_epoch(job_id)), 120, 0.5,
			'the job was not taken over from %s' % former)

	def held_step(self, study, proxy):
		'''	A deferred request for `study` whose storage removals the proxy holds. The owner's first step
			is sent (the index is changed) and its native call waits on the store.

			@returns (job id, owner node, owner epoch, the step's instance ids)
		'''
		proxy.set(self.hang_deletes(study.instances))
		job_id = self.defer(self.live_node(), study.id)
		step = wait_for(lambda: self.executing(job_id), 60, 0.1, 'no step was prepared')
		# Only the step stays held (held requests follow the mode): removals of the study's other
		# instances, by the core or another route, reach the store
		proxy.set(self.hang_deletes(step))
		epoch = self.owner_epoch(job_id)
		node = self.node_of(epoch)
		self.assertIsNotNone(node, 'the owner %s is not a described instance' % epoch)
		self.avoid.add(node.name)
		return job_id, node, epoch, step

	def release_open_work(self):
		'''	Release the holds and cancel the jobs a failed case leaves open, so the next case starts clean
		'''
		if self.d.store_proxy is not None:
			self.d.store_proxy.set('pass')
		self.avoid.clear()
		try:
			node = self.live_node()
		except AssertionError:
			return
		for jid, state in self.db.rows("SELECT id, state FROM sonador_deletion_job WHERE state NOT IN ('purged', 'cancelled', 'superseded')"):
			for h in self.db.rows("SELECT epoch FROM sonador_deletion_hold WHERE job_id = :j AND released_at IS NULL", j=jid):
				node.post('/sonador/deletions/%s/release-hold' % jid, json={'Epoch': h[0]})
			if state in ('accepted', 'paused', 'failed-retryable', 'failed-permanent', 'conflict'):
				node.post('/sonador/deletions/%s/cancel' % jid, json={})
		# One job runs at a time: the next case waits for these to close
		wait_for(lambda: not self.db.value("SELECT count(*) FROM sonador_deletion_job WHERE state NOT IN ('purged', 'cancelled', 'superseded', 'failed-permanent', 'conflict')"),
			240, 2, 'jobs left open by the case did not close')

	def release_holds(self, job_id):
		'''	Release the job's unreleased takeover holds through the operator's route
		'''
		node = self.live_node()
		for h in self.holds(job_id):
			if not h['ReleasedAt']:
				r = node.post('/sonador/deletions/%s/release-hold' % job_id, json={'Epoch': h['Epoch']})
				self.assertLess(r.status_code, 300, r.text[:300])

	def set_hold_release(self, seconds):
		'''	The hold release time, written to the configuration table directly so that it can be shorter
			than its lower limit (3600 s) for the duration of the case
		'''
		before = self.db.rows('SELECT value FROM sonador_server_configuration WHERE key = :k', k=HOLD_RELEASE_KEY)
		self.db.rows('''INSERT INTO sonador_server_configuration (key, value, updated_at, updated_by)
			VALUES (:k, CAST(:v AS jsonb), now(), 'ftests') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
			RETURNING key''', k=HOLD_RELEASE_KEY, v=json.dumps(seconds))

		def restore():
			if before:
				self.db.rows('UPDATE sonador_server_configuration SET value = CAST(:v AS jsonb) WHERE key = :k RETURNING key',
					k=HOLD_RELEASE_KEY, v=json.dumps(before[0][0]))
			else:
				self.db.rows('DELETE FROM sonador_server_configuration WHERE key = :k RETURNING key', k=HOLD_RELEASE_KEY)
		self.addCleanup(restore)

	def assert_untouched(self, study, node=None):
		node = node or self.live_node()
		for i in study.instances:
			self.assertTrue(self.present(node, i), 'instance %s outside the job was deleted' % i)

	def logged(self, text, since):
		return [n.name for n in self.nodes if text in n.container.logs(since)]


class TakeoverFaults(FaultBase):
	'''	A worker stopped with a step in progress, and what the next owner does (section 5: worker crash,
		ownership expiry, takeover, the former worker staying away or coming back)
	'''

	def setUp(self):
		super().setUp()
		self.proxy = self.d.needs_store_proxy()

	def test_a_native_call_held_past_ownership_expiry_is_taken_over_and_its_return_writes_nothing(self):
		control, study = self.upload(), self.upload(per_series=3)
		job_id, owner, epoch, step = self.held_step(study, self.proxy)
		self.taken_over(job_id, epoch)
		holds = [h for h in self.holds(job_id) if h['Epoch'] == epoch]
		self.assertEqual(len(holds), 1, holds)
		self.assertEqual(holds[0]['LateStep'], 'possible')
		self.assertEqual(set(holds[0]['Step']), set(step), 'the hold names the step the former owner prepared')
		# The new owner's own steps go through; the former owner's call stays held
		self.proxy.set(self.hang_deletes(step))
		generation = self.db.value('SELECT generation FROM sonador_deletion_job WHERE id = :j', j=job_id)
		self.proxy.set('pass')
		hold = wait_for(lambda: next((h for h in self.holds(job_id) if h['Epoch'] == epoch and h['ReleasedBy']), None), 60, 1)
		self.assertEqual((hold['LateStep'], hold['ReleasedBy']), ('sent', 'owner'))
		self.assertEqual(self.db.value('''SELECT count(*) FROM sonador_deletion_object WHERE job_id = :j
			AND generation IS NOT NULL AND generation < :g AND index_state = 'index-removed' ''', j=job_id, g=generation), 0,
			'the former owner wrote a step result after it lost the job')
		self.avoid.clear()
		self.wait_state(job_id, 'purged', 180)
		self.assert_untouched(control)

	def test_a_killed_owner_leaves_a_hold_that_its_restart_does_not_release(self):
		control, study = self.upload(), self.upload(per_series=3)
		job_id, owner, epoch, step = self.held_step(study, self.proxy)
		left = self.keys(step) or []
		owner.container.kill()
		self.proxy.set('pass')
		self.taken_over(job_id, epoch)
		other = self.live_node(but=owner)
		self.assertGreaterEqual(self.store(other, self.sibling(study.files[-1])).status_code, 400, 'an upload for the open job was accepted')
		self.wait_state(job_id, 'removed', 180)
		self.assertTrue(any(h['Epoch'] == epoch and not h['ReleasedBy'] for h in self.holds(job_id)))
		# The former owner's host comes back: a new process, which is no proof that the old call ended
		owner.container.start()
		owner.wait_up()
		time.sleep(10)
		self.assertEqual(self.state(job_id), 'removed')
		self.assertTrue(any(h['Epoch'] == epoch and not h['ReleasedBy'] for h in self.holds(job_id)), 'a restart released the hold')
		self.assertGreaterEqual(self.store(other, self.sibling(study.files[-1])).status_code, 400)
		# An operator who has confirmed the former process is gone releases it
		r = other.post('/sonador/deletions/%s/release-hold' % job_id, json={'Epoch': epoch})
		self.assertEqual(r.status_code, 200, r.text[:300])
		self.avoid.clear()
		self.wait_state(job_id, 'purged', 180)
		for key in left:
			self.assertFalse(self.object_present(key), 'the object the killed owner left was not removed')
		self.assertEqual(self.store(other, study.files[-1]).status_code, 200, 'the upload is accepted after the job is purged')
		self.assert_untouched(control)

	def run_release_by_time(self, resume):
		self.set_hold_release(20)
		started = '%ds' % 1
		since = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime())
		control, study = self.upload(), self.upload(per_series=3)
		job_id, owner, epoch, step = self.held_step(study, self.proxy)
		former_keys = self.keys(step) or []
		owner.container.pause()
		self.taken_over(job_id, epoch)
		self.proxy.set(self.hang_deletes(step))
		self.wait_state(job_id, 'purged', 240)
		hold = next(h for h in self.holds(job_id) if h['Epoch'] == epoch)
		self.assertEqual((hold['ReleasedBy'], hold['LateStep']), ('time', 'possible'))
		self.assertEqual(set(hold['Step']), set(step), 'the job names the identifiers of the possible late step')
		self.assertTrue(self.logged(job_id, since), 'no instance logged the release by time')
		# A new upload of the step's instance, then the former owner resumes or dies
		again = self.store(self.live_node(but=owner), study.files[study.instances.index(step[0])])
		self.assertEqual(again.status_code, 200, again.text[:300])
		new_keys = self.keys([again.json()['ID']], fresh=True)
		self.assertTrue(set(new_keys).isdisjoint(former_keys), 'the new upload has new storage keys')
		if resume:
			owner.container.unpause()
		else:
			owner.container.kill()
		self.proxy.set('pass')
		self.avoid.clear()
		if resume:
			owner.wait_up()
		time.sleep(5)
		hold = next(h for h in self.holds(job_id) if h['Epoch'] == epoch)
		self.assertEqual((hold['ReleasedBy'], hold['LateStep']), ('time', 'possible'), 'the record of the possible step stays')
		self.assertTrue(self.present(self.live_node(), again.json()['ID']), 'the new upload was deleted')
		for key in new_keys:
			self.assertTrue(self.object_present(key), 'the object of the new upload was deleted')
		self.assert_untouched(control)

	def test_a_former_worker_whose_call_was_held_and_that_resumes_after_a_release_by_time_deletes_nothing_new(self):
		self.run_release_by_time(resume=True)

	def test_a_former_worker_whose_call_was_held_and_that_dies_after_a_release_by_time_leaves_the_step_named(self):
		self.run_release_by_time(resume=False)

	def test_a_worker_paused_with_a_step_prepared_is_taken_over(self):
		'''	The owner is paused as soon as its step is recorded: before its native call or while it waits
			on the store (both are possible; the case reports which). Either way the job is taken over and
			finishes, and the former owner's report decides its hold.
		'''
		control, study = self.upload(), self.upload(per_series=3)
		job_id, owner, epoch, step = self.held_step(study, self.proxy)
		owner.container.pause()
		sent = not any(self.db.value('SELECT count(*) FROM resources WHERE publicid = :p', p=i) for i in step)
		self.taken_over(job_id, epoch)
		self.proxy.set(self.hang_deletes(step))
		owner.container.unpause()
		self.proxy.set('pass')
		hold = wait_for(lambda: next((h for h in self.holds(job_id) if h['Epoch'] == epoch and h['ReleasedBy']), None), 90, 1)
		self.assertEqual(hold['ReleasedBy'], 'owner')
		self.assertEqual(hold['LateStep'], 'sent' if sent else hold['LateStep'])
		self.assertIn(hold['LateStep'], ('sent', 'not-sent'))
		self.avoid.clear()
		self.wait_state(job_id, 'purged', 180)
		self.assert_untouched(control)


class BarrierFaults(FaultBase):
	'''	A worker stopped after it records a step and before it sends it (section 5). The point is reached
		through the test-only barrier of `barrier/sitecustomize.py`, loaded only into a test deployment.
	'''

	def setUp(self):
		super().setUp()
		self.barrier = self.d.needs_barrier()

	def stopped_before_sending(self, study):
		'''	@returns (job id, owner node, owner epoch, the recorded step), the owner waiting at the barrier
		'''
		self.barrier.arm()
		job_id = self.defer(self.live_node(), study.id)
		reached = wait_for(self.barrier.reached, 60, 0.1, 'no worker reached the barrier')
		(epoch, step), = reached.items()
		node = self.node_of(epoch)
		self.assertIsNotNone(node)
		self.assertEqual(set(step), set(self.executing(job_id)), 'the barrier is after the step is recorded')
		for i in step:
			self.assertEqual(self.db.value('SELECT count(*) FROM resources WHERE publicid = :p', p=i), 1, 'the step was not sent yet')
		return job_id, node, epoch, step

	def test_a_worker_paused_before_it_sends_a_step_is_taken_over(self):
		control, study = self.upload(), self.upload(per_series=3)
		job_id, owner, epoch, step = self.stopped_before_sending(study)
		owner.container.pause()
		self.barrier.release()
		self.taken_over(job_id, epoch)
		self.wait_state(job_id, 'removed', 180)
		hold = next(h for h in self.holds(job_id) if h['Epoch'] == epoch)
		self.assertEqual((hold['LateStep'], hold['ReleasedBy']), ('possible', ''))
		owner.container.unpause()
		hold = wait_for(lambda: next((h for h in self.holds(job_id) if h['Epoch'] == epoch and h['ReleasedBy']), None), 90, 1)
		self.assertEqual(hold['ReleasedBy'], 'owner')
		self.wait_state(job_id, 'purged', 180)
		self.assert_untouched(control)

	def run_release_by_time(self, resume):
		self.set_hold_release(20)
		since = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime())
		control, study = self.upload(), self.upload(per_series=3)
		job_id, owner, epoch, step = self.stopped_before_sending(study)
		owner.container.pause()
		self.barrier.release()
		self.taken_over(job_id, epoch)
		self.wait_state(job_id, 'purged', 240)
		hold = next(h for h in self.holds(job_id) if h['Epoch'] == epoch)
		self.assertEqual((hold['ReleasedBy'], hold['LateStep']), ('time', 'possible'))
		self.assertEqual(set(hold['Step']), set(step), 'the job names the identifiers of the possible late step')
		self.assertTrue([n for n in self.logged('released by time', since)], 'no instance logged the release by time')
		other = self.live_node(but=owner)
		# A new upload of the step's instance, and an unrelated one, before the former owner returns
		again = self.store(other, study.files[study.instances.index(step[0])])
		self.assertEqual(again.status_code, 200, again.text[:300])
		unrelated = self.upload(other)
		if resume:
			owner.container.unpause()
			owner.wait_up()
		else:
			owner.container.kill()
		time.sleep(10)
		hold = next(h for h in self.holds(job_id) if h['Epoch'] == epoch)
		self.assertEqual((hold['ReleasedBy'], hold['LateStep']), ('time', 'possible'), 'the record of the possible step stays')
		# At most the one step: nothing outside the step's identifiers was deleted
		self.assert_untouched(control, other)
		self.assert_untouched(unrelated, other)
		if not resume:
			self.assertTrue(self.present(other, again.json()['ID']), 'a dead former owner deleted the new upload')
		return again.json()['ID']

	def test_a_former_worker_that_resumes_after_a_release_by_time_sends_one_step_at_most(self):
		self.run_release_by_time(resume=True)

	def test_a_former_worker_that_dies_after_a_release_by_time_leaves_the_possible_step_named(self):
		self.run_release_by_time(resume=False)

	def test_a_worker_killed_with_a_step_recorded_and_not_sent_deletes_nothing_stored_after_acceptance(self):
		control, study = self.upload(), self.upload(per_series=3)
		job_id, owner, epoch, step = self.stopped_before_sending(study)
		owner.container.kill()
		self.barrier.release()
		other = self.live_node(but=owner)
		# Storing the instance again before the takeover: refused, so nothing stored after acceptance can be deleted
		self.assertGreaterEqual(self.store(other, self.sibling(study.files[study.instances.index(step[0])])).status_code, 400)
		self.taken_over(job_id, epoch)
		self.wait_state(job_id, 'removed', 180)
		self.assertTrue(any(h['Epoch'] == epoch and not h['ReleasedBy'] for h in self.holds(job_id)))
		other.post('/sonador/deletions/%s/release-hold' % job_id, json={'Epoch': epoch})
		self.wait_state(job_id, 'purged', 180)
		self.assert_untouched(control, other)


class GuardFaults(FaultBase):
	'''	The database guard (section 5: dropped or disabled while jobs are open, other isolation levels,
		rewrites, and turning it off while a step is prepared)
	'''

	def open_job(self):
		proxy = self.d.needs_store_proxy()
		study = self.upload(per_series=3)
		job_id, owner, epoch, step = self.held_step(study, proxy)
		return study, job_id, proxy, step

	def steps(self, job_id):
		return {r[0] for r in self.db.rows('SELECT DISTINCT step FROM sonador_deletion_object WHERE job_id = :j AND step IS NOT NULL', j=job_id)}

	def test_with_the_guard_disabled_no_request_is_accepted_no_job_claimed_and_no_step_sent(self):
		study, job_id, proxy, step = self.open_job()
		self.db.rows('ALTER TABLE resources DISABLE TRIGGER sonador_deletion_guard; SELECT 1')
		self.addCleanup(lambda: self.db.rows('ALTER TABLE resources ENABLE TRIGGER sonador_deletion_guard; SELECT 1'))
		other = self.upload()
		r = self.live_node().delete('/studies/' + other.id, headers={'Prefer': 'respond-async'})
		self.assertNotEqual(r.status_code, 202, 'a deferred request was accepted without the guard')
		self.assertTrue(r.json().get('Reason'), r.text[:300])
		before = self.steps(job_id)
		proxy.set('pass')
		self.avoid.clear()
		time.sleep(25)
		self.assertEqual(self.steps(job_id), before, 'a step was prepared without the guard')
		self.assertTrue(self.present(self.live_node(), other.instances[0]))
		self.db.rows('ALTER TABLE resources ENABLE TRIGGER sonador_deletion_guard; SELECT 1')
		# No step renews the ownership while the guard is off. Once it has expired, the claim after the
		# guard returns is a takeover with a hold (S-2), released here by the operator's route
		wait_for(lambda: self.state(job_id) == 'purged' or self.unreleased(job_id), 120, 2)
		self.release_holds(job_id)
		self.wait_state(job_id, 'purged', 180)

	def test_a_guarded_write_at_another_isolation_level_and_a_file_rewrite_are_refused(self):
		study, job_id, proxy, step = self.open_job()
		target = next(i for i in study.instances if i not in step)
		internal = self.db.value('SELECT internalid FROM resources WHERE publicid = :p', p=target)
		from sqlalchemy import create_engine, text
		from sqlalchemy.exc import DBAPIError
		engine = create_engine(self.d.spec['database']['url'])
		try:
			with engine.connect() as conn:
				conn.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ'))
				with self.assertRaises(DBAPIError) as caught:
					conn.execute(text('''INSERT INTO resources (resourcetype, publicid, parentid)
						VALUES (3, :p, (SELECT parentid FROM resources WHERE internalid = :i))'''), {'p': 'ft5-' + uuid.uuid4().hex, 'i': internal})
				self.assertIn('sonador-deletion-guard: refused at isolation level', str(caught.exception))
			with engine.connect() as conn:
				with self.assertRaises(DBAPIError) as caught:
					conn.execute(text("UPDATE attachedfiles SET uuid = uuid WHERE id = :i AND filetype = 1"), {'i': internal})
				self.assertIn('sonador-deletion-guard: the resource is being removed', str(caught.exception))
		finally:
			engine.dispose()
		proxy.set('pass')
		self.avoid.clear()
		self.wait_state(job_id, 'purged', 180)

	def test_the_guard_cannot_be_turned_off_while_a_step_is_prepared(self):
		study, job_id, proxy, step = self.open_job()
		r = self.live_node().post('/sonador/deletions/guard/disable', json={})
		self.assertEqual(r.status_code, 409, r.text[:300])
		self.assertTrue(self.live_node().get('/sonador/deletions/guard').json()['Enabled'])
		proxy.set('pass')
		self.avoid.clear()
		self.wait_state(job_id, 'purged', 180)


class StoreAndDatabaseFaults(FaultBase):
	'''	Faults injected during removal (section 5: storage slowdown, a hung request, a database
		interruption, a rolling deployment)
	'''

	def big_job(self, per_series=12):
		control = self.upload()
		study = self.upload(per_series=per_series)
		return control, study, self.defer(self.nodes[0], study.id)

	def assert_views_answer(self, limit_seconds=5):
		started = time.monotonic()
		r = self.live_node().get('/sonador/deletions?limit=1', timeout=limit_seconds + 5)
		self.assertEqual(r.status_code, 200)
		self.assertLess(time.monotonic() - started, limit_seconds, 'the Python views stopped answering')

	def test_removal_finishes_through_a_storage_slowdown(self):
		proxy = self.d.needs_store_proxy()
		control, study, job_id = self.big_job()
		with proxy.mode('slow 1.5'):
			wait_for(lambda: self.executing(job_id) or self.job(job_id)['State'] in ('removed', 'purged'), 60, 0.2)
			self.assert_views_answer()
			time.sleep(10)
		self.wait_state(job_id, 'purged', 180)
		self.assert_untouched(control)

	def test_a_hung_store_request_ends_by_its_timeout_and_the_views_answer(self):
		'''	The provider's requests (the Python SDK) are held. Each is observed entering the hold, and each
			has to end by the SDK's own timeout while the hold is still in place: a read timeout of half of
			RequestTimeoutSeconds (OD-27; no deadline for the whole request). The instance that sent it
			keeps answering its Python views meanwhile.
		'''
		proxy = self.d.needs_store_proxy()
		timeout = self.nodes[0].config()['Sonador'].get('Storage', {}).get('RequestTimeoutSeconds', 30)
		read_timeout = float(timeout) / 2.0
		control, study, job_id = self.big_job(per_series=4)
		wait_for(lambda: self.job(job_id)['State'] in ('removing', 'removed'), 60, 0.2)
		since = time.time()
		agent = self.d.storage.provider_agent
		with proxy.mode('hang ' + agent):
			held = wait_for(lambda: [s for s in proxy.starts(since) if agent in s[3]], read_timeout * 4 + 30, 0.2,
				'no provider request entered the hold')
			# While a request is held: the Python views of the instance that sent it, timed. Each probe
			# counts only if the proxy shows that instance's request still held after the probe ended
			probes = {}
			for t, peer, line, _ in held:
				if peer in probes:
					continue
				node = next((n for n in self.nodes if peer in n.container.address()), None)
				self.assertIsNotNone(node, 'the request came from %s, not a described instance' % peer)
				started, at = time.monotonic(), time.time()
				status = node.get('/sonador/deletions?limit=1', timeout=10).status_code
				probes[peer] = {'node': node.name, 'start': t, 'probe_at': at, 'probe_end': time.time(),
					'view_seconds': round(time.monotonic() - started, 3), 'status': status}
			ended = wait_for(lambda: proxy.abandoned(since), read_timeout * 3 + 10, 0.2, 'a held provider request did not end while the hold was in place')
			for t, peer, seconds, line, agent in ended:
				self.assertIn(self.d.storage.provider_agent, agent)
				self.assertGreaterEqual(seconds, read_timeout - 0.5, 'a held request ended before its timeout: %s' % line)
				self.assertLessEqual(seconds, read_timeout + 2.0, 'a held request outlived its read timeout: %s after %.1fs' % (line, seconds))
			for peer, probe in probes.items():
				ends = [t for t, p, _, _, _ in ended if p == peer and t >= probe['start']]
				self.assertTrue(ends, 'the held request of %s was not seen to end' % probe['node'])
				self.assertGreater(min(ends), probe['probe_end'], 'the probe of %s was not taken while its request was held' % probe['node'])
				self.assertEqual(probe['status'], 200, probe)
				self.assertLess(probe['view_seconds'], 5, 'the Python views of %s stopped answering while its request was held' % probe['node'])
		self.report('provider-timeout', read_timeout=read_timeout, held=[(l, round(s, 3)) for _, _, s, l, _ in ended],
			starts=len(held), probes=[dict(p, start=round(p['start'], 3)) for p in probes.values()])
		self.wait_state(job_id, 'purged', 240)
		self.assert_untouched(control)

	def report(self, name, **values):
		from tests.deferred_load import write_report
		write_report(name, values)

	def test_removal_finishes_after_a_database_interruption(self):
		control, study, job_id = self.big_job()
		wait_for(lambda: self.executing(job_id) or self.job(job_id)['State'] in ('removed', 'purged'), 60, 0.2)
		with self.db.interrupted():
			time.sleep(12)
		self.wait_state(job_id, 'purged', 240)
		self.assert_untouched(control)
		for i in study.instances:
			self.assertFalse(self.present(self.live_node(), i))

	def test_removal_finishes_through_a_rolling_restart(self):
		control, study, job_id = self.big_job(per_series=20)
		for node in self.nodes:
			node.container.restart()
			node.wait_up()
		self.wait_state(job_id, 'purged', 300)
		self.assert_untouched(control)

	def test_a_study_removed_and_uploaded_again_with_the_same_identifiers(self):
		study = self.upload(per_series=3)
		job_id = self.defer(self.nodes[0], study.id)
		self.wait_state(job_id, 'purged', 120)
		again = self.upload(files=study.files)
		self.assertEqual(again.id, study.id, 'the same identifiers give the same Orthanc identifiers')
		for i in again.instances:
			self.assertTrue(self.present(self.live_node(), i))
		self.assertEqual(self.live_node().get('/studies/' + again.id).status_code, 200)
		second = self.defer(self.nodes[0], again.id)
		self.assertNotEqual(second, job_id, 'a new job, not the purged one')
		self.wait_state(second, 'purged', 120)

	def test_a_cache_rebuild_while_a_job_is_open_does_not_bring_the_resource_back(self):
		proxy = self.d.needs_store_proxy()
		study = self.upload(per_series=3)
		job_id, owner, epoch, step = self.held_step(study, proxy)
		node = self.live_node()
		r = node.post('/cache/admin/rebuild', json={'rebuild': True}, timeout=300)
		self.assertLess(r.status_code, 300, r.text[:300])
		self.assertFalse((r.json() or {}).get('errors'), 'the rebuild reported errors: %s' % str(r.json())[:500])
		for path in ('/cache/studies?StudyInstanceUID=*', '/studies'):
			self.assertNotIn(study.id, node.get(path).text, '%s shows the study being removed after a rebuild' % path)
		self.assertEqual(node.get('/studies/' + study.id).status_code, 404)
		proxy.set('pass')
		self.avoid.clear()
		self.wait_state(job_id, 'purged', 180)


class ProviderFaults(FaultBase):
	'''	The storage provider of each instance (section 5: an inactive provider, an instance configured
		for another bucket, different pacing intervals)
	'''
	INSTANCES = 2

	def refused(self, node, reason=None, study=None):
		study = study or self.upload(node)
		r = node.delete('/studies/' + study.id, headers={'Prefer': 'respond-async'})
		self.assertEqual(r.status_code, 503, r.text[:300])
		body = r.json()
		self.assertTrue(body.get('Reason'), body)
		if reason:
			self.assertEqual(body['Reason'], reason)
		self.assertEqual(node.get('/studies/' + study.id).status_code, 200, 'a refused request removed the study')
		return body

	def reconcile_refused(self, node):
		r = node.post('/sonador/storage/reconcile', json={})
		self.assertGreaterEqual(r.status_code, 400, r.text[:300])
		self.assertTrue(r.json().get('Reason'), r.text[:300])

	def test_an_inactive_provider_refuses_deferred_requests_and_reconciliation_with_the_reason(self):
		proxy = self.d.needs_store_proxy()
		study = self.upload(self.nodes[0])
		with proxy.mode('refuse'):
			wait_for(lambda: not self.nodes[0].get('/sonador/storage').json().get('Active'), 90, 2,
				'the self-check did not make the provider inactive')
			status = self.nodes[0].get('/sonador/storage').json()
			self.assertTrue(status.get('Reason'), status)
			self.refused(self.nodes[0], study=study)
			self.reconcile_refused(self.nodes[0])
		wait_for(lambda: self.nodes[0].get('/sonador/storage').json().get('Active'), 90, 2)

	def test_an_instance_configured_for_another_bucket_makes_the_instances_disagree(self):
		other = self.nodes[-1]
		other.reconfigure(self.d.storage.point_at(self.d.storage.bucket + '-other'))
		status = wait_for(lambda: (lambda s: s if s.get('Agreed') is False else None)(self.nodes[0].get('/sonador/storage').json()), 90, 2,
			'the instances still agree: %r' % self.nodes[0].get('/sonador/storage').json())
		self.assertGreater(len({i.get('Identity') for i in status['Instances']}), 1, status['Instances'])
		self.refused(self.nodes[0])
		self.reconcile_refused(self.nodes[0])

	def test_instances_with_different_pacing_intervals_use_the_larger(self):
		other = self.nodes[-1]
		mine = self.nodes[0].config()['Sonador']['Storage'].get('ThrottleMs', 200)
		other.reconfigure(lambda c: c['Sonador']['Storage'].update({'ThrottleMs': mine * 3}))
		status = wait_for(lambda: (lambda s: s if s.get('IntervalsAgree') is False else None)(self.nodes[0].get('/sonador/storage').json()), 90, 2)
		self.assertEqual(status.get('EffectiveThrottleMs'), mine * 3, status)


class StoreChangeFaults(FaultBase):
	'''	The store changed with work open (section 5): the job waits and says why, a reconciliation run
		stops, nothing is reported removed by a check of the other store, and both continue when the
		earlier configuration returns.
	'''

	def setUp(self):
		super().setUp()
		self.proxy = self.d.needs_store_proxy()
		self.other_bucket = self.d.storage.bucket + '-other'
		self.d.storage.create(self.other_bucket)

	def everywhere(self, change):
		for n in self.nodes:
			n.reconfigure(change)

	def changes(self):
		'''	The changes of the store's identity this deployment's storage plugin allows: the bucket, and for
			an Orthanc Team plugin the root path and the naming structure
		'''
		return self.d.storage.changes(self.other_bucket)

	def test_a_job_waits_while_the_store_differs_and_continues_when_it_returns(self):
		for label, change in self.changes():
			with self.subTest(label):
				study = self.upload(per_series=3)
				job_id, owner, epoch, step = self.held_step(study, self.proxy)
				self.everywhere(change)
				self.avoid.clear()
				self.proxy.set('pass')
				job = wait_for(lambda: (lambda j: j if j.get('Waiting') == 'storage-identity' else None)(self.job(job_id)), 120, 2,
					'the job does not say it waits for its store')
				confirmed = self.db.value("SELECT count(*) FROM sonador_deletion_object WHERE job_id = :j AND object_state = 'confirmed'", j=job_id)
				time.sleep(10)
				self.assertEqual(self.db.value("SELECT count(*) FROM sonador_deletion_object WHERE job_id = :j AND object_state = 'confirmed'", j=job_id),
					confirmed, 'an object was confirmed removed by a check of the other store')
				restore_all(self.nodes)
				# The change restarted the owner while its native call was held: its takeover hold
				# (late step possible) is released by the operator's route, as after any killed owner
				self.release_holds(job_id)
				self.wait_state(job_id, 'purged', 240)

	def test_a_reconciliation_run_stops_when_the_store_differs_and_resumes_after(self):
		'''	The run is held unfinished at a verified boundary, its first batch waiting on a lock of the
			run's records, while the store changes on every instance: it has to stop with the reason,
			refuse to resume against the other store, and complete once the configuration returns. A run
			that completed first does not count. Root path and naming changes need an Orthanc Team storage
			plugin (`changes()`).
		'''
		for label, change in self.changes():
			with self.subTest(label):
				self.orphans_in_store(20)
				with self.db.holding('LOCK TABLE sonador_storage_reconcile_object IN EXCLUSIVE MODE'):
					r = self.live_node().post('/sonador/storage/reconcile', json={})
					self.assertIn(r.status_code, (200, 201, 202), r.text[:300])
					run = r.json()['ID']
					wait_for(lambda: self.db.value('''SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'
						AND datname = current_database() AND query ILIKE '%%sonador_storage_reconcile_object%%' '''), 60, 0.2,
						'the run did not reach its first batch')
					self.assertEqual(self.db.value('SELECT state FROM sonador_storage_reconcile WHERE id = :i', i=run), 'running')
					self.everywhere(change)
				state = wait_for(lambda: (lambda j: j if j.get('State') in ('stopped', 'complete', 'finished') else None)(
					self.live_node().get('/sonador/storage/reconcile/' + run).json()), 180, 2)
				self.assertEqual(state['State'], 'stopped', state)
				self.assertTrue((state.get('Error') or '').startswith('storage-identity'), state)
				r = self.live_node().post('/sonador/storage/reconcile/%s/resume' % run, json={})
				self.assertEqual(r.status_code, 409, 'a run resumed against another store: %s' % r.text[:200])
				restore_all(self.nodes)
				r = self.live_node().post('/sonador/storage/reconcile/%s/resume' % run, json={})
				self.assertLess(r.status_code, 300, r.text[:300])
				wait_for(lambda: self.live_node().get('/sonador/storage/reconcile/' + run).json().get('State') == 'complete', 300, 2)

	def orphans_in_store(self, n):
		'''	Objects named as the storage plugin names attachments, that no attachment of the index has
		'''
		keys = [self.d.storage.name(str(uuid.uuid4())) for _ in range(n)]
		for k in keys:
			self.d.storage.put(k, b'ftests orphan')
		return keys

	def test_a_takeover_by_an_instance_configured_for_another_store_does_not_happen(self):
		study = self.upload(per_series=3)
		job_id, owner, epoch, step = self.held_step(study, self.proxy)
		others = [n for n in self.nodes if n is not owner]
		for n in others:
			n.reconfigure(self.d.storage.point_at(self.other_bucket))
		owner.container.pause()
		time.sleep(30)
		self.assertEqual(self.owner_epoch(job_id), epoch, 'an instance of another store took the job over')
		owner.container.unpause()
		restore_all(others)
		self.proxy.set('pass')
		self.avoid.clear()
		self.wait_state(job_id, 'purged', 240)


class ReconciliationFaults(FaultBase):
	'''	Reconciliation runs (section 5): concurrent starts, a process killed while listing and while
		removing, concurrent removal requests, objects written again, repeated reads, failed removals.
		Reconciliation removes every unreferenced object of the store: the store must be disposable.
	'''

	def setUp(self):
		super().setUp()
		self.bucket = self.d.storage.bucket
		self.no_unfinished_run()
		self.addCleanup(self.no_unfinished_run)

	def no_unfinished_run(self):
		'''	One run is unfinished at a time: a run that an earlier case left removing at its pace is
			waited for, so that the next case can start its own
		'''
		wait_for(lambda: not self.db.value("SELECT count(*) FROM sonador_storage_reconcile WHERE state IN ('running', 'removing')"),
			900, 5, 'a reconciliation run is still unfinished')

	def run_owner(self, run_id):
		epoch = wait_for(lambda: self.db.value('SELECT owner_epoch FROM sonador_storage_reconcile WHERE id = :i', i=run_id), 60, 0.2,
			'run %s has no owner' % run_id)
		node = self.node_of(epoch)
		if node is None:
			raise NotDescribed('the run\'s owner is not a described instance')
		return node

	def orphans(self, n):
		'''	Objects named as the storage plugin names attachments, that no attachment of the index has
		'''
		keys = [self.d.storage.name(str(uuid.uuid4())) for _ in range(n)]
		for k in keys:
			self.d.storage.put(k, b'ftests orphan')
		return keys

	def present(self, key):
		return self.d.object_present(key, bucket=self.bucket)

	def run_state(self, run_id, node=None):
		return (node or self.live_node()).get('/sonador/storage/reconcile/' + run_id).json()

	def start(self, node=None):
		r = (node or self.live_node()).post('/sonador/storage/reconcile', json={})
		self.assertIn(r.status_code, (200, 201, 202), r.text[:300])
		return r.json()['ID']

	def complete(self, run_id, timeout=300):
		return wait_for(lambda: (lambda j: j if j.get('State') in ('complete', 'finished') else None)(self.run_state(run_id)), timeout, 2,
			'run %s did not complete' % run_id)

	def finish(self, run_id, age=0, timeout=300):
		r = self.live_node().post('/sonador/storage/reconcile/%s/remove' % run_id, json={'SingleDatabase': True, 'MinimumAgeSeconds': age})
		self.assertLess(r.status_code, 300, r.text[:300])
		return wait_for(lambda: (lambda j: j if j.get('State') == 'finished' else None)(self.run_state(run_id)), timeout, 2)

	def test_two_runs_started_at_the_same_instant_make_one_run(self):
		calls = [Background(lambda n=n: n.post('/sonador/storage/reconcile', json={})) for n in self.nodes[:2]]
		answers = [c.join(60) for c in calls]
		accepted = [a for a in answers if a.status_code < 300]
		self.assertEqual(len(accepted), 1, [(a.status_code, a.text[:200]) for a in answers])
		refused = [a for a in answers if a.status_code >= 300]
		self.assertEqual(refused[0].status_code, 409)
		self.complete(accepted[0].json()['ID'])

	def kill_during(self, state, orphans=1500):
		keys = self.orphans(orphans)
		run_id = self.start()
		wait_for(lambda: self.run_state(run_id).get('State') == state or None, 120, 0.2)
		node = self.run_owner(run_id)
		node.container.kill()
		return keys, run_id, node

	def returning_owner(self, phase):
		'''	The owner's provider request is held at the proxy (that instance only) and the owner paused, so
			it holds a request across the takeover. Another worker takes the run over and finishes the phase.
			Then the request is released and the former owner resumed: it finds it has lost the run and
			writes nothing, so the run's records are what the new owner left.
		'''
		proxy = self.d.needs_store_proxy()
		self.orphans(200)
		if phase == 'running':
			since = time.time()
			listing = '%s&%s' % (self.d.storage.list_token(), self.d.storage.provider_agent)
			proxy.set('hang ' + listing)
			run_id = self.start()
			held = wait_for(lambda: [s for s in proxy.starts(since) if s[2].startswith('GET ') and self.d.storage.provider_agent in s[3]], 60, 0.2, 'no listing request')
			owner = next(n for n in self.nodes if held[0][1] in n.container.address())
			proxy.set('hang %s&peer:%s' % (listing, held[0][1]))
		else:
			run_id = self.start()
			self.complete(run_id)
			r = self.live_node().post('/sonador/storage/reconcile/%s/remove' % run_id, json={'SingleDatabase': True, 'MinimumAgeSeconds': 0})
			self.assertLess(r.status_code, 300, r.text[:300])
			wait_for(lambda: self.run_state(run_id).get('State') == 'removing' or None, 60, 0.2)
			owner = self.run_owner(run_id)
			since = time.time()
			address = owner.container.address()[0]
			agent = self.d.storage.provider_agent
			proxy.set('hang %s&peer:%s' % (agent, address))
			wait_for(lambda: [s for s in proxy.starts(since) if s[1] == address and agent in s[3]], 60, 0.2, 'the owner sent no request')
		former = self.db.value('SELECT owner_epoch FROM sonador_storage_reconcile WHERE id = :i', i=run_id)
		owner.container.pause()
		self.addCleanup(lambda: owner.container.state() == 'paused' and owner.container.unpause())
		self.avoid.add(owner.name)
		wait_for(lambda: (lambda e: e and e != former)(self.db.value('SELECT owner_epoch FROM sonador_storage_reconcile WHERE id = :i', i=run_id)),
			180, 1, 'the run was not taken over')
		done = 'complete' if phase == 'running' else 'finished'
		wait_for(lambda: self.run_state(run_id).get('State') == done or None, 600, 2, 'the new owner did not finish the phase')
		snapshot = lambda: (self.db.rows('SELECT state, generation, referenced, candidates, protected, "foreign", failed_batches FROM sonador_storage_reconcile WHERE id = :i', i=run_id),
			sorted(self.db.rows('SELECT name, list, outcome, error FROM sonador_storage_reconcile_object WHERE run_id = :i', i=run_id)))
		before = snapshot()
		resumed = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime())
		proxy.set('pass')
		owner.container.unpause()
		self.avoid.discard(owner.name)
		wait_for(lambda: 'Reconciliation run %s: lost to another worker' % run_id in owner.container.logs(resumed), 120, 1,
			'the former owner did not find that it had lost the run')
		time.sleep(5)
		self.assertEqual(snapshot(), before, 'the former owner wrote to the run after losing it')
		if phase == 'running':
			self.finish(run_id)

	def test_a_former_owner_that_returns_while_listing_writes_nothing(self):
		self.returning_owner('running')

	def test_a_former_owner_that_returns_while_removing_writes_nothing(self):
		self.returning_owner('removing')

	def test_a_process_killed_while_listing_is_continued_without_a_request(self):
		keys, run_id, node = self.kill_during('running')
		node.container.start()
		node.wait_up()
		self.complete(run_id, 600)
		self.finish(run_id)
		for k in keys[:20]:
			self.assertFalse(self.present(k))

	def test_a_process_killed_while_removing_is_continued_without_a_request(self):
		keys = self.orphans(1500)
		run_id = self.start()
		self.complete(run_id, 600)
		r = self.live_node().post('/sonador/storage/reconcile/%s/remove' % run_id, json={'SingleDatabase': True, 'MinimumAgeSeconds': 0})
		self.assertLess(r.status_code, 300, r.text[:300])
		wait_for(lambda: self.run_state(run_id).get('State') == 'removing' or None, 60, 0.2)
		node = self.run_owner(run_id)
		node.container.kill()
		node.container.start()
		node.wait_up()
		wait_for(lambda: self.run_state(run_id).get('State') == 'finished' or None, 600, 2)
		for k in keys[:20]:
			self.assertFalse(self.present(k))

	def test_two_removal_requests_at_the_same_instant_with_different_ages_record_one(self):
		self.orphans(5)
		run_id = self.start()
		self.complete(run_id)
		body = lambda age: {'SingleDatabase': True, 'MinimumAgeSeconds': age}
		calls = [Background(lambda n=n, a=a: n.post('/sonador/storage/reconcile/%s/remove' % run_id, json=body(a)))
			for n, a in zip(self.nodes[:2], (0, 60))]
		answers = sorted(c.join(60).status_code for c in calls)
		self.assertEqual(answers[0] < 300 and answers[1], 409, answers)
		wait_for(lambda: self.run_state(run_id).get('State') == 'finished' or None, 300, 2)

	def test_an_object_written_again_after_the_report_is_skipped(self):
		# A rewrite is told apart by its age: the orphans are older than the removal's minimum age, the
		# object written again after the report is younger
		keys = self.orphans(3)
		time.sleep(20)
		run_id = self.start()
		self.complete(run_id)
		self.d.storage.put(keys[0], b'written again')
		self.finish(run_id, age=10)
		self.assertTrue(self.present(keys[0]), 'an object written again after the report was removed')
		self.assertFalse(self.present(keys[1]))

	def test_a_removal_with_one_failed_key_finishes_with_the_failure_counted(self):
		keys = self.orphans(3)
		rules = self.d.restricted_store(self.nodes, deny_delete=keys[:1])
		run_id = self.start()
		self.complete(run_id)
		run = self.finish(run_id)
		failed = ((run.get('Removal') or {}).get('Outcomes') or {}).get('Failed', 0)
		self.assertGreaterEqual(failed, 1, run)
		self.assertTrue(self.present(keys[0]))
		self.assertFalse(self.present(keys[1]))
		rules()

	def test_a_list_read_to_its_end_is_unchanged_when_read_again(self):
		self.orphans(30)
		run_id = self.start()
		self.complete(run_id)

		def read(name):
			items, since = [], None
			while True:
				page = self.live_node().get('/sonador/storage/reconcile/%s?list=%s&limit=7%s' % (run_id, name, '&since=' + since if since else '')).json()
				batch = page.get('Items') or []
				items += batch
				if page.get('End'):
					return items
				if not batch:
					raise AssertionError('the %s list ended without End' % name)
				since = batch[-1]['Name']
		first = {name: read(name) for name in ('candidates', 'protected', 'foreign')}
		self.assertGreaterEqual(len(first['candidates']), 30, 'the orphans are not all candidates')
		time.sleep(5)
		self.assertEqual({name: read(name) for name in first}, first)
		self.finish(run_id)


class ScopeFaults(FaultBase):
	'''	What happens around a job's scope (section 5): core routes against an open job, uploads in flight
		at acceptance, attachments added after the record, bulk submissions at the admission limit,
		processes that do not refuse, and a core DELETE followed by a permanent storage failure.
	'''

	def setUp(self):
		super().setUp()
		self.proxy = self.d.needs_store_proxy()

	def test_core_routes_against_an_open_job_delete_nothing_outside_its_scope(self):
		control, study, other = self.upload(), self.upload(series=2, per_series=2), self.upload(series=1, per_series=2)
		job_id, owner, epoch, step = self.held_step(study, self.proxy)
		node = self.live_node()
		series = node.get('/studies/%s/series' % study.id).json()
		other_series = node.get('/studies/%s/series' % other.id).json()
		answers = {
			'merge': node.post('/studies/%s/merge' % study.id, json={'Resources': [other_series[0]['ID']], 'KeepSource': True}, timeout=120),
			'split': node.post('/studies/%s/split' % study.id, json={'Series': [series[-1]['ID']], 'KeepSource': True}, timeout=120),
			'modify': node.post('/studies/%s/modify' % study.id, json={'Replace': {'StudyDescription': 'ftests'}, 'KeepSource': True, 'Force': True}, timeout=120),
			'delete-instance': node.delete('/instances/' + next(i for i in study.instances if i not in step)),
		}
		self.proxy.set('pass')
		self.avoid.clear()
		# With the guard in place nothing new is stored under the scope (S-3): the job purges, with no
		# conflict, and what the routes created outside the scope stays
		self.assertEqual(self.wait_state(job_id, ('purged', 'conflict'), 240), 'purged',
			self.db.value("SELECT conflict FROM sonador_deletion_job WHERE id = :j", j=job_id))
		self.assertFalse(self.db.value("SELECT conflict FROM sonador_deletion_job WHERE id = :j", j=job_id))
		# A write the guard refuses ends, after the core's retries, as 503 "could not serialize"; any other
		# server error is a failure
		def refused(a):
			return a.status_code >= 400 and (a.status_code != 503 or 'serialize' in a.text) and a.status_code not in (500, 502, 504)
		self.assertTrue(refused(answers['merge']), 'the merge into the study under removal was not refused: %s %s' % (answers['merge'].status_code, answers['merge'].text[:200]))
		for route in ('split', 'modify'):
			r = answers[route]
			self.assertEqual(r.status_code, 200, '%s: %s' % (route, r.text[:200]))
			created = r.json().get('TargetStudy') or r.json().get('ID')
			self.assertTrue(created and created != study.id, '%s created nothing outside the scope: %s' % (route, r.text[:200]))
			self.assertEqual(self.live_node().get('/studies/' + created).status_code, 200, 'the study %s created outside the scope is gone' % route)
		self.assertEqual(answers['delete-instance'].status_code, 200)
		self.assertEqual(self.live_node().get('/studies/' + study.id).status_code, 404)
		self.assert_untouched(control)
		self.assert_untouched(other)

	def test_a_modification_in_flight_at_acceptance_is_refused_by_the_guard_and_the_job_purges(self):
		'''	A series modification (new series under the same study, sources removed) writes its first new
			object, which the proxy holds, so the modification is in flight when the deferred request is
			accepted. The job is kept open, its worker stopped at the recorded-step barrier, until the
			modification has ended: each index write it makes under the study meets an open job and is
			refused by the guard, the stated limit of a synchronous modification during a job. Then the
			job purges without a conflict, nothing new is left under the study, and a control is untouched.
		'''
		barrier = self.d.needs_barrier()
		control, study = self.upload(), self.upload(per_series=3)
		node = self.live_node()
		series = node.get('/studies/%s/series' % study.id).json()[0]['ID']
		since = time.time()
		self.proxy.set('hang %s&!%s' % (self.d.storage.write_token(), self.d.storage.provider_agent))
		modify = Background(lambda: node.post('/series/%s/modify' % series, json={'Replace': {'SeriesDescription': 'ftests in flight'},
			'KeepSource': False, 'Force': True}, timeout=300))
		write = self.d.storage.write_line()
		held = wait_for(lambda: [s for s in self.proxy.starts(since) if s[2].startswith(write) and s[1] in node.container.address()], 60, 0.2,
			'the modification did not write an object')
		barrier.arm()
		self.addCleanup(barrier.release)
		other = next((n for n in self.nodes if n is not node), node)
		job_id = self.defer(other, study.id)
		self.assertTrue(modify.alive(), 'the modification ended before the acceptance')
		ended = [e for e in self.proxy.abandoned(since) + self.proxy.released(since) if e[1] == held[0][1] and e[3] == held[0][2]]
		self.assertEqual(ended, [], 'the modification\'s write was not held through the acceptance')
		wait_for(barrier.reached, 60, 0.1, 'the job did not reach its first step')
		self.proxy.set('pass')
		r = modify.join(300)
		self.assertNotIn(self.state(job_id), ('purged', 'cancelled'), 'the job closed before the modification ended')
		self.assertGreaterEqual(r.status_code, 400, 'the modification stored under the study while the job was open: %s' % r.text[:200])
		barrier.release()
		self.assertEqual(self.wait_state(job_id, ('purged', 'conflict'), 240), 'purged')
		self.assertFalse(self.db.value("SELECT conflict FROM sonador_deletion_job WHERE id = :j", j=job_id))
		left = self.live_node().get('/studies/%s/instances' % study.id)
		self.assertEqual(left.status_code, 404, 'something stayed under the study: %s' % [
			(i['ID'], i['MainDicomTags'].get('SOPInstanceUID')) for i in (left.json() if left.ok else [])])
		self.assert_untouched(control)

	def test_an_upload_open_when_a_job_is_accepted_is_in_the_scope_if_it_commits(self):
		study = self.upload(per_series=2)
		node = self.live_node()
		extra = self.sibling(study.files[0])
		with self.db.holding('LOCK TABLE changes IN EXCLUSIVE MODE'):
			upload = Background(self.store, node, extra)
			wait_for(lambda: self.db.value("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND query ILIKE '%%changes%%'"), 30, 0.2,
				'the upload did not reach its last statement')
			request = Background(self.defer, node, study.id)
			time.sleep(2)
		stored = upload.join(120)
		job_id = request.join(120)
		self.assertEqual(stored.status_code, 200, stored.text[:300])
		new_id = stored.json()['ID']
		self.assertEqual(self.db.value("SELECT count(*) FROM sonador_deletion_object WHERE job_id = :j AND owner_publicid = :p", j=job_id, p=new_id) > 0, True,
			'the upload that committed before acceptance is not in the scope')
		self.wait_state(job_id, 'purged', 180)
		self.assertFalse(self.present(self.live_node(), new_id))

	def test_an_attachment_added_after_the_record_is_removed_or_reported(self):
		types = self.nodes[0].config().get('UserContentType') or {}
		if not types:
			raise NotDescribed('the instances declare no UserContentType for an added attachment')
		name = sorted(types)[0]
		study = self.upload(per_series=2)
		job_id, owner, epoch, step = self.held_step(study, self.proxy)
		node = self.live_node()
		target = next(i for i in study.instances if i not in step)
		r = requests.put(node.url + '/instances/%s/attachments/%s' % (target, name), data=b'ftests attachment', headers=self.d.headers(), timeout=60)
		key = self.db.value('''SELECT a.uuid FROM attachedfiles a JOIN resources r ON r.internalid = a.id WHERE r.publicid = :p AND a.filetype <> 1
			ORDER BY a.filetype DESC LIMIT 1''', p=target) if r.status_code < 300 else None
		self.proxy.set('pass')
		self.avoid.clear()
		self.wait_state(job_id, ('purged', 'conflict', 'failed-retryable', 'failed-permanent'), 240)
		if key:
			reported = self.db.value('SELECT count(*) FROM sonador_deletion_object WHERE job_id = :j AND attachment_uuid = :u', j=job_id, u=key)
			self.assertTrue(not self.object_present(key) or reported, 'an attachment added after the record was left unremoved and unreported')

	def test_bulk_submissions_together_at_the_limit_admit_no_more_than_it_and_a_repeat_returns_its_job(self):
		limit = self.nodes[0].config()['Sonador']['DeferredDelete'].get('MaxOpenJobs', 100)
		held = self.upload(per_series=2)
		job_id, owner, epoch, step = self.held_step(held, self.proxy)
		studies = [self.upload(per_series=1) for _ in range(limit + 3)]
		node = self.live_node()
		calls = [Background(node.post, '/tools/bulk-delete', json={'Resources': [s.id], 'Asynchronous': True}) for s in studies]
		answers = [c.join(120) for c in calls]
		open_jobs = self.db.value("SELECT count(*) FROM sonador_deletion_job WHERE state NOT IN ('purged', 'cancelled', 'superseded')")
		self.assertLessEqual(open_jobs, limit, 'more jobs open than the admission limit')
		refused = [s for s, a in zip(studies, answers) if a.status_code == 503]
		self.assertTrue(refused, [a.status_code for a in answers])
		for s in refused:
			self.assertEqual(node.get('/studies/' + s.id).status_code, 200, 'a refused submission removed its study')
		# A repeated request while the limit is reached returns the open job
		r = node.delete('/studies/' + held.id, headers={'Prefer': 'respond-async'})
		self.assertIn(r.status_code, (200, 202), r.text[:300])
		self.assertEqual(r.json().get('ID'), job_id)
		self.proxy.set('pass')
		self.avoid.clear()
		self.wait_state(job_id, 'purged', 240)

	def test_bulk_submissions_with_a_cancelled_and_a_superseded_job_close_with_their_outcome(self):
		held = self.upload(per_series=2)
		job_id, owner, epoch, step = self.held_step(held, self.proxy)
		a, b = self.upload(per_series=1), self.upload(series=2, per_series=1)
		node = self.live_node()
		b_series = node.get('/studies/%s/series' % b.id).json()[0]['ID']
		first = node.post('/tools/bulk-delete', json={'Resources': [a.id, b_series], 'Asynchronous': True})
		self.assertEqual(first.status_code, 202, first.text[:300])
		submission = first.json()
		jobs = {j['ID']: j for j in node.get(submission['Path']).json()['Jobs']}
		a_job = self.db.value("SELECT id FROM sonador_deletion_job WHERE resource = :r AND state = 'accepted'", r=a.id)
		self.assertEqual(node.post('/sonador/deletions/%s/cancel' % a_job, json={}).status_code, 200)
		parent = node.delete('/studies/' + b.id, headers={'Prefer': 'respond-async'})
		self.assertEqual(parent.status_code, 202, parent.text[:300])
		self.proxy.set('pass')
		self.avoid.clear()
		closed = wait_for(lambda: (lambda s: s if s['State'] == 'closed' else None)(node.get(submission['Path']).json()), 300, 2,
			'the submission did not close')
		states = {j['State'] for j in closed['Jobs']}
		self.assertIn('cancelled', states, closed)
		self.assertIn('superseded', states, closed)
		self.assertTrue(closed.get('Outcome'), closed)

	def test_an_instance_of_an_earlier_version_is_refused_by_the_database_guard(self):
		'''	An instance with no refusal at all (an earlier version, absent from the worker registry) accepts
			a REST upload for a resource with an open job: the database guard refuses it
		'''
		legacy = [i for i in self.d.instances if 'legacy' in i.parts]
		if not legacy:
			raise NotDescribed('no instance of an earlier version (parts: legacy) is described')
		study = self.upload(per_series=3)
		job_id, owner, epoch, step = self.held_step(study, self.proxy)
		extra = self.sibling(study.files[0])
		r = self.store(legacy[0], extra)
		self.assertGreaterEqual(r.status_code, 400, '%s accepted an upload under an open job' % legacy[0].name)
		self.assertFalse(self.stored_sop(extra), 'the refused upload left an instance in the index')
		self.proxy.set('pass')
		self.avoid.clear()
		self.wait_state(job_id, 'purged', 240)

	def test_a_process_with_a_stale_excluded_set_passes_a_c_store_to_the_guard_which_refuses_it(self):
		'''	A process paused before the acceptance still holds the excluded set it loaded before it. While
			its reload is kept waiting (the job table locked), a C-STORE through it passes its filter, which
			reads only that set, and is seen waiting in the guard's lookup in the database; once the lock
			is released the guard refuses it. A process whose set is current refuses the same C-STORE in its
			filter at once (0xA700), the control.
		'''
		if len(self.nodes) < 2:
			raise NotDescribed('two instances needed')
		stale = self.nodes[-1]
		if not stale.spec.get('dicom'):
			raise NotDescribed('%s has no DICOM listener in the deployment description' % stale.name)
		study = self.upload(per_series=3, node=self.nodes[0])
		stale.container.pause()
		self.addCleanup(lambda: stale.container.state() == 'paused' and stale.container.unpause())
		self.avoid.add(stale.name)
		job_id, owner, epoch, step = self.held_step(study, self.proxy)
		self.avoid.discard(stale.name)
		fresh = next((n for n in self.nodes if n is not owner and n is not stale and n.spec.get('dicom')), None)
		address = set(stale.container.address())

		data = self.sibling(study.files[0])
		with self.db.holding('LOCK TABLE sonador_deletion_job IN ACCESS EXCLUSIVE MODE'):
			stale.container.unpause()
			call = Background(stale.c_store, data)
			waiting = wait_for(lambda: [r for r in self.db.rows('''SELECT host(client_addr), query FROM pg_stat_activity
				WHERE wait_event_type = 'Lock' AND datname = current_database() AND query NOT ILIKE '%%sonador_deletion_job%%' ''')
				if r[0] in address], 60, 0.2, 'the C-STORE through the stale process did not reach the guard')
		status = call.join(300)
		self.assertTrue(waiting, 'no statement of the stale process waited in the guard')
		self.assertNotEqual(status, 0x0000, 'the guard did not refuse the C-STORE')
		self.assertFalse(self.stored_sop(data), 'the refused C-STORE left an instance in the index')
		self.assertIn('sonador-deletion-guard', stale.container.logs('10m'), 'the refusal was not the guard\'s')

		if fresh is None:
			raise NotDescribed('no third instance with a DICOM listener for the control')
		self.assertEqual(fresh.c_store(self.sibling(study.files[0])), 0xA700, 'a process with a current set did not refuse the C-STORE')
		self.proxy.set('pass')
		self.avoid.clear()
		self.wait_state(job_id, 'purged', 240)

	def stored_sop(self, data):
		import io, pydicom
		uid = pydicom.dcmread(io.BytesIO(data)).SOPInstanceUID
		r = self.live_node().post('/tools/lookup', data=uid)
		r.raise_for_status()
		return any(m.get('Type') == 'Instance' for m in r.json())


class StepFaults(FaultBase):
	'''	Deletion jobs without queued object removal, with the store answering normally, slowly and not
		at all (section 5): the time of a step, the response of the Python views, the connections in use
		and the waits in the database are reported. Also: an object Orthanc fails to remove, a job that
		fails for good while removing, and a versioned store.
	'''

	def setUp(self):
		super().setUp()
		self.proxy = self.d.needs_store_proxy()

	def observe(self, job_id, seconds, until=None):
		'''	Samples, each timestamped (`t`), until the job ends, `seconds` pass, or `until()` is true
		'''
		samples = []
		end = time.monotonic() + seconds
		while time.monotonic() < end and self.state(job_id) not in ('purged', 'failed-retryable', 'failed-permanent'):
			if until is not None and until():
				break
			started, at = time.monotonic(), time.time()
			ok = self.live_node().get('/sonador/deletions?limit=1', timeout=30).status_code == 200
			samples.append({'t': round(at, 3), 'view_seconds': round(time.monotonic() - started, 3), 'view_ok': ok,
				'connections': self.db.value('SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()'),
				'waiting': self.db.value("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'")})
			time.sleep(1)
		return samples

	def steps(self, job_id):
		return self.db.rows('''SELECT step, count(*), min(index_removed_at), max(index_removed_at) FROM sonador_deletion_object
			WHERE job_id = :j AND owner_level = 3 AND attachment_type = 1 AND step IS NOT NULL GROUP BY step ORDER BY step''', j=job_id)

	def step_seconds(self, job_id):
		'''	For each step: (step, instances, seconds from its preparation to its index removal). The step
			number is the preparation time in milliseconds; the removal time is the database's.
		'''
		return [(step, n, round(last.timestamp() - step / 1000.0, 3)) for step, n, first, last in self.steps(job_id) if last is not None]

	def report(self, name, **values):
		from tests.deferred_load import write_report
		write_report(name, values)

	def test_steps_with_the_store_answering_normally_slowly_and_not_at_all(self):
		'''	The time each step takes, from its preparation to its index removal, with the store answering
			normally, slowly (1 s before each request), and not at all for a while (Orthanc's removals held
			for 8 s, then released). Each is reported on its own, with the view latency, connections and
			lock waits sampled meanwhile.
		'''
		hold = 8.0
		measured = {}
		for label in ('normal', 'slow', 'not answering'):
			with self.subTest(label):
				study = self.upload(per_series=8)
				if label == 'slow':
					self.proxy.set('slow 1')
				during = []
				if label == 'not answering':
					since = time.time()
					self.proxy.set(self.hang_deletes(study.instances))
				job_id = self.defer(self.live_node(), study.id)
				if label == 'not answering':
					# The hold is verified first: a native removal of the step seen held at the proxy.
					# The samples are then taken while it is held, and only those count as "meanwhile"
					keys = set(self.keys(study.instances))
					held = wait_for(lambda: [s for s in self.proxy.starts(since) if s[2].startswith('DELETE ') and any(k in s[2] for k in keys)],
						60, 0.1, 'no native removal entered the hold')
					held_at = held[0][0]
					during = self.observe(job_id, 240, until=lambda: time.time() - held_at >= hold)
					released = time.time()
					self.proxy.set('pass')
					self.assertGreaterEqual(len(during), 3, 'too few samples while the removal was held')
					self.assertTrue(all(held_at <= x['t'] < released for x in during))
					self.assertTrue(all(x['view_ok'] for x in during), 'a Python view failed while the removal was held')
				samples = during + self.observe(job_id, 240)
				self.proxy.set('pass')
				self.wait_state(job_id, ('purged', 'failed-retryable'), 240)
				steps = self.step_seconds(job_id)
				self.assertTrue(steps, 'no step was recorded')
				self.assertEqual(steps[0][1], 1, 'the first step of a job is one instance')
				measured[label] = steps
				self.report('step-timing-' + label, steps=steps, samples=samples, during_hold=len(during))
		if len(measured) == 3:
			self.assertGreater(max(s for _, _, s in measured['slow']), max(s for _, _, s in measured['normal']),
				'the slow store did not lengthen a step')
			self.assertGreaterEqual(measured['not answering'][0][2], hold - 0.5, 'the held step took less than the hold')

	def test_repeated_overruns_at_one_instance_stop_the_job_with_the_reason(self):
		budget = self.nodes[0].config()['Sonador']['DeferredDelete'].get('StepBudgetMs', 2000) / 1000.0
		study = self.upload(per_series=5)
		self.proxy.set('slow %s' % (budget + 1))
		job_id = self.defer(self.live_node(), study.id)
		samples = self.observe(job_id, 300)
		self.proxy.set('pass')
		self.assertEqual(self.state(job_id), 'failed-retryable')
		self.assertEqual(self.db.value('SELECT reason FROM sonador_deletion_job WHERE id = :j', j=job_id), 'storage-slow')
		self.assertTrue(all(n == 1 for _, n, _, _ in self.steps(job_id)), 'a step larger than one instance after overruns')
		self.report('step-overruns', steps=self.step_seconds(job_id), samples=samples)
		self.assertEqual(self.live_node().post('/sonador/deletions/%s/retry' % job_id, json={}).status_code, 200)
		self.wait_state(job_id, 'purged', 240)

	def test_an_object_orthanc_fails_to_remove_is_removed_through_the_provider(self):
		'''	The store refuses the storage plugin's removals (403, a definite failure: a reset connection is
			retried for minutes by some native clients), and the provider removes the objects
		'''
		study = self.upload(per_series=2)
		keys = self.keys(study.instances)
		since = time.time()
		self.proxy.set('deny 403 ' + ' '.join(self.d.storage.hold_native_deletes(keys)))
		job_id = self.defer(self.live_node(), study.id)
		wait_for(lambda: self.db.value("SELECT count(*) FROM sonador_deletion_object WHERE job_id = :j AND index_state IN ('index-removed', 'absent')", j=job_id) == len(keys),
			120, 1, 'the refused native removals did not leave the index removed')
		self.proxy.set('pass')
		denied = self.proxy.denied(since)
		self.assertTrue(denied, 'no native removal reached the store to be refused')
		self.assertFalse([d for d in denied if self.d.storage.provider_agent in d[4]], 'a provider removal was refused')
		self.wait_state(job_id, 'purged', 240)
		for k in keys:
			self.assertFalse(self.object_present(k), 'an object Orthanc failed to remove is still in the store')

	def test_a_store_that_keeps_removed_objects_reaches_purged_and_reports_its_retention(self):
		'''	A store that keeps what is removed: a versioned S3 bucket or GCS bucket, or Azure soft delete. The
			instances report the retention, a job reaches purged, and a reconciliation run reports the
			retention of the store it ran on and removes eligible orphans: each live object is gone, and
			the store keeps a copy of it with its data (a delete marker is not a copy). The index's objects are copied into that store first, so that
			the self-check finds them: the case is about retention, not about a store that lacks the archive.
		'''
		store = self.d.storage
		bucket = store.bucket + '-retained'
		store.create(bucket)
		kind = store.enable_retention(bucket)
		names = [store.name(u, t) for u, t in self.db.rows('SELECT uuid, filetype FROM attachedfiles')]
		store.copy(names, bucket)
		for n in self.nodes:
			n.reconfigure(store.point_at(bucket))
		status = wait_for(lambda: (lambda s: s if s.get('Active') else None)(self.live_node().get('/sonador/storage').json()), 120, 2)
		self.assertEqual((status.get('Retention') or {}).get('Kind'), kind, status.get('Retention'))
		study = self.upload(per_series=2)
		# Its objects are in the retained store: if the case stops early, the study goes before the
		# instances return to the deployment's store
		self.addCleanup(self.remove_left_study, study.id)
		job_id = self.defer(self.live_node(), study.id)
		self.wait_state(job_id, 'purged', 240)
		self.assertEqual((self.job(job_id).get('Storage') or {}).get('Retention', {}).get('Kind'), kind)

		# Reconciliation on the retained store: an eligible orphan is removed, its live object is gone,
		# and the copy the store keeps is still there, which is retention and not a failed removal
		age = self.nodes[0].config()['Sonador'].get('Storage', {}).get('ReconcileMinimumAgeSeconds', 3600)
		if age > 120:
			raise NotDescribed('ReconcileMinimumAgeSeconds is %s: the removal needs 120 s or less' % age)
		orphans = {store.name(str(uuid.uuid4())): ('ftests orphan %s' % uuid.uuid4()).encode() for _ in range(3)}
		for name, data in orphans.items():
			store.put(name, data, bucket=bucket)
		time.sleep(age + 2)
		r = self.live_node().post('/sonador/storage/reconcile', json={})
		self.assertIn(r.status_code, (200, 201, 202), r.text[:300])
		run_id = r.json()['ID']
		run = wait_for(lambda: (lambda j: j if j.get('State') == 'complete' else None)(
			self.live_node().get('/sonador/storage/reconcile/' + run_id).json()), 300, 2)
		self.assertEqual((run.get('Storage') or {}).get('Retention', {}).get('Kind'), kind, run.get('Storage'))
		r = self.live_node().post('/sonador/storage/reconcile/%s/remove' % run_id, json={'SingleDatabase': True, 'MinimumAgeSeconds': age})
		self.assertLess(r.status_code, 300, r.text[:300])
		run = wait_for(lambda: (lambda j: j if j.get('State') == 'finished' else None)(
			self.live_node().get('/sonador/storage/reconcile/' + run_id).json()), 300, 2)
		self.assertIsNone(run.get('Error'), run)
		self.assertEqual(run['Removal']['Outcomes'].get('Failed'), 0, run)
		candidates = {i['Name']: i for i in self.read_list(run_id, 'candidates')}
		for name in orphans:
			self.assertIn(name, candidates, 'an eligible orphan is not a candidate')
			self.assertEqual(candidates[name].get('Outcome'), 'removed', candidates[name])
			self.assertFalse(store.present(name, bucket), 'a removed orphan is still live in the retained store')
			self.assertGreaterEqual(store.retained_copies(name, bucket, content=orphans[name]), 1,
				'the store did not keep a copy of %s with its data' % name)

	def read_list(self, run_id, name):
		items, since = [], None
		while True:
			page = self.live_node().get('/sonador/storage/reconcile/%s?list=%s&limit=1000%s' % (run_id, name, '&since=' + since if since else '')).json()
			batch = page.get('Items') or []
			items += batch
			if page.get('End'):
				return items
			if not batch:
				raise AssertionError('the %s list of run %s ended without End' % (name, run_id))
			since = batch[-1]['Name']


class StorageFailureFaults(FaultBase):
	'''	Objects the store refuses to remove (section 5): a job that fails for good while removing and is
		retried, and a core DELETE of a recorded instance followed by a permanent storage failure.
		Needs `store.admin` and `StorageMaxAttempts` low (2) on the instances.
	'''

	def setUp(self):
		super().setUp()
		self.proxy = self.d.needs_store_proxy()

	def test_a_job_that_fails_for_good_while_removing_finishes_its_index_work_after_a_retry(self):
		study = self.upload(per_series=10)
		denied = self.keys(study.instances[:1])
		rules = self.d.restricted_store(self.nodes, deny_delete=denied)
		self.proxy.set('slow 0.5')
		job_id = self.defer(self.live_node(), study.id)
		self.wait_state(job_id, 'failed-permanent', 600)
		self.assertEqual(self.db.value('SELECT reason FROM sonador_deletion_job WHERE id = :j', j=job_id), 'storage-removal')
		failed_from = self.db.value('SELECT failed_from FROM sonador_deletion_job WHERE id = :j', j=job_id)
		self.assertTrue(self.object_present(denied[0]), 'the object that could not be removed is reported removed')
		self.proxy.set('pass')
		rules()
		self.assertEqual(self.live_node().post('/sonador/deletions/%s/retry' % job_id, json={}).status_code, 200)
		self.wait_state(job_id, 'purged', 300)
		self.assertEqual(self.db.value("SELECT count(*) FROM sonador_deletion_object WHERE job_id = :j AND owner_level = 3 AND attachment_type = 1 AND index_state NOT IN ('index-removed', 'absent')", j=job_id), 0,
			'the job reached purged before its index work was finished (it failed from %s)' % failed_from)
		self.assertFalse(self.object_present(denied[0]))

	def test_a_core_delete_before_the_step_and_a_permanent_storage_failure_hold_the_job(self):
		study = self.upload(per_series=4)
		job_id, owner, epoch, step = self.held_step(study, self.proxy)
		target = next(i for i in study.instances if i not in step)
		denied = self.keys([target])
		rules = self.d.restricted_store([n for n in self.nodes if n is not owner], deny_delete=denied)
		node = self.live_node()
		r = node.delete('/instances/' + target)
		self.proxy.set('pass')
		self.avoid.clear()
		state = self.wait_state(job_id, ('failed-permanent', 'purged'), 600)
		self.assertEqual(state, 'failed-permanent', 'a job whose object could not be removed reached purged')
		self.assertTrue(self.object_present(denied[0]))
		rules()
		self.live_node().post('/sonador/deletions/%s/retry' % job_id, json={})
		self.wait_state(job_id, 'purged', 300)
		self.assertFalse(self.object_present(denied[0]))
		self.assertLess(r.status_code, 500)


class SenderFaults(FaultBase):
	'''	What a sender is told while a resource is being removed (decision OD-24), and uploads for other
		patients while a job is accepted (section 5)
	'''

	def setUp(self):
		super().setUp()
		self.proxy = self.d.needs_store_proxy()

	def test_senders_are_refused_and_no_sender_is_told_an_unstored_instance_was_stored(self):
		study = self.upload(per_series=3)
		job_id, owner, epoch, step = self.held_step(study, self.proxy)
		node = self.live_node()
		data = self.sibling(study.files[0])
		started = time.monotonic()
		rest = self.store(node, data)
		rest_seconds = time.monotonic() - started
		self.assertGreaterEqual(rest.status_code, 400, 'REST upload accepted under an open job')
		import io
		import pydicom
		from tests.tests_deferred_deletion import stow_refused
		sop = pydicom.dcmread(io.BytesIO(data)).SOPInstanceUID
		boundary = 'ftests-' + uuid.uuid4().hex
		body = b'--' + boundary.encode() + b'\r\nContent-Type: application/dicom\r\n\r\n' + data + b'\r\n--' + boundary.encode() + b'--\r\n'
		started = time.monotonic()
		stow = requests.post(node.url + '/dicom-web/studies', data=body, timeout=120, headers=dict(self.d.headers(),
			**{'Content-Type': 'multipart/related; type="application/dicom"; boundary=%s' % boundary, 'Accept': 'application/dicom+json'}))
		stow_seconds = time.monotonic() - started
		self.assertTrue(stow_refused(stow.status_code, stow.text, sop))
		self.assertFalse(self.db.value('SELECT count(*) FROM resources r JOIN maindicomtags m ON m.id = r.internalid WHERE m.value = :s', s=sop),
			'an instance a sender was refused for is stored')
		from tests.deferred_load import write_report
		write_report('sender-refusal-cost', {'rest_seconds': round(rest_seconds, 3), 'rest_status': rest.status_code,
			'stow_seconds': round(stow_seconds, 3), 'stow_status': stow.status_code})
		self.proxy.set('pass')
		self.avoid.clear()
		self.wait_state(job_id, 'purged', 240)

	def test_uploads_for_other_patients_do_not_wait_while_a_job_is_accepted(self):
		study = self.upload(series=4, per_series=50)
		node = self.live_node()
		others = [synthetic_study('FTO-' + uuid.uuid4().hex[:8], per_series=1)[0] for _ in range(12)]
		times = []

		def upload_all():
			for data in others:
				t = time.monotonic()
				self.assertEqual(self.store(node, data).status_code, 200)
				times.append(time.monotonic() - t)
		uploads = Background(upload_all)
		started = time.monotonic()
		job_id = self.defer(node, study.id)
		acceptance = time.monotonic() - started
		uploads.join(300)
		from tests.deferred_load import write_report, percentile
		write_report('uploads-during-acceptance', {'acceptance_seconds': round(acceptance, 3), 'upload_seconds': [round(t, 3) for t in times],
			'upload_p95_seconds': percentile(times, 0.95)})
		self.assertLess(max(times), max(acceptance, 1.0) + 1.0, 'an upload for another patient waited for the acceptance')
		self.wait_state(job_id, 'purged', 600)


HOLD_KEY_FIELD = 'DeferredDelete.TakeoverHoldReleaseSeconds'
REFUSED_ROLES = ('staff-without-permission',)
VIEW_ONLY_ROLE = 'view-only'


class AdminPage(object):
	'''	The server configuration page of the Sonador admin site (oak-tree/medical-imaging/sonador#86),
		as a browser uses it: a login with its CSRF token, then the page's settings form

		@input page_url: the configuration page of the imaging server under test
	'''
	def __init__(self, page_url):
		from urllib.parse import urljoin
		self.page_url = page_url
		self.login_url = urljoin(page_url, '/admin/login/')
		self.index_url = urljoin(page_url, '/admin/')

	def login(self, username, password):
		'''	@returns a signed-in session. A login that does not end signed in fails here: an anonymous
			session is redirected from the admin index, a signed-in one is answered
		'''
		session = requests.Session()
		page = session.get(self.login_url, timeout=30, allow_redirects=False)
		token = session.cookies.get('csrftoken')
		if page.status_code != 200 or not token:
			raise AssertionError('the login page answered %s without a CSRF token' % page.status_code)
		session.post(self.login_url, data={'username': username, 'password': password, 'csrfmiddlewaretoken': token,
			'next': self.index_url}, headers={'Referer': self.login_url}, timeout=30)
		index = session.get(self.index_url, timeout=30, allow_redirects=False)
		if index.status_code != 200:
			raise AssertionError('%s is not signed in after the login: the admin index answered %s' % (username, index.status_code))
		return session

	def get(self, session, url=None):
		return session.get(url or self.page_url, timeout=30, allow_redirects=False)

	def change_request(self, session):
		'''	A valid request that changes the hold release time, read from the form the page gives a user
			who may change it: every field of the form, with the value changed
		'''
		import re, html
		r = self.get(session)
		if r.status_code != 200 or 'settings-TOTAL_FORMS' not in r.text:
			raise AssertionError('the configuration form was not served to the authorized user (%s)' % r.status_code)
		fields = {}
		for tag in re.findall(r'<input\b[^>]*>', r.text):
			name = re.search(r'name="([^"]+)"', tag)
			if name:
				value = re.search(r'value="([^"]*)"', tag)
				fields[html.unescape(name.group(1))] = html.unescape(value.group(1)) if value else ''
		key_field = next((n for n, v in fields.items() if n.endswith('-Key') and v == HOLD_KEY_FIELD), None)
		if key_field is None:
			raise AssertionError('the form has no field for %s' % HOLD_KEY_FIELD)
		value_field = key_field[:-len('Key')] + 'Value'
		current = fields.get(value_field) or ''
		fields[value_field] = str(int(current) + 600 if current.isdigit() else 7200)
		fields.pop('csrfmiddlewaretoken', None)
		return fields

	def post(self, session, fields):
		data = dict(fields, csrfmiddlewaretoken=session.cookies.get('csrftoken'))
		return session.post(self.page_url, data=data, headers={'Referer': self.page_url}, timeout=30, allow_redirects=False)


def admin_page_users(text):
	'''	The users of the case, checked: one authorized user (staff, with the Django permission to change
		imaging servers) as the control, at least one staff user with neither the view nor the change
		permission, and optionally view-only users (staff with the view permission and not the change one)
	'''
	users = json.loads(text or '[]')
	roles = [u.get('role') for u in users]
	if roles.count('authorized') != 1:
		raise AssertionError('exactly one user with the role "authorized" is needed, as the control')
	for role in REFUSED_ROLES:
		if role not in roles:
			raise AssertionError('no user with the role "%s"' % role)
	return users


class AdminPageFaults(unittest.TestCase):
	'''	The server configuration page of the Sonador admin site (section 5). The page is the one way to
		change an imaging server's configuration without being a superuser attached to it: a staff user
		with the Django permission to change imaging servers may use it. A staff user without that
		permission is refused, and no request reaches the imaging server. Changes through the API keep
		their own rule (a superuser attached to the server), checked by
		`DeferredDeletionFunctionTests.test_the_administrative_routes_refuse_other_users`. Needs:

		*	`SONADOR_FTESTS_ADMIN_PAGE_URL`: the page of the imaging server under test;
		*	`SONADOR_FTESTS_ADMIN_PAGE_USERS`: JSON, [{"label", "username", "password", "role"}] with one
			`authorized` user (staff, with the permission to change imaging servers),
			`staff-without-permission` users (staff, signed in to the admin site, with neither the view nor
			the change permission on imaging servers), and optionally `view-only` users (staff with the view
			permission and not the change one: they read the page, and their change is refused);
		*	`SONADOR_FTESTS_ADMIN_PAGE_ORTHANC_LOG`: the request log of a `faultproxy.py` on the path from the
			web application to the imaging server, so that the requests that reach it are seen.
	'''

	def test_users_who_may_not_configure_the_server_are_refused_without_a_request_to_it(self):
		import os
		from tests.deferred_harness import parse_starts
		url, users, log = (os.environ.get('SONADOR_FTESTS_ADMIN_PAGE_%s' % k) for k in ('URL', 'USERS', 'ORTHANC_LOG'))
		if not url or not users:
			raise NotDescribed('SONADOR_FTESTS_ADMIN_PAGE_URL and SONADOR_FTESTS_ADMIN_PAGE_USERS are not set')
		if not log:
			raise NotDescribed('SONADOR_FTESTS_ADMIN_PAGE_ORTHANC_LOG is not set: the requests to the imaging server cannot be seen')
		users = admin_page_users(users)
		page = AdminPage(url)
		to_server = lambda since: [s for s in parse_starts(log, since) if '/sonador/configuration' in s[2]]

		# The control: the authorized user is served the form, and its read is seen at the boundary
		authorized = next(u for u in users if u['role'] == 'authorized')
		session = page.login(authorized['username'], authorized['password'])
		mark = time.time()
		change = page.change_request(session)
		self.assertTrue(to_server(mark), 'the read of the authorized user was not seen in the request log: the log is not on the path')

		d = Deployment.load()
		before = d.instances[0].get('/sonador/configuration').json()
		for user in (u for u in users if u['role'] in REFUSED_ROLES):
			with self.subTest(user['label']):
				session = page.login(user['username'], user['password'])
				mark = time.time()
				self.assertEqual(page.get(session).status_code, 403, 'the page was not refused to %s' % user['label'])
				self.assertEqual(page.post(session, change).status_code, 403, 'the change was not refused to %s' % user['label'])
				time.sleep(1)
				self.assertEqual(to_server(mark), [], 'a request reached the imaging server for %s' % user['label'])
		for user in (u for u in users if u['role'] == VIEW_ONLY_ROLE):
			with self.subTest(user['label']):
				session = page.login(user['username'], user['password'])
				mark = time.time()
				self.assertEqual(page.get(session).status_code, 200, 'the page was not served to the view-only %s' % user['label'])
				reads = to_server(mark)
				self.assertTrue(reads, 'the read of %s was not seen at the imaging server' % user['label'])
				written = time.time()
				self.assertEqual(page.post(session, change).status_code, 403, 'the change was not refused to the view-only %s' % user['label'])
				time.sleep(1)
				writes = [r for r in to_server(written) if not r[2].startswith('GET ')]
				self.assertEqual(writes, [], 'a write reached the imaging server for the view-only %s' % user['label'])
		self.assertEqual(d.instances[0].get('/sonador/configuration').json(), before)


def _acl(principal):
	return lambda uid: {'uid': str(uuid.uuid4()), principal: 1, 'view': True}


def _private(uid):
	return {'orthanc': '{}', 'stable': True}


def _datetime(uid):
	return {'date_tag': '00080020', 'time_tag': '00080030'}


def _comment(uid):
	return {'uid': str(uuid.uuid4()), 'text': 'ftests'}


def _workitem(uid):
	return {'uid': str(uuid.uuid4()), 'group': 1, 'user': 1, 'state': 'pending'}


# (table, column keyed to the resource, other values) for each level: the related rows the removal of a
# resource takes with it (orthanc-sonador `related_tables`)
RELATED_FIXTURES = {
	'patient': (('sonador_cache_patient_private', 'uid', _private), ('sonador_cache_patient_datetime', 'uid', _datetime),
		('sonador_auth_group_patient', 'resource', _acl('group')), ('sonador_auth_user_patient', 'resource', _acl('user'))),
	'study': (('sonador_cache_study_private', 'uid', _private), ('sonador_cache_study_datetime', 'uid', _datetime),
		('sonador_study_comment', 'study_id', _comment), ('sonador_auth_group_study', 'resource', _acl('group')),
		('sonador_auth_user_study', 'resource', _acl('user')), ('sonador_worklist_reviewer_study_workitem', 'resource', _workitem)),
	'series': (('sonador_cache_series_private', 'uid', _private), ('sonador_cache_series_datetime', 'uid', _datetime),
		('sonador_series_comment', 'series_id', _comment), ('sonador_auth_group_series', 'resource', _acl('group')),
		('sonador_auth_user_series', 'resource', _acl('user'))),
	'instance': (('sonador_cache_instance_private', 'uid', _private), ('sonador_cache_instance_datetime', 'uid', _datetime)),
}
REQUIRED_RELATED_TABLES = {t for rows in RELATED_FIXTURES.values() for t, _, _ in rows}


class CleanupChecks(FaultBase):
	'''	Section 3: the cache cleanup after a removal issues a number of statements proportional to the
		number of instances, and the ACL rows, comments and worklist items of what was removed go with
		it. The statements are counted from the database's statement log, switched on for the case
		(needs `database.container` and a superuser connection).
	'''
	INSTANCES = 1

	def resources(self, study_id):
		'''	[(level, public id)] of the study, its patient, its series and its instances
		'''
		node = self.live_node()
		study = node.get('/studies/' + study_id).json()
		return [('patient', study['ParentPatient']), ('study', study_id)] + \
			[('series', s['ID']) for s in node.get('/studies/%s/series' % study_id).json()] + \
			[('instance', i['ID']) for i in node.get('/studies/%s/instances' % study_id).json()]

	def related_rows(self, study_id):
		'''	Writes a row of every related kind the removal has to take with it, at each level it exists
			for: private and date/time tags, comments, user and group ACL policies, and reviewer worklist
			items. Each row is confirmed present before the removal.

			@returns [(table, column, value)] of the rows written
		'''
		written = []
		with self.db.engine.begin() as conn:
			for level, uid in self.resources(study_id):
				for table, column, values in RELATED_FIXTURES.get(level, ()):
					row = dict(values(uid), **{column: uid})
					cols = ', '.join('"%s"' % c for c in row)
					conn.execute(text('INSERT INTO %s (%s) VALUES (%s) ON CONFLICT DO NOTHING' % (table, cols, ', '.join(':%s' % c for c in row))), row)
					written.append((table, column, uid))
		for table, column, uid in written:
			self.assertGreater(self.db.value('SELECT count(*) FROM %s WHERE "%s" = :u' % (table, column), u=uid), 0,
				'the fixture row of %s for %s was not written' % (table, uid))
		return written

	def statements(self, since_marker, until_marker):
		'''	The cache statements the database logged between two markers. Both markers have to be in the
			log, in order: a log that misses either is not a measurement
		'''
		log = self.db.container.logs('30m')
		first, last = log.find(since_marker), log.find(until_marker)
		self.assertGreaterEqual(first, 0, 'the statement log does not contain the start marker')
		self.assertGreater(last, first, 'the statement log does not contain the end marker after the start')
		part = log[first:last]
		return len([l for l in part.splitlines() if 'statement:' in l and 'sonador_cache' in l.lower()])

	def test_cleanup_statements_are_proportional_and_related_rows_go(self):
		if self.db.container is None:
			raise NotDescribed('the database has no container in the deployment description')
		self.db.autocommit("ALTER SYSTEM SET log_statement = 'all'", 'SELECT pg_reload_conf()')
		self.addCleanup(lambda: self.db.autocommit('ALTER SYSTEM RESET log_statement', 'SELECT pg_reload_conf()'))
		counts = {}
		# A study that is not removed keeps its rows
		control = self.upload(per_series=2)
		kept = self.related_rows(control.id)
		self.addCleanup(lambda: self.live_node().delete('/studies/' + control.id))
		for size in (4, 8):
			study = self.upload(per_series=size)
			written = self.related_rows(study.id)
			self.assertEqual({t for t, _, _ in written}, REQUIRED_RELATED_TABLES, 'a related table was not filled')
			start, end = 'ftests-mark-%s' % uuid.uuid4().hex, 'ftests-mark-%s' % uuid.uuid4().hex
			self.db.rows("SELECT '%s'" % start)
			job_id = self.defer(self.live_node(), study.id)
			self.wait_state(job_id, 'purged', 240)
			time.sleep(2)
			self.db.rows("SELECT '%s'" % end)
			counts[size] = self.statements(start, end)
			for table, key, uid in written:
				self.assertEqual(self.db.value('SELECT count(*) FROM %s WHERE "%s" = :u' % (table, key), u=uid), 0, '%s keeps a row of %s' % (table, uid))
			for table, key, uid in kept:
				self.assertGreater(self.db.value('SELECT count(*) FROM %s WHERE "%s" = :u' % (table, key), u=uid), 0,
					'%s lost the row of %s, which was not removed' % (table, uid))
		self.assertGreater(counts[4], 0, counts)
		self.assertLessEqual(counts[8], counts[4] * 2 + 10, 'the cleanup statements grow faster than the instances: %r' % counts)
		from tests.deferred_load import write_report
		write_report('cleanup-statements', {'statements_by_instances': counts})
