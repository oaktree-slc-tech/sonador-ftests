'''	Queued object removal (orthanc-s3): the functional cases that need deployment control and the fault
	cases (oak-tree/medical-imaging/sonador-ftests#5, sections 3 and 5).

	The deployment is described by `SONADOR_FTESTS_DEPLOYMENT` (see `deferred_harness`); its instances
	list `queued-removal` in `parts`, and the store has a fault proxy. The cases change the deployment
	and restore it: run them only against a disposable one. Cases that change the store's access rules
	need `store.admin`: `{"container": "<MinIO container>", "alias": "<mc alias>", "user": "...",
	"secret": "..."}`, a MinIO user the instances are switched to for the case.

	Settings the cases assume: `deferred_delete_throttle_ms` 1000 (paced), `deferred_delete_max_attempts`
	3, `deferred_delete_request_timeout` 5, `deferred_delete_pacing_recovery` 20.
'''
import contextlib, json, subprocess, threading, time, uuid, unittest

import requests

from tests.deferred_harness import Deployment, NotDescribed, Background, wait_for
from tests.tests_deferred_deletion import synthetic_study
from tests.deferred_load import write_report


def within_bound(times, interval, extra):
	'''	True when, in every window of the request starts, the count is at most window / interval + 1 + extra
	'''
	times = sorted(times)
	for i in range(len(times)):
		for j in range(i, len(times)):
			if (j - i + 1) > (times[j] - times[i]) / interval + 1 + extra + 1e-9:
				return False
	return True


class QueueBase(unittest.TestCase):
	PART = 'queued-removal'
	INSTANCES = 1

	def setUp(self):
		self.d = Deployment.load()
		self.nodes = self.d.running(self.PART, self.INSTANCES)
		self.proxy = self.d.needs_store_proxy()
		self.db = self.d.needs_database()
		self.interval = self.nodes[0].config()['S3'].get('deferred_delete_throttle_ms', 1000) / 1000.0
		self.addCleanup(self.settle)
		self.addCleanup(self.d.restore)
		self.bootstrap()

	# Routes

	def status(self, node=None):
		return (node or self.nodes[0]).get('/s3/deferred-delete/status').json()

	def bootstrap(self, replace=False, node=None):
		return (node or self.nodes[0]).post('/s3/deferred-delete/pacing/bootstrap', json={'Replace': True} if replace else {})

	def key_status(self, keys, node=None):
		r = (node or self.nodes[0]).post('/s3/deferred-delete/keys/status', json={'Keys': list(keys)})
		self.assertEqual(r.status_code, 200, r.text[:300])
		return {k['Key']: k for k in r.json()['Keys']}

	def wait_drained(self, timeout=180, node=None):
		return wait_for(lambda: (lambda s: s if s.get('QueueLength') == 0 and s.get('Retrying') == 0 and s.get('Drained') else None)(
			self.status(node)), timeout, 2, 'the queue did not drain')

	def settle(self):
		'''	Leave the queue empty for the next case
		'''
		self.proxy.set('pass')
		try:
			if not self.status().get('PacingBootstrapped'):
				self.bootstrap()
			self.wait_drained(240)
		except Exception:
			pass

	# Drainers

	def queue_keys(self, studies=4, per_series=10, hold=True):
		if hold:
			self.proxy.set('hang POST+/%s?delete' % self.d.store['bucket'])
		keys = []
		for _ in range(studies):
			study, ids, k = self.upload(node=self.nodes[len(keys) % len(self.nodes)], per_series=per_series)
			self.nodes[0].delete('/studies/' + study)
			keys += k
		return keys

	def small_batches(self, size=5, drain=None):
		for i, n in enumerate(self.nodes):
			n.reconfigure(lambda c, i=i: c['S3'].update({'deferred_delete_batch_size': size,
				'deferred_delete_drain': True if drain is None else drain(i)}))

	def assert_bound(self, since, extra=1):
		times = [s[0] for s in self.drain_requests(since)]
		self.assertTrue(within_bound(times, self.interval, extra),
			'request starts exceed the bound: %s' % ['%.2f' % (b - a) for a, b in zip(sorted(times), sorted(times)[1:])])
		return times

	def drainers(self, count):
		if len(self.nodes) < count:
			raise NotDescribed('%d draining instances needed' % count)
		return self.nodes[:count]

	# Data

	def upload(self, node=None, per_series=3, series=1):
		node = node or self.nodes[0]
		ids, study = [], None
		for data in synthetic_study('FTQ-' + uuid.uuid4().hex[:8], series=series, per_series=per_series):
			r = node.post('/instances', data=data, headers={'Content-Type': 'application/dicom'})
			self.assertEqual(r.status_code, 200, r.text[:300])
			ids.append(r.json()['ID'])
			study = r.json()['ParentStudy']
		keys = [node.get('/instances/%s/attachments/dicom/info' % i).json()['Uuid'] for i in ids]
		return study, ids, keys

	def object_present(self, key):
		return self.d.object_present(key)

	def drain_requests(self, since):
		return [s for s in self.proxy.starts(since, '?delete') if s[2].startswith('POST ')]

	# Store access rules (MinIO)

	def mc(self, *args, stdin=None):
		return self.d.mc(*args, stdin=stdin)

	def limited_user(self, deny_delete=(), deny_versioning=False):
		return self.d.restricted_store(self.nodes, deny_delete, deny_versioning)


class QueueFunctionTests(QueueBase):
	'''	Section 3, queued object removal
	'''

	def test_the_delete_request_returns_without_waiting_for_the_store(self):
		study, ids, keys = self.upload(per_series=3)
		with self.proxy.mode('slow 2'):
			started = time.monotonic()
			r = self.nodes[0].delete('/studies/' + study)
			took = time.monotonic() - started
			self.assertEqual(r.status_code, 200, r.text[:300])
			self.assertLess(took, 2, 'the delete waited for the store (%.1fs)' % took)
		self.assertGreaterEqual(self.status()['QueueLength'] + self.status().get('InFlight', 0), 1)
		self.wait_drained()
		for k in keys:
			self.assertFalse(self.object_present(k))

	def test_queued_keys_survive_a_restart_and_are_removed_afterwards(self):
		study, ids, keys = self.upload(per_series=4)
		self.proxy.set('hang POST+/%s?delete' % self.d.store['bucket'])
		self.nodes[0].delete('/studies/' + study)
		queued = wait_for(lambda: self.status()['QueueLength'] or None, 30, 1)
		for n in self.nodes:
			n.container.restart()
		for n in self.nodes:
			n.wait_up()
		self.proxy.set('pass')
		self.assertTrue(all(self.object_present(k) for k in keys))
		self.wait_drained()
		for k in keys:
			self.assertFalse(self.object_present(k), 'a queued key was lost across the restart')
		self.assertGreaterEqual(queued, 1)

	def test_a_partially_failed_batch_keeps_its_failed_keys(self):
		study, ids, keys = self.upload(per_series=4)
		rules = self.limited_user(deny_delete=[keys[0]])
		self.nodes[0].delete('/studies/' + study)
		wait_for(lambda: self.status()['QueueLength'] == 0, 60, 1)
		state = wait_for(lambda: (lambda s: s if s[keys[0]]['State'] in ('retrying', 'failed') else None)(self.key_status(keys)), 60, 1)
		self.assertTrue(all(state[k]['State'] == 'absent' for k in keys[1:]), state)
		self.assertTrue(self.object_present(keys[0]))
		wait_for(lambda: self.key_status([keys[0]])[keys[0]]['State'] == 'failed', 300, 5, 'the denied key did not reach the failed set')
		self.assertTrue(self.object_present(keys[0]), 'a failed key is kept in the store')
		rules()
		r = self.nodes[0].post('/s3/deferred-delete/failed/retry', json={'Keys': [keys[0]]})
		self.assertEqual(r.status_code, 200, r.text[:300])
		self.wait_drained()
		self.assertFalse(self.object_present(keys[0]))


class QueueFaults(QueueBase):
	'''	Section 5, queued object removal
	'''
	INSTANCES = 2

	def test_a_crash_between_the_index_commit_and_the_queue_insert(self):
		'''	The queue insert waits on a table lock held by the case; the instance is killed in that window.
			The object stays in the store, unreferenced and not queued: storage reconciliation finds it.
		'''
		study, ids, keys = self.upload(per_series=1)
		node = self.nodes[-1]
		with self.db.holding('LOCK TABLE queues IN EXCLUSIVE MODE'):
			call = Background(lambda: node.delete('/instances/' + ids[0], timeout=60))
			committed = wait_for(lambda: self.db.value('SELECT count(*) FROM resources WHERE publicid = :p', p=ids[0]) == 0, 20, 0.2,
				'the index removal did not commit before the queue insert')
			node.container.kill()
		node.container.start()
		node.wait_up()
		self.assertTrue(committed)
		self.assertTrue(self.object_present(keys[0]), 'the object was removed although the key was never queued')
		# Never queued: the bucket still holds the object, and nothing will remove it but reconciliation
		self.assertEqual(self.key_status([keys[0]])[keys[0]]['State'], 'present')
		self.assertEqual(self.nodes[0].get('/instances/' + ids[0]).status_code, 404)

	def test_a_failed_queue_insert_falls_back_to_synchronous_removal(self):
		study, ids, keys = self.upload(per_series=2)
		self.db.rows('''CREATE OR REPLACE FUNCTION ftests_refuse_queue() RETURNS trigger LANGUAGE plpgsql AS
			$$ BEGIN RAISE EXCEPTION 'ftests: queue insert refused'; END $$;
			CREATE TRIGGER ftests_refuse_queue BEFORE INSERT ON queues FOR EACH ROW EXECUTE PROCEDURE ftests_refuse_queue();
			SELECT 1''')
		self.addCleanup(lambda: self.db.rows('DROP TRIGGER IF EXISTS ftests_refuse_queue ON queues; DROP FUNCTION IF EXISTS ftests_refuse_queue(); SELECT 1'))
		r = self.nodes[0].delete('/studies/' + study)
		self.assertEqual(r.status_code, 200, r.text[:300])
		for k in keys:
			self.assertFalse(self.object_present(k), 'the object was neither queued nor removed')
		self.assertEqual(self.status()['QueueLength'], 0)

	def test_removal_continues_after_the_database_is_unavailable(self):
		study, ids, keys = self.upload(per_series=6)
		self.nodes[0].delete('/studies/' + study)
		with self.db.interrupted():
			time.sleep(12)
		self.wait_drained(240)
		self.assertEqual(self.status()['Failed'], 0)
		for k in keys:
			self.assertFalse(self.object_present(k))

	def test_per_key_outcomes_are_recovered_after_a_restart(self):
		study, ids, keys = self.upload(per_series=3)
		rules = self.limited_user(deny_delete=[keys[0]])
		self.nodes[0].delete('/studies/' + study)
		before = wait_for(lambda: (lambda s: s if s['State'] == 'retrying' else None)(self.key_status([keys[0]])[keys[0]]), 90, 1)
		for n in self.nodes:
			n.container.restart()
		for n in self.nodes:
			n.wait_up()
		after = self.key_status([keys[0]])[keys[0]]
		self.assertIn(after['State'], ('retrying', 'failed'), after)
		self.assertGreaterEqual(after['Attempts'], before['Attempts'], 'the attempts were lost across the restart')
		rules()
		if after['State'] == 'failed':
			self.nodes[0].post('/s3/deferred-delete/failed/retry', json={'Keys': [keys[0]]})
		self.wait_drained(300)
		self.assertFalse(self.object_present(keys[0]))

	def run_with_bucket(self, prepare):
		'''	Start one instance with queued object removal on a bucket prepared by `prepare(name)`;
			returns (container state, log)
		'''
		node = self.nodes[-1]
		bucket = 'ftq-%s' % uuid.uuid4().hex[:8]
		alias = (self.d.store.get('admin') or {}).get('alias', 'local')
		self.mc('mb', '%s/%s' % (alias, bucket))
		self.addCleanup(lambda: self.mc('rb', '--force', '%s/%s' % (alias, bucket)))
		prepare(alias, bucket)
		since = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime())
		node.reconfigure(lambda c: c['S3'].update({'s3_bucket': bucket, 'deferred_delete': True}), restart=False)
		node.container.restart()
		state = wait_for(lambda: node.container.state() in ('exited', 'dead') and node.container.state() or (node.up() and 'running'), 90, 1)
		return state, node.container.logs(since)

	def test_buckets_with_versioning_enabled_suspended_or_not_determinable_are_refused(self):
		for label, prepare in (
				('enabled', lambda a, b: self.mc('version', 'enable', '%s/%s' % (a, b))),
				('suspended', lambda a, b: (self.mc('version', 'enable', '%s/%s' % (a, b)), self.mc('version', 'suspend', '%s/%s' % (a, b))))):
			with self.subTest(label):
				state, log = self.run_with_bucket(prepare)
				self.assertEqual(state, 'exited', log[-800:])
				self.assertIn('deferred_delete is refused', log)
				self.assertIn('never been versioned', log)
				self.nodes[-1].restore()
		with self.subTest('not determinable'):
			# Only this instance is switched, and not waited for: it is expected to refuse to start
			node = self.nodes[-1]
			self.d.restricted_store([node], deny_versioning=True, restart=False)
			since = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime())
			node.container.restart()
			state = wait_for(lambda: node.container.state() in ('exited', 'dead') and node.container.state() or (node.up() and 'running'), 90, 1)
			log = node.container.logs(since)
			self.assertEqual(state, 'exited', log[-800:])
			self.assertIn('deferred_delete is refused', log)

	def test_a_bucket_that_cannot_be_reached_charges_no_key_an_attempt(self):
		study, ids, keys = self.upload(per_series=4)
		with self.proxy.mode('refuse'):
			self.nodes[0].delete('/studies/' + study)
			time.sleep(30)
			# The failures are counted by the instance that held the token, whichever it was
			statuses = {n.name: self.status(n) for n in self.nodes}
			self.assertGreater(sum(s.get('ConsecutiveRequestFailures', 0) for s in statuses.values()), 0, statuses)
			status = self.status()
			self.assertEqual(status['Failed'], 0)
			self.assertEqual(status.get('Retrying', 0), 0, 'a key was charged an attempt while the bucket was unreachable')
			# A key the bucket could not be asked about is unknown, never absent
			outcomes = self.key_status(keys)
			for k in keys:
				self.assertEqual((outcomes[k]['State'], outcomes[k].get('Reason')), ('unknown', 'bucket-unreachable'), outcomes[k])
		self.wait_drained()
		for k in keys:
			self.assertFalse(self.object_present(k))

	def test_a_retry_scheduled_for_later_is_still_sent_after_queued_removal_is_switched_off(self):
		study, ids, keys = self.upload(per_series=2)
		rules = self.limited_user(deny_delete=[keys[0]])
		self.nodes[0].delete('/studies/' + study)
		wait_for(lambda: self.key_status([keys[0]])[keys[0]]['State'] == 'retrying', 90, 1)
		for n in self.nodes:
			n.reconfigure(lambda c: c['S3'].update({'deferred_delete': False}))
		self.assertFalse(self.status().get('Drained'), 'drained reported while a retry is scheduled')
		rules()
		wait_for(lambda: self.key_status([keys[0]])[keys[0]]['State'] == 'absent', 300, 5, 'the scheduled retry was not sent')
		self.assertFalse(self.object_present(keys[0]))
		wait_for(lambda: self.status().get('Drained'), 60, 2)

	def test_a_failed_record_whose_object_is_gone_clears(self):
		study, ids, keys = self.upload(per_series=2)
		rules = self.limited_user(deny_delete=[keys[0]])
		self.nodes[0].delete('/studies/' + study)
		wait_for(lambda: self.key_status([keys[0]])[keys[0]]['State'] == 'failed', 300, 5, 'the denied key did not fail')
		# The object goes another way (here: removed with the store's own credentials); the record is then stale
		self.d.s3().delete_object(Bucket=self.d.store['bucket'], Key=keys[0])
		rules()
		r = self.nodes[0].post('/s3/deferred-delete/failed/retry', json={'Keys': [keys[0]]})
		self.assertEqual(r.status_code, 200, r.text[:300])
		self.wait_drained()
		self.assertEqual(self.key_status([keys[0]])[keys[0]]['State'], 'absent')
		self.assertEqual(self.status()['Failed'], 0)

	def test_a_failed_delete_request_is_not_repeated_by_the_sdk_and_the_next_attempt_takes_a_new_grant(self):
		study, ids, keys = self.upload(per_series=2)
		since = time.time()
		self.proxy.set('hang POST+/%s?delete' % self.d.store['bucket'])
		self.nodes[0].delete('/studies/' + study)
		wait_for(lambda: self.drain_requests(since), 30, 0.2)
		self.proxy.set('reset')
		time.sleep(0.5)
		self.proxy.set('pass')
		self.wait_drained()
		starts = sorted(s[0] for s in self.drain_requests(since))
		self.assertGreaterEqual(len(starts), 2, starts)
		self.assertGreaterEqual(starts[1] - starts[0], self.interval * 0.9,
			'the failed request was repeated without a new grant (%.2fs apart)' % (starts[1] - starts[0]))


	def test_a_request_closed_unanswered_on_a_kept_connection_is_not_sent_again(self):
		'''	One grant is one request on the wire (S-6). A batch drains normally, so that the delete client
			has had a connection to the store; seconds later the next batch's request is closed by the store
			path before any answer. An HTTP client that keeps connections may send the request again, by
			itself, on a fresh one: that would be a second start for the grant. One start is allowed within
			the interval
		'''
		bucket = self.d.store['bucket']
		self.small_batches(drain=lambda i: i == 0)
		node = self.nodes[0]
		peer = set(node.container.address())
		self.proxy.set('pass')
		self.queue_keys(studies=1, per_series=3, hold=False)
		self.wait_drained(node=node)
		study, ids, keys = self.upload(node=node, per_series=3)
		since = time.time()
		self.proxy.set('reset POST+/%s?delete' % bucket)
		node.delete('/studies/' + study)
		first = wait_for(lambda: [s for s in self.drain_requests(since) if s[1] in peer], 30, 0.05, 'the batch was not sent')
		time.sleep(self.interval * 0.9)
		within = [s for s in self.drain_requests(since) if s[1] in peer and s[0] < first[0][0] + self.interval * 0.9]
		self.proxy.set('pass')
		self.assertEqual(len(within), 1, 'the request was sent again within its grant: %s' % ['%.3f' % (s[0] - first[0][0]) for s in within])
		self.wait_drained(node=node)
		for k in keys:
			self.assertFalse(self.object_present(k))


	def test_a_redirected_batch_request_is_not_followed_within_its_grant(self):
		'''	One grant is one request on the wire (S-6). The store path answers the batch request with a
			redirect back to itself: a client that follows it sends a second request in the same transfer.
			One start is allowed within the interval; the batch is sent again only with a later grant
		'''
		bucket = self.d.store['bucket']
		self.small_batches(drain=lambda i: i == 0)
		node = self.nodes[0]
		peer = set(node.container.address())
		study, ids, keys = self.upload(node=node, per_series=3)
		since = time.time()
		self.proxy.set('deny 307 POST+/%s?delete' % bucket)
		node.delete('/studies/' + study)
		first = wait_for(lambda: [s for s in self.drain_requests(since) if s[1] in peer], 30, 0.05, 'the batch was not sent')
		time.sleep(self.interval * 0.9)
		within = [s for s in self.drain_requests(since) if s[1] in peer and s[0] < first[0][0] + self.interval * 0.9]
		denied = [d for d in self.proxy.denied(since) if d[1] in peer]
		self.proxy.set('pass')
		self.assertTrue(denied, 'the proxy did not answer the batch with the redirect')
		self.assertEqual(len(within), 1, 'the redirect was followed within the grant: %s' % ['%.3f' % (s[0] - first[0][0]) for s in within])
		self.wait_drained(node=node)
		self.assertGreaterEqual(len([s for s in self.drain_requests(since) if s[1] in peer]), 2, 'the batch was not sent again with a later grant')
		for k in keys:
			self.assertFalse(self.object_present(k))


class DrainerFaults(QueueBase):
	'''	Several drainers, the bound on request starts for the deployment, and the pacing token
		(section 5; check V-22 of oak-tree/medical-imaging/imaging-development-env#107, contract S-6)
	'''
	INSTANCES = 2

	def run_drain(self, count):
		chosen = self.drainers(count)
		# The deployment's other instances are set not to drain, so that the requests are the chosen ones'
		self.small_batches(drain=lambda i: i < count)
		self.nodes = chosen
		since = time.time()
		keys = self.queue_keys(studies=count * 2)
		self.proxy.set('pass')
		self.wait_drained(600)
		times = self.assert_bound(since)
		peers = {s[1] for s in self.drain_requests(since)}
		for k in keys[:5]:
			self.assertFalse(self.object_present(k))
		return times, peers

	def test_two_draining_instances_stay_within_the_bound(self):
		times, peers = self.run_drain(2)
		self.assertGreaterEqual(len(times), 8)
		self.assertLessEqual(peers, self.addresses(), 'a request came from an instance set not to drain')

	def test_four_draining_instances_stay_within_the_bound(self):
		times, peers = self.run_drain(4)
		self.assertGreaterEqual(len(times), 8)
		self.assertLessEqual(peers, self.addresses(), 'a request came from an instance set not to drain')

	def addresses(self):
		return {a for n in self.nodes for a in n.container.address()}

	def clock_offset(self, node):
		'''	The instance's wall clock against this process's, from Orthanc's /tools/now (UTC, to a second)
		'''
		import calendar
		before = time.time()
		r = requests.get(node.url + '/tools/now', headers=self.d.headers(), timeout=10)
		after = time.time()
		r.raise_for_status()
		return calendar.timegm(time.strptime(r.text.strip(), '%Y%m%dT%H%M%S')) - (before + after) / 2.0

	def test_instances_whose_clocks_differ_by_minutes_stay_within_the_bound(self):
		'''	Draining instances whose wall clocks differ by a minute or more (for example one run under
			libfaketime): the starts, timed by the proxy's one clock, keep the S-6 bound and more than one
			interval between them, and the queue drains. Without such instances the case is skipped
		'''
		chosen = self.drainers(min(4, len(self.nodes)))
		offsets = {n.name: self.clock_offset(n) for n in chosen}
		if max(offsets.values()) - min(offsets.values()) < 60:
			raise NotDescribed('no two draining instances have clocks a minute or more apart: %r' % offsets)
		self.small_batches(drain=lambda i: i < len(chosen))
		self.nodes = chosen
		since = time.time()
		keys = self.queue_keys(studies=len(chosen) * 2)
		self.proxy.set('pass')
		self.wait_drained(600)
		times = self.assert_bound(since, extra=0)
		self.assertGreaterEqual(len(times), 8)
		times = sorted(times)
		spacing = min(b - a for a, b in zip(times, times[1:]))
		self.assertGreater(spacing, self.interval * 0.9, 'two starts %.3fs apart with clocks that differ' % spacing)
		self.assertGreaterEqual(len({s[1] for s in self.drain_requests(since)}), 2, 'only one instance drained')
		for k in keys[:5]:
			self.assertFalse(self.object_present(k))
		write_report('pacing-clock-skew', {'offsets': offsets, 'starts': len(times), 'minimum_spacing': round(spacing, 3)})

	def test_an_instance_set_not_to_drain_sends_no_delete_request(self):
		self.small_batches(drain=lambda i: i != 0)
		quiet = set(self.nodes[0].container.address())
		since = time.time()
		self.queue_keys(studies=2)
		self.proxy.set('pass')
		self.wait_drained(300)
		self.assertTrue(self.drain_requests(since))
		self.assertFalse({s[1] for s in self.drain_requests(since)} & quiet, 'the instance set not to drain sent a request')

	def test_without_a_bootstrap_nothing_drains_and_bootstrap_twice_at_once_makes_one_token(self):
		self.db.rows("DELETE FROM keyvaluestores WHERE storeid LIKE 's3-deferred-delete%' RETURNING 1")
		self.db.rows("DELETE FROM queues WHERE queueid LIKE 's3-deferred-delete-%token%' OR queueid LIKE 's3-deferred-delete-%permit%' RETURNING 1")
		for n in self.nodes:
			n.container.restart()
		for n in self.nodes:
			n.wait_up()
		self.assertFalse(self.status().get('PacingBootstrapped'))
		since = time.time()
		study, ids, keys = self.upload(per_series=3)
		self.nodes[0].delete('/studies/' + study)
		time.sleep(10)
		self.assertFalse(self.drain_requests(since), 'a delete request was sent before the bootstrap')
		self.assertTrue(all(self.object_present(k) for k in keys))
		calls = [Background(self.bootstrap, node=n) for n in self.nodes]
		answers = [c.join(30) for c in calls]
		self.assertEqual(sorted(a.status_code for a in answers)[0], 201, [a.text[:200] for a in answers])
		self.wait_drained()
		times = self.assert_bound(since, extra=0)
		self.assertTrue(times)

	def test_a_holder_killed_with_the_token_is_recovered_once_within_the_bound(self):
		self.nodes = self.drainers(min(4, len(self.nodes)))
		self.small_batches()
		since = time.time()
		keys = self.queue_keys(studies=len(self.nodes))
		self.proxy.set('pass')
		first = wait_for(lambda: self.drain_requests(since), 30, 0.2)
		self.proxy.set('hang POST+/%s?delete' % self.d.store['bucket'])
		holder_ip = wait_for(lambda: self.drain_requests(first[-1][0] + 0.001) and self.drain_requests(first[-1][0] + 0.001)[-1][1], 30, 0.2)
		holder = next(n for n in self.nodes if holder_ip in n.container.address())
		before = self.status(self.nodes[0] if holder is not self.nodes[0] else self.nodes[1])['Recoveries']
		holder.container.kill()
		self.proxy.set('pass')
		other = next(n for n in self.nodes if n is not holder)
		status = wait_for(lambda: (lambda s: s if s['Recoveries'] > before else None)(self.status(other)), 120, 2, 'the lost token was not recovered')
		self.assertEqual(status['Recoveries'], before + 1, 'more than one recovery')
		holder.container.start()
		holder.wait_up()
		self.wait_drained(600, node=other)
		self.assert_bound(since, extra=1)

	def test_an_administrator_replaces_the_token_and_the_permit(self):
		r = self.bootstrap(replace=True)
		self.assertEqual(r.status_code, 201, r.text[:300])
		status = self.status()
		self.assertTrue(status['PacingBootstrapped'])
		self.assertTrue(status['RecoveryPermit'])
		since = time.time()
		study, ids, keys = self.upload(per_series=2)
		self.nodes[0].delete('/studies/' + study)
		self.wait_drained()
		self.assert_bound(since, extra=1)


TOKEN_QUEUE = 's3-deferred-delete-token'
PERMIT_QUEUE = 's3-deferred-delete-permit'
PACING_STORE = 's3-deferred-delete-pacing'
EVENTS_STORE = 's3-deferred-delete-events'


class PacingScheduleFaults(QueueBase):
	'''	The schedules of V-22 (oak-tree/medical-imaging/imaging-development-env#107) on a deployment,
		each brought about from outside the drainers and observed as it happens: locks on the Orthanc
		queue and key-value tables (the drainers' pacing steps are statements on them, seen waiting in
		pg_stat_activity), requests held at the proxy for one instance or all, and paused instances. Each
		case checks that the intended schedule occurred, then the S-6 bound on the request starts as the
		store received them, the events, and the token left.
	'''
	INSTANCES = 2

	def setUp(self):
		super().setUp()
		self.bucket = self.d.store['bucket']
		# Each schedule starts from one canonical token, whatever an earlier case left
		self.settle()
		self.assertTrue(self.canonical(), 'no canonical token')
		s3 = self.nodes[0].config()['S3']
		self.recovery = float(s3.get('deferred_delete_pacing_recovery') or 60)
		self.request_timeout = float(s3.get('deferred_delete_request_timeout') or 30)
		self.validity = 2.0

	# What the drainers left in the database

	def token_values(self):
		return [r[0] for r in self.db.rows("SELECT convert_from(value, 'UTF8') FROM queues WHERE queueid = :q ORDER BY id", q=TOKEN_QUEUE)]

	def canonical(self):
		return self.db.value("SELECT convert_from(value, 'UTF8') FROM keyvaluestores WHERE storeid = :s AND key = 'token'", s=PACING_STORE)

	def events(self, kind):
		return self.db.value("SELECT count(*) FROM keyvaluestores WHERE storeid = :s AND key LIKE :k", s=EVENTS_STORE, k=kind + '-%')

	def waiting(self, table):
		'''	The client addresses of the drainers whose statement on `table` waits for a lock
		'''
		return {r[0] for r in self.db.rows('''SELECT host(client_addr) FROM pg_stat_activity WHERE wait_event_type = 'Lock'
			AND datname = current_database() AND query ILIKE :t''', t='%%%s%%' % table)}

	def addresses(self, nodes):
		return {a: n for n in nodes for a in n.container.address()}

	@contextlib.contextmanager
	def locked(self, *statements, commit=False):
		'''	The statements run in one transaction kept open for the block; it ends by commit or rollback,
			which releases every drainer waiting on it at once
		'''
		from sqlalchemy import create_engine, text
		engine = create_engine(self.db.spec['url'])        # transactional, unlike the harness's own engine
		conn = engine.connect()
		tx = conn.begin()
		try:
			for sql in statements:
				conn.execute(text(sql))
			yield conn
		except BaseException:
			tx.rollback()
			raise
		else:
			(tx.commit if commit else tx.rollback)()
		finally:
			conn.close()
			engine.dispose()

	def hold_drains(self, peer=None):
		self.proxy.set('hang POST+/%s?delete%s' % (self.bucket, '&peer:%s' % peer if peer else ''))

	def starts(self, since):
		'''	When each batch request was sent: the client's start, as the proxy framed it, whether or not
			the proxy held it. The S-6 bound is on these
		'''
		return [s[0] for s in self.proxy.starts(since) if s[2].startswith('POST ') and '?delete' in s[2]]

	def idle_token(self):
		'''	Once the drain is idle, one token is queued and it is the canonical one
		'''
		return wait_for(lambda: (lambda v: v if v == [self.canonical()] else None)(self.token_values()), 60, 1,
			'the queue does not hold the one canonical token: %r' % self.token_values())

	# The schedules

	def test_a_second_token_taken_by_drainers_released_together_is_dropped_and_the_bound_holds(self):
		chosen = self.drainers(min(4, len(self.nodes)))
		self.small_batches(drain=lambda i: i < len(chosen))
		self.queue_keys(studies=len(chosen) * 2)
		recoveries = self.events('recovery')
		ips = self.addresses(chosen)
		with self.locked('LOCK TABLE queues IN ACCESS EXCLUSIVE MODE',
				"INSERT INTO queues (queueid, value) VALUES ('%s', convert_to('ftests-second-token', 'UTF8'))" % TOKEN_QUEUE, commit=True):
			self.proxy.set('pass')
			contenders = wait_for(lambda: (lambda w: w if len(w) >= 2 else None)(self.waiting('queues') & set(ips)), 60, 0.2,
				'the drainers did not wait for the queue together')
			since = time.time()
		self.wait_drained(600)
		times = self.starts(since)
		self.assertTrue(times)
		self.assertTrue(within_bound(times, self.interval, 0), 'two tokens let requests start too close together')
		self.assertNotIn('ftests-second-token', self.token_values(), 'the second token was not dropped')
		self.idle_token()
		self.assertEqual(self.events('recovery'), recoveries)
		write_report('pacing-second-token', {'contenders': sorted(contenders), 'starts': len(times)})

	def test_four_drainers_that_find_the_token_lost_together_make_one_recovery(self):
		chosen = self.drainers(4)
		if len(chosen) < 4:
			raise NotDescribed('four draining instances needed')
		self.small_batches(drain=lambda i: i < len(chosen))
		self.wait_drained(240)
		self.assertEqual(sum(self.status(n).get('InFlight', 0) for n in chosen), 0)
		self.idle_token()
		recoveries = self.events('recovery')
		self.db.autocommit("DELETE FROM queues WHERE queueid = '%s'" % TOKEN_QUEUE)
		self.queue_keys(studies=4)
		self.proxy.set('pass')
		lost = time.time()
		# They observe the empty queue from now; they are held together across the end of R
		time.sleep(max(0.0, self.recovery - 4))
		ips = self.addresses(chosen)
		with self.locked('LOCK TABLE queues IN ACCESS EXCLUSIVE MODE'):
			while time.time() < lost + self.recovery + 4:
				time.sleep(0.2)
			contenders = wait_for(lambda: (lambda w: w if len(w) == len(chosen) else None)(self.waiting('queues') & set(ips)), 30, 0.2,
				'not all four drainers were waiting at the end of R')
		wait_for(lambda: self.events('recovery') > recoveries, 120, 1, 'the lost token was not recovered')
		self.wait_drained(600)
		self.assertEqual(self.events('recovery'), recoveries + 1, 'more than one recovery')
		self.idle_token()
		write_report('pacing-lost-token', {'contenders': sorted(contenders)})

	def test_a_request_ended_by_its_timeout_returns_the_token_in_time(self):
		'''	The holder's request is held at the proxy: the SDK ends it at the request timeout T, the holder
			returns the token within H, and the next request starts with no recovery
		'''
		chosen = self.drainers(2)
		self.small_batches(drain=lambda i: i < len(chosen))
		self.queue_keys(studies=2)
		recoveries = self.events('recovery')
		since = time.time()
		self.hold_drains()
		[(t, peer, held, line, agent)] = wait_for(lambda: self.proxy.abandoned(since), self.request_timeout * 3 + 30, 0.2,
			'the held request did not end')
		self.assertGreaterEqual(held, self.request_timeout - 0.5)
		self.assertLessEqual(held, self.request_timeout + 3.0, 'the request outlived its timeout')
		self.proxy.set('pass')
		wait_for(lambda: self.starts(t), self.recovery - 2, 0.2, 'no request started before a recovery would: the token was not returned')
		self.assertEqual(self.events('recovery'), recoveries)
		self.wait_drained(600)
		self.idle_token()

	def test_a_holder_stalled_past_its_hold_limit_drops_the_token_and_recovery_follows(self):
		'''	The holder is paused while its request is held, for longer than H. Resumed, its request ends
			and it is past H: it drops the token rather than returning it, nothing starts until a recovery,
			and the recovery is the only one
		'''
		chosen = self.drainers(2)
		self.small_batches(drain=lambda i: i < len(chosen))
		self.queue_keys(studies=2)
		recoveries = self.events('recovery')
		since = time.time()
		self.hold_drains()
		first = wait_for(lambda: [s for s in self.proxy.starts(since) if s[2].startswith('POST ')], 60, 0.2, 'no drainer sent')
		holder = self.addresses(chosen)[first[0][1]]
		holder.container.pause()
		self.addCleanup(lambda: holder.container.state() == 'paused' and holder.container.unpause())
		hold_limit = self.validity + self.request_timeout + self.interval
		time.sleep(hold_limit + 2)
		holder.container.unpause()
		wait_for(lambda: self.proxy.abandoned(since), 30, 0.2, 'the stalled request did not end')
		resumed = time.time()
		self.proxy.set('pass')
		self.assertEqual([r for r in self.proxy.released(since) if r[1] == first[0][1]], [], 'the stalled request reached the store')
		wait_for(lambda: self.events('recovery') > recoveries, self.recovery + 60, 0.5, 'the dropped token was not recovered')
		recovered = time.time()
		early = [a for a in self.starts(resumed) if a < recovered - 1.0]
		self.assertEqual(early, [], 'a request started before the recovery: the stalled holder returned its token')
		self.wait_drained(600)
		self.assertEqual(self.events('recovery'), recoveries + 1)
		self.idle_token()

	def test_several_displaced_holders_released_together_stay_within_the_limit(self):
		chosen = self.drainers(min(4, len(self.nodes)))
		if len(chosen) < 4:
			raise NotDescribed('four draining instances needed: two paused holders and two live drainers')
		self.small_batches(drain=lambda i: i < len(chosen))
		self.queue_keys(studies=len(chosen) * 2)
		recoveries, late = self.events('recovery'), self.events('late-start')
		since = time.time()
		self.hold_drains()
		ips = self.addresses(chosen)
		paused = []
		for _ in range(len(chosen) - 2):
			held = wait_for(lambda: [s for s in self.proxy.starts(since) if s[2].startswith('POST ') and s[1] not in
				{a for n in paused for a in n.container.address()}], self.recovery * 3 + 60, 0.5, 'no holder sent')
			holder = ips[held[-1][1]]
			holder.container.pause()
			self.addCleanup(lambda n=holder: n.container.state() == 'paused' and n.container.unpause())
			paused.append(holder)
		live = [n for n in chosen if n not in paused]
		# Each paused holder is identified among the displaced holders (process "<hostname>:<pid>:<id>")
		# before anything is released
		hosts = {n.container.hostname(): n.name for n in paused}
		def identified():
			found = {h['Process'].split(':')[0] for h in self.status(live[0]).get('DisplacedHolders') or []}
			return found if set(hosts) <= found else None
		wait_for(identified, self.recovery * 4 + 60, 1, 'the paused holders %s are not both reported displaced' % sorted(hosts.values()))
		displaced_before = self.status(live[0]).get('DisplacedHolders')
		self.assertGreaterEqual(len(displaced_before), 2)
		released = time.time()
		self.proxy.set('pass')
		threads = [threading.Thread(target=n.container.unpause) for n in paused]
		[t.start() for t in threads]
		[t.join() for t in threads]
		self.wait_drained(900, node=live[0])
		extra = self.events('recovery') - recoveries
		times = self.starts(since)
		# S-6: W / I + 1 + 2E + D, with E the recoveries and D the displaced holders
		self.assertTrue(within_bound(times, self.interval, 2 * extra + len(paused)),
			'the starts exceed the limit of S-6 with %d recoveries and %d displaced holders' % (extra, len(paused)))
		self.assertGreaterEqual(self.events('late-start') - late, len(paused) - 1, 'the late starts were not counted')
		wait_for(lambda: not self.status(live[0]).get('DisplacedHolders'), 120, 1, 'the displaced-holder records were not cleared')
		write_report('pacing-displaced-holders', {'paused': [n.name for n in paused], 'recoveries': extra,
			'displaced_before': displaced_before, 'starts_after_release': len([t for t in times if t >= released])})

	def test_a_key_another_drainer_removes_while_a_stalled_request_holds_it_ends_with_no_record(self):
		'''	A drainer's request for a key is held and the drainer paused, past the key's reservation; another
			drainer recovers the token, takes the key again and removes it. Resumed, the stalled request has
			outlived its timeout and fails as a whole: no attempt is charged and no record is left, and the
			key is absent. (The per-key error record racing a removal needs a request that outlives the
			reservation, 2H + 10 s, and still answers: reachable only with orthanc-s3's fake clock, in its
			unit test Drain.OneDrainerRemovesAKeyWhileAnotherRecordsAnErrorForIt.)
		'''
		chosen = self.drainers(2)
		self.small_batches(drain=lambda i: i < len(chosen))
		since = time.time()
		self.hold_drains()
		study, ids, keys = self.upload(per_series=1)
		self.nodes[0].delete('/studies/' + study)
		[key] = keys
		ips = self.addresses(chosen)
		first = wait_for(lambda: [s for s in self.proxy.starts(since) if s[2].startswith('POST ')], 60, 0.2, 'no drainer sent')
		x = ips[first[0][1]]
		x.container.pause()
		self.addCleanup(lambda: x.container.state() == 'paused' and x.container.unpause())
		self.hold_drains(peer=first[0][1])
		wait_for(lambda: not self.object_present(key), self.recovery * 3 + 120, 1, 'the other drainer did not remove the key')
		self.assertTrue([s for s in self.proxy.starts(since) if s[2].startswith('POST ') and s[1] != first[0][1]], 'no request from another drainer')
		thawed = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime())
		x.container.unpause()
		wait_for(lambda: 'Timeout was reached' in x.container.logs(thawed), 60, 1, 'the stalled request did not end')
		self.proxy.set('pass')
		other = next(n for n in chosen if n is not x)
		self.wait_drained(240, node=other)
		status = self.status(other)
		self.assertEqual((status.get('Retrying', 0), status.get('Failed', 0)), (0, 0), status)
		self.assertEqual(self.key_status([key], node=other)[key]['State'], 'absent')


	# Schedules with a holder out for longer than R, and a recovery cut short (the deployment forms of
	# orthanc-s3's Stopped.OneProcessDisplacedSeveralTimesInALongPeriod,
	# Stopped.AnAdministratorReplacementWithAHolderPastItsFinalCheck and
	# Recovery.ARecoveringProcessKilledAtEachPointOfItsLastStep)

	def displaced_hosts(self, node):
		return {h['Process'].split(':')[0] for h in self.status(node).get('DisplacedHolders') or []}

	def hold_and_pause(self, holder, other, since, keys=(2, 5)):
		'''	The holder's next batch request is held at the proxy, from that instance only, and the holder
			paused with it: it is out, past its send, holding the token. The other instance is paused from
			an idle queue, when it holds nothing, so that the holder is the one that takes the token, and
			resumed once the holder is out
		'''
		self.restore_pacing([holder, other])
		other.container.pause()
		self.addCleanup(lambda: other.container.state() == 'paused' and other.container.unpause())
		ip = holder.container.address()[0]
		self.proxy.set('hang POST+/%s?delete&peer:%s' % (self.bucket, ip))
		since = time.time()                     # only a request sent after the hold is in place counts
		# Uploaded and deleted through the holder: the other instance is paused
		for _ in range(keys[0]):
			study, ids, k = self.upload(node=holder, per_series=keys[1])
			holder.delete('/studies/' + study)
		wait_for(lambda: [s for s in self.proxy.starts(since) if s[1] == ip and s[2].startswith('POST ')], self.recovery * 3 + 60, 0.2,
			'%s did not take the token' % holder.name)
		holder.container.pause()
		self.addCleanup(lambda: holder.container.state() == 'paused' and holder.container.unpause())
		other.container.unpause()

	def test_one_process_displaced_three_times_in_a_long_period(self):
		'''	Three times, the same instance is out with the token for longer than R and the other recovers.
			Each time the instance is identified among the displaced holders; over the period there are
			three recoveries, the starts keep W / I + 1 + 2E + D with E = 3 and D at most 1, and the records
			clear
		'''
		holder, other = self.drainers(2)
		self.small_batches(drain=lambda i: i < 2)
		host = holder.container.hostname()
		recoveries, late = self.events('recovery'), self.events('late-start')
		since = time.time()
		rounds = []
		for n in range(3):
			before, started = self.events('recovery'), time.time()
			self.hold_and_pause(holder, other, started)
			try:
				wait_for(lambda: self.events('recovery') > before, self.recovery * 3 + 60, 1, 'round %d: no recovery while %s was out' % (n + 1, holder.name))
			except AssertionError as err:
				st = self.status(other)
				raise AssertionError('%s; other: %r; tokens %r; canonical %r; permit queue %r' % (err,
					{k: st.get(k) for k in ('QueueLength', 'InFlight', 'RecoveryPermit', 'PacingBootstrapped', 'Recoveries', 'Replacements',
						'DisplacedHolders', 'Drained', 'LastRequestError')},
					self.token_values(), self.canonical(),
					[r[0] for r in self.db.rows("SELECT convert_from(value, 'UTF8') FROM queues WHERE queueid = :q", q=PERMIT_QUEUE)]))
			wait_for(lambda: host in self.displaced_hosts(other) or None, 60, 1, 'round %d: %s not reported displaced' % (n + 1, holder.name))
			wait_for(lambda: [s for s in self.proxy.starts(started) if s[1] != holder.container.address()[0] and s[2].startswith('POST ')], 60, 0.5,
				'round %d: the other instance did not drain after the recovery' % (n + 1))
			holder.container.unpause()
			self.proxy.set('pass')
			rounds.append(round(time.time() - started, 1))
		self.wait_drained(600, node=other)
		extra = self.events('recovery') - recoveries
		self.assertEqual(extra, 3, 'recoveries in the period')
		times = self.starts(since)
		self.assertTrue(within_bound(times, self.interval, 2 * extra + 1), 'the starts exceed W / I + 1 + 2E + D with E = 3, D = 1')
		wait_for(lambda: not self.displaced_hosts(other) or None, 120, 1, 'the displaced-holder records were not cleared')
		self.idle_token()
		write_report('pacing-displaced-three-times', {'rounds_seconds': rounds, 'recoveries': extra,
			'late_starts': self.events('late-start') - late, 'starts': len(times)})

	def test_an_administrator_replacement_while_a_holder_is_out(self):
		'''	An instance is out with the token, past its send; an administrator replaces the token and the
			permit. The instance is identified among the displaced holders, the other drains on the new
			token with no recovery, the starts keep the bound with E = 1 and D = 1, and one canonical token
			is left
		'''
		holder, other = self.drainers(2)
		self.small_batches(drain=lambda i: i < 2)
		host = holder.container.hostname()
		since = time.time()
		self.hold_and_pause(holder, other, since)
		recoveries, replacements = self.events('recovery'), self.status(other).get('Replacements', 0)
		replaced = time.time()
		r = self.bootstrap(replace=True, node=other)
		self.assertEqual(r.status_code, 201, r.text[:300])
		wait_for(lambda: host in self.displaced_hosts(other) or None, 60, 1, '%s not reported displaced after the replacement' % holder.name)
		wait_for(lambda: [s for s in self.proxy.starts(replaced) if s[1] != holder.container.address()[0] and s[2].startswith('POST ')], 60, 0.5,
			'the other instance did not drain on the new token')
		holder.container.unpause()
		self.proxy.set('pass')
		self.wait_drained(600, node=other)
		self.assertEqual(self.status(other).get('Replacements', 0), replacements + 1)
		self.assertEqual(self.events('recovery'), recoveries, 'a recovery ran beside the replacement')
		self.assertTrue(within_bound(self.starts(since), self.interval, 2 * 1 + 1), 'the starts exceed W / I + 1 + 2E + D with E = 1, D = 1')
		wait_for(lambda: not self.displaced_hosts(other) or None, 120, 1, 'the displaced-holder records were not cleared')
		self.idle_token()

	def restore_pacing(self, nodes):
		'''	Every instance running, one canonical token and a permit, and the queue drained, whatever an
			earlier point of the case left
		'''
		for n in nodes:
			if n.container.state() != 'running':
				n.container.start()
				n.wait_up()
		self.proxy.set('pass')
		# A token a drainer has in hand is not in the queue: it is lost only if it stays away once the
		# drain is idle
		try:
			self.wait_drained(240, node=nodes[0])
		except AssertionError:
			pass
		try:
			wait_for(lambda: (self.status(nodes[0]).get('RecoveryPermit') and self.canonical() in self.token_values()) or None,
				self.interval * 10 + 5, 0.5)
			present = True
		except AssertionError:
			present = False
		if not present:
			r = self.bootstrap(replace=True, node=nodes[0])
			self.assertEqual(r.status_code, 201, r.text[:300])
		self.wait_drained(240, node=nodes[0])
		# The stack is idle with every instance running: a displaced-holder record left now is of a
		# process an earlier case killed or restarted, and the administrator's route clears it
		stale = [h['Process'] for h in self.status(nodes[0]).get('DisplacedHolders') or []]
		if stale:
			r = nodes[0].post('/s3/deferred-delete/pacing/holders/clear', json={'Processes': stale})
			self.assertEqual(r.status_code, 200, r.text[:300])
		# A token that is not the canonical one is dropped only when a drainer reserves it: work makes
		# the drainers reserve until only the canonical token is left
		for _ in range(5):
			if self.token_values() == [self.canonical()]:
				break
			self.queue_keys(studies=1, per_series=5, hold=False)
			self.wait_drained(240, node=nodes[0])
		self.idle_token()

	def lose_token(self):
		'''	The canonical token removed from the queue, and seen to stay away: a drainer that had it in hand
			when it was removed puts it back, and it is removed again
		'''
		canonical = self.canonical()
		for _ in range(10):
			self.db.autocommit("DELETE FROM queues WHERE queueid = '%s'" % TOKEN_QUEUE)
			time.sleep(self.interval * 3)
			if canonical not in self.token_values():
				return
		raise AssertionError('the token kept coming back')

	@contextlib.contextmanager
	def recovery_gate(self, point):
		'''	Stops a recovering process at one write of its last step: before the canonical record (a row
			lock on it), after it and before the token is queued (a row lock on the grant record, written
			between the two), and after the token is queued and before the permit is put back (a trigger
			on the test database that makes inserts into the permit queue wait for an advisory lock this
			process holds; dropped afterwards). @yields the table the stopped statement waits on
		'''
		if point in ('token', 'grant'):
			with self.locked("SELECT 1 FROM keyvaluestores WHERE storeid = '%s' AND key = '%s' FOR UPDATE" % (PACING_STORE, point)):
				yield 'keyvaluestores'
			return
		self.db.autocommit('''CREATE OR REPLACE FUNCTION ftests_permit_gate() RETURNS trigger AS $$
			BEGIN IF NEW.queueid = '%s' THEN PERFORM pg_advisory_xact_lock(73021); END IF; RETURN NEW; END $$ LANGUAGE plpgsql''' % PERMIT_QUEUE,
			'DROP TRIGGER IF EXISTS ftests_permit_gate ON queues',
			'CREATE TRIGGER ftests_permit_gate BEFORE INSERT ON queues FOR EACH ROW EXECUTE FUNCTION ftests_permit_gate()')
		try:
			with self.locked('SELECT pg_advisory_xact_lock(73021)'):
				yield 'queues'
		finally:
			self.db.autocommit('DROP TRIGGER IF EXISTS ftests_permit_gate ON queues', 'DROP FUNCTION IF EXISTS ftests_permit_gate()')

	def test_a_recovering_process_killed_at_each_point_of_its_last_step(self):
		'''	The token is lost; the instance that recovers is stopped at one write of its last step and
			killed there, its database sessions ended with it. The recovering instance is the one stopped
			at the gate once the recovery has reached it: before the canonical record, with the canonical
			token unchanged; after it, with the canonical token new. Before the canonical record, and
			after it but before the token is queued, there is no usable token: nothing is sent for longer
			than R. After the token is queued, the token is there: the queue drains with no recovery. In
			every case the permit is gone with the process, nothing recovers without it, the status says
			so, and an administrator's replacement restores the permit
		'''
		chosen = self.drainers(min(3, len(self.nodes)))
		if len(chosen) < 2:
			raise NotDescribed('two draining instances needed')
		self.small_batches(drain=lambda i: i < len(chosen))
		for label, point, token_after in (('before the canonical record', 'token', False),
				('after the canonical record, before the token is queued', 'grant', False),
				('after the token is queued, before the permit is put back', 'permit', True)):
			with self.subTest(label):
				self.restore_pacing(chosen)
				ips = self.addresses(chosen)
				lost = self.canonical()
				recoveries = self.events('recovery')
				self.lose_token()
				keys = self.queue_keys(studies=2, per_series=5, hold=False)
				self.proxy.set('pass')
				with self.recovery_gate(point) as table:
					try:
						# A grant write is also made by an ordinary holder: at the later points the recovery is
						# known by the canonical token it has already written
						reached = (lambda: self.canonical() == lost) if point == 'token' else (lambda: self.canonical() != lost)
						waiting = wait_for(lambda: reached() and self.waiting(table) & set(ips) or None, self.recovery * 3 + 60, 0.2,
							'no recovery reached the point %s' % label)
					except AssertionError as err:
						raise AssertionError('%s; drainers: %r; token queue %r; canonical %r; recoveries %r' % (err,
							self.db.rows("SELECT host(client_addr), state, wait_event_type, left(query, 140) FROM pg_stat_activity "
								"WHERE datname = current_database() AND host(client_addr) = ANY(:a)", a=list(ips)),
							self.token_values(), self.canonical(), self.events('recovery')))
					victim_ip = sorted(waiting)[0]          # read now: a killed container has no address
					stopped = self.db.rows("SELECT left(query, 160) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
						"AND host(client_addr) = :a", a=victim_ip)
					victim = ips[victim_ip]
					victim.container.kill()
					self.addCleanup(lambda n=victim: n.container.state() != 'running' and (n.container.start(), n.wait_up()))
					self.db.autocommit("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE host(client_addr) = '%s'" % victim_ip)
					wait_for(lambda: not self.db.value("SELECT count(*) FROM pg_stat_activity WHERE host(client_addr) = :a", a=victim_ip),
						30, 0.5, 'the killed instance\'s database sessions did not end')
				survivors = [n for n in chosen if n is not victim]
				self.assertFalse(self.status(survivors[0]).get('RecoveryPermit'), 'the permit outlived the killed recovery: %r' % stopped)
				if token_after:
					# The token is in the queue, or with a survivor draining: the queue drains with no
					# recovery and no replacement
					self.assertNotEqual(self.canonical(), lost)
					self.wait_drained(600, node=survivors[0])
					self.assertEqual(self.events('recovery'), recoveries, 'a recovery ran: the queued token was not usable')
				else:
					quiet = time.time()
					time.sleep(self.recovery + 10)
					self.assertEqual(self.starts(quiet), [], 'a batch was sent without a token: something recovered without the permit')
					self.assertEqual([v for v in self.token_values() if v == self.canonical()], [], 'a usable token is queued')
				self.assertFalse(self.status(survivors[0]).get('RecoveryPermit'), 'the permit came back without a replacement')
				r = self.bootstrap(replace=True, node=survivors[0])
				self.assertEqual(r.status_code, 201, r.text[:300])
				self.wait_drained(600, node=survivors[0])
				self.assertTrue(self.status(survivors[0]).get('RecoveryPermit'))
				for k in keys[:3]:
					self.assertFalse(self.object_present(k))
				victim.container.start()
				victim.wait_up()


class QueueAndJobsFaults(QueueBase):
	'''	Both parts on the same instances (orthanc-s3): an old object whose key was queued for removal a
		moment ago, during reconciliation, is a candidate, and neither the reconciliation nor the drain
		reports an error (section 5)
	'''
	PART = 'queued-removal'

	def setUp(self):
		super().setUp()
		self.nodes = [n for n in self.nodes if 'deletion-jobs' in n.parts]
		if not self.nodes:
			raise NotDescribed('no instance runs both queued-removal and deletion-jobs')

	def test_an_object_queued_for_removal_during_reconciliation_is_a_candidate_without_errors(self):
		node = self.nodes[0]
		age = node.config()['Sonador'].get('Storage', {}).get('ReconcileMinimumAgeSeconds', 3600)
		if age > 120:
			raise NotDescribed('ReconcileMinimumAgeSeconds is %s: the case needs 120 s or less' % age)
		study, ids, keys = self.upload(node, per_series=2)
		time.sleep(age + 2)                     # the objects are older than the report's age

		# The boundary: the keys are queued and their objects still stored, the drain is held. Only the
		# drain's requests are held: the provider's removals (the Python SDK) pass
		self.proxy.set('hang POST+/%s?delete&!Boto3' % self.d.store['bucket'])
		node.delete('/studies/' + study)
		wait_for(lambda: self.status(node).get('QueueLength', 0) >= len(keys), 60, 0.5, 'the keys were not queued')
		self.assertEqual({o['State'] for o in self.key_status(keys, node).values()}, {'present'}, 'a queued object is gone before the run')

		r = node.post('/sonador/storage/reconcile', json={})
		self.assertLess(r.status_code, 300, r.text[:300])
		run_id = r.json()['ID']
		run = wait_for(lambda: (lambda j: j if j.get('State') in ('complete', 'finished', 'stopped') else None)(
			node.get('/sonador/storage/reconcile/' + run_id).json()), 300, 2)
		self.assertEqual(run['State'], 'complete', run)
		candidates = {i['Name'] for i in self.read_list(node, run_id, 'candidates')}
		self.assertLessEqual(set(keys), candidates, 'a queued key is not a candidate of the report')
		self.assertEqual({o['State'] for o in self.key_status(keys, node).values()}, {'present'}, 'the drain was not held through the report')

		r = node.post('/sonador/storage/reconcile/%s/remove' % run_id, json={'SingleDatabase': True, 'MinimumAgeSeconds': age})
		self.assertLess(r.status_code, 300, r.text[:300])
		run = wait_for(lambda: (lambda j: j if j.get('State') == 'finished' else None)(node.get('/sonador/storage/reconcile/' + run_id).json()), 300, 2)
		self.assertIsNone(run.get('Error'), run)
		outcomes = run['Removal']['Outcomes']
		self.assertEqual(outcomes['Failed'], 0, run)
		self.assertEqual(outcomes['Pending'], 0, run)
		items = {i['Name']: i for i in self.read_list(node, run_id, 'candidates')}
		self.assertEqual({items[k]['Outcome'] for k in keys} - {'removed', 'absent'}, set(), [items[k] for k in keys])

		# The drain then finds them gone, which is no error either
		self.proxy.set('pass')
		self.wait_drained(node=node)
		status = self.status(node)
		self.assertEqual((status['Failed'], status['Retrying']), (0, 0), status)
		for k in keys:
			self.assertFalse(self.object_present(k))

	def read_list(self, node, run_id, name):
		items, since = [], None
		while True:
			page = node.get('/sonador/storage/reconcile/%s?list=%s&limit=1000%s' % (run_id, name, '&since=' + since if since else '')).json()
			batch = page.get('Items') or []
			items += batch
			if page.get('End'):
				return items
			if not batch:
				raise AssertionError('the %s list of run %s ended without End' % (name, run_id))
			since = batch[-1]['Name']
