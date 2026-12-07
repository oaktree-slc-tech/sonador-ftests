'''	Functional tests for deferred resource deletion (oak-tree/medical-imaging/sonador-ftests#5, section 3;
	oak-tree/medical-imaging/imaging-development-env#106).

	The tests run against a deployment through the Sonador client (oak-tree/medical-imaging/sonador-client#53)
	and stage their own synthetic studies. What the deployment offers decides which cases run:

	*	Deferred deletion is found from the routes: a server without `/sonador/storage` runs the cases for
		a deployment with nothing enabled. `SONADOR_FTESTS_DEFERRED=disabled` states that the routes exist
		but `Sonador.DeferredDelete.Enable` is false.
	*	Queued object removal is found from `/s3/deferred-delete/status` (orthanc-s3 only).

	Optional settings, each enabling the cases that need it:

	*	`SONADOR_FTESTS_MAX_OPEN_JOBS`: the deployment's `MaxOpenJobs`, for the admission limit.
	*	`SONADOR_FTESTS_NONADMIN_APITOKEN`: the API token of a user who is not an administrator attached
		to the imaging server, for the refusal of the administrative routes. It is sent as the
		`api-token` credential of the Orthanc routes.
	*	`SONADOR_FTESTS_INSTANCE_URLS`: the Orthanc URLs of every instance of the imaging server, comma
		separated, to read the server configuration from each.
	*	`SONADOR_FTESTS_SECOND_IMAGING_SERVER`: a second imaging server, for configuration values held per server.
	*	`SONADOR_FTESTS_DICOM_HOST`, `SONADOR_FTESTS_DICOM_PORT` and `SONADOR_FTESTS_DICOM_AET`: the DICOM
		listener of the imaging server, for C-STORE (needs `pynetdicom`).
	*	`SONADOR_FTESTS_PLUGIN_DATABASE_URL`: the plugin's database, to confirm that the cache row and the
		comment row of a removed study are gone (needs SQLAlchemy and a PostgreSQL driver). ACL and worklist
		rows, and the number of statements a cleanup issues, are not checked here.
	*	`SONADOR_FTESTS_RECONCILE_DISPOSABLE` (the imaging server id) with `SONADOR_FTESTS_RECONCILE_S3_ENDPOINT`,
		`_ACCESS_KEY`, `_SECRET_KEY` and `_BUCKET`: reconciliation removes every candidate of its store,
		so it runs only on a store named as disposable (needs `boto3`). The orphans it writes have the
		bare-UUID names of orthanc-s3, and are candidates only where `ReconcileMinimumAgeSeconds` is 0.

	The hold-release case changes the server configuration value for the duration of the test, and
	restores the earlier value or unset state of every server it touched.

	The load (section 4) and fault (section 5) cases control the deployment: they are in
	`tests_deferred_load`, `tests_deferred_faults` and `tests_deferred_queue_faults`, with the harness in
	`deferred_harness`.
'''
import io, json, os, time, uuid, logging, unittest

import requests

from client.errors import ClientOperationError

from sonador.errors import AdmissionLimitError, OpenJobError, CapabilityAbsentError, RunUnfinishedError, \
	ReconcileFinishedWithFailures
from sonador.imaging.orthanc.jobs import DeletionJob, DeletionSubmission, DELETION_JOB_PURGED
from sonador.test import SonadorBaseTestCase

logger = logging.getLogger(__name__)

HOLD_RELEASE_KEY = 'DeferredDelete.TakeoverHoldReleaseSeconds'


def env(name):
	return os.environ.get(name) or None


def synthetic_study(patient_id, series=1, per_series=2):
	'''	DICOM instances of one new study, as bytes
	'''
	from pydicom.dataset import Dataset, FileMetaDataset
	from pydicom.uid import generate_uid, ExplicitVRLittleEndian
	study, files = generate_uid(), []
	for _ in range(series):
		series_uid = generate_uid()
		for i in range(per_series):
			meta = FileMetaDataset()
			meta.MediaStorageSOPClassUID = '1.2.840.10008.5.1.4.1.1.7'
			meta.MediaStorageSOPInstanceUID = generate_uid()
			meta.TransferSyntaxUID = ExplicitVRLittleEndian
			ds = Dataset()
			ds.file_meta = meta
			ds.SOPClassUID, ds.SOPInstanceUID = meta.MediaStorageSOPClassUID, meta.MediaStorageSOPInstanceUID
			ds.PatientID, ds.PatientName = patient_id, 'FTESTS5^' + patient_id
			ds.StudyInstanceUID, ds.SeriesInstanceUID, ds.Modality, ds.InstanceNumber = study, series_uid, 'OT', i + 1
			buf = io.BytesIO()
			try:
				ds.save_as(buf, enforce_file_format=True)
			except TypeError:
				ds.is_little_endian, ds.is_implicit_VR = True, False
				ds.save_as(buf, write_like_original=False)
			files.append(buf.getvalue())
	return files


class DeferredDeletionBase(SonadorBaseTestCase):

	def setUp(self):
		self.iserver = self.getImageServer()
		self.patient = 'FT5-' + uuid.uuid4().hex[:10]
		try:
			self.iserver.storage_status()
			self.capability = env('SONADOR_FTESTS_DEFERRED') or 'enabled'
		except CapabilityAbsentError:
			self.capability = 'absent'

	def needs(self, *capabilities):
		if self.capability not in capabilities:
			self.skipTest('needs deferred deletion %s (this deployment: %s)' % (' or '.join(capabilities), self.capability))

	def needs_env(self, *names):
		missing = [n for n in names if not env(n)]
		if missing:
			self.skipTest('needs %s' % ', '.join(missing))

	# Data

	def post_instance(self, data, check=True):
		r = requests.post(self.iserver.orthanc_apiurl('instances'), data=data, timeout=120,
			headers=self.iserver.orthanc_request_headers(headers={'Content-Type': 'application/dicom'}), verify=self.iserver.verify_ssl())
		if check:
			self.assertTrue(r.ok, 'upload answered %s: %s' % (r.status_code, r.text[:200]))
		return r

	def upload_study(self, series=1, per_series=2):
		files = synthetic_study(self.patient, series=series, per_series=per_series)
		parents = None
		for data in files:
			parents = self.post_instance(data).json()
		study = self.iserver.get_study(parents['ParentStudy'])
		study._files = files
		return study

	def orthanc(self, method, path, **kwargs):
		return requests.request(method, self.iserver.orthanc_apiurl(path), timeout=120,
			headers=self.iserver.orthanc_request_headers(headers=kwargs.pop('headers', None)), verify=self.iserver.verify_ssl(), **kwargs)

	def exists(self, study):
		return self.orthanc('GET', study.resource_url).status_code != 404

	def wait_gone(self, study, timeout=120):
		deadline = time.monotonic() + timeout
		while time.monotonic() < deadline:
			if not self.exists(study):
				return
			time.sleep(1)
		self.fail('%s is still present' % study.resource_url)

	def listed(self, patient=None):
		'''	Studies of the patient in the study list (the Sonador DICOMweb route)
		'''
		r = self.orthanc('GET', posixpath_join(self.iserver.dicomweb_root, 'studies'), params={'PatientID': patient or self.patient})
		if r.status_code == 204 or not r.text.strip():
			return []
		self.assertEqual(r.status_code, 200, r.text[:200])
		return r.json()

	def wait_listed(self, timeout=120):
		'''	The study list is filled from the cache once the upload has settled
		'''
		deadline = time.monotonic() + timeout
		while time.monotonic() < deadline:
			found = self.listed()
			if found:
				return found
			time.sleep(1)
		self.fail('the study of %s did not reach the study list' % self.patient)

	def defer(self, study):
		job = study.delete(asynchronous=True)
		self.assertIsInstance(job, DeletionJob)
		return job


def posixpath_join(*parts):
	return '/'.join(p.strip('/') for p in parts if p)


class RestoredSetting(object):
	'''	Records a server configuration value before a test writes it, and restores it afterwards: the
		earlier value when it was set, otherwise the unset state (F1). `read()` returns the setting's
		JSON; `write(value)` sets a value, or resets it with None.
	'''
	def __init__(self, read, write):
		self.read, self.write = read, write
		self.before = None

	def __enter__(self):
		self.before = self.read()
		return self

	def __exit__(self, *exc):
		self.write(self.before['Value'] if self.before.get('IsSet') else None)
		return False


def object_present(s3, bucket, key):
	'''	True when the store has the object, False only on a definite not-found answer. Any other error
		is raised: a refused or failed lookup is not evidence of absence (F3).
	'''
	from botocore.exceptions import ClientError
	try:
		s3.head_object(Bucket=bucket, Key=key)
		return True
	except ClientError as err:
		code = str((err.response or {}).get('Error', {}).get('Code', ''))
		status = (err.response or {}).get('ResponseMetadata', {}).get('HTTPStatusCode')
		if code in ('404', 'NoSuchKey', 'NotFound') or status == 404:
			return False
		raise


def keys_drained(requested, answered):
	'''	True when every requested key is answered, exactly once, as `absent`. False while any is still
		queued or retrying. An empty request, a partial answer, an unexpected key, or a key `failed` or
		`unknown` raises (F4).
	'''
	requested = list(requested)
	if not requested:
		raise AssertionError('no keys were requested')
	states = {}
	for item in answered:
		if item['Key'] in states:
			raise AssertionError('key %s answered twice' % item['Key'])
		states[item['Key']] = item.get('State')
	if set(states) != set(requested):
		raise AssertionError('the answer does not cover exactly the requested keys: missing %s, unexpected %s'
			% (sorted(set(requested) - set(states)), sorted(set(states) - set(requested))))
	bad = {k: v for k, v in states.items() if v in ('failed', 'unknown')}
	if bad:
		raise AssertionError('keys that will not drain: %s' % bad)
	return all(v == 'absent' for v in states.values())


CSTORE_REFUSED = 0xA700


def bulk_asynchronous(resources):
	'''	The body of an asynchronous bulk delete: the form a deferred bulk request takes
	'''
	return {'Resources': list(resources), 'Asynchronous': True}


def delete_answers(call):
	'''	The answers of the delete routes for one sequence of requests: a study of a patient that keeps
		another, with and without the asynchronous preference, a patient's last study, and an asynchronous bulk delete.
		Identifiers are replaced by their roles, so that two servers' answers can be compared.

		@input call: call(method, path, **requests_kwargs) -> requests.Response against one Orthanc
		@returns [(step, status, Preference-Applied, body)]
	'''
	roles = {}

	def upload(patient, role):
		parents = None
		for data in synthetic_study(patient):
			r = call('POST', 'instances', data=data, headers={'Content-Type': 'application/dicom'})
			r.raise_for_status()
			parents = r.json()
		roles[parents['ParentStudy']] = '<%s study>' % role
		roles.setdefault(parents['ParentPatient'], '<%s patient>' % role)
		return parents['ParentStudy']

	def answer(step, r):
		text = r.text
		for value, role in roles.items():
			text = text.replace(value, role)
		try:
			body = json.loads(text) if text.strip() else ''
		except ValueError:
			body = text.strip()
		return (step, r.status_code, r.headers.get('Preference-Applied'), body)

	kept, last = 'FT5-KEPT-' + uuid.uuid4().hex[:8], 'FT5-LAST-' + uuid.uuid4().hex[:8]
	upload(kept, 'kept')
	out = []
	for step, headers in (('delete', {}), ('delete, respond-async', {'Prefer': 'respond-async'})):
		study = upload(kept, 'deleted')
		out.append(answer(step, call('DELETE', 'studies/' + study, headers=headers)))
	study = upload(last, 'last')
	out.append(answer('delete of a last study', call('DELETE', 'studies/' + study)))
	pair = [upload('FT5-BULK-' + uuid.uuid4().hex[:8], 'bulk%d' % i) for i in range(2)]
	# The asynchronous form of the bulk route is the body field, not the Prefer header (S-9)
	out.append(answer('bulk delete, asynchronous', call('POST', 'tools/bulk-delete', json=bulk_asynchronous(pair))))
	keeper = [s for s, role in roles.items() if role == '<kept study>'][0]
	call('DELETE', 'studies/' + keeper)
	return out


def new_instance(ds):
	'''	A copy of `ds` with new SOP Instance UIDs: another instance of the same series
	'''
	import copy
	from pydicom.uid import generate_uid
	out = copy.deepcopy(ds)
	out.SOPInstanceUID = out.file_meta.MediaStorageSOPInstanceUID = generate_uid()
	return out


def cstore_refused(status):
	'''	The status of a C-STORE response is the refusal the server gives for a resource being removed
		(0xA700). A missing or other status raises (F6).
	'''
	if status is None:
		raise AssertionError('no C-STORE response status')
	if int(status) != CSTORE_REFUSED:
		raise AssertionError('C-STORE status 0x%04X is not the refusal 0x%04X' % (int(status), CSTORE_REFUSED))
	return True


def stow_refused(http_status, body, sop_uid):
	'''	A STOW-RS answer refuses the instance `sop_uid`: an HTTP error (the guard path), or a success whose
		FailedSOPSequence (0008,1198) names the instance and whose ReferencedSOPSequence (0008,1199) does
		not. Anything else, including an empty or unrelated failure list, raises (F6).
	'''
	if http_status >= 400:
		return True
	try:
		doc = json.loads(body) if isinstance(body, (str, bytes)) else body
	except ValueError:
		raise AssertionError('the STOW-RS answer is not JSON: %r' % (body[:200] if body else body))
	if isinstance(doc, list):
		doc = doc[0] if doc else {}

	def uids(tag):
		items = ((doc or {}).get(tag) or {}).get('Value') or []
		return {((i.get('00081155') or {}).get('Value') or [None])[0] for i in items if isinstance(i, dict)}

	if sop_uid in uids('00081199'):
		raise AssertionError('the STOW-RS answer reports %s as stored' % sop_uid)
	if sop_uid not in uids('00081198'):
		raise AssertionError('the STOW-RS answer does not report %s as failed' % sop_uid)
	return True


def rows_removed(exists, count, related, key, before):
	'''	Cleanup evidence for one removed resource (F2). Every table must exist, and `before` must show at
		least one row in each before the removal; returns the tables that still hold rows.

		@input exists (callable): table -> bool
		@input count (callable): (table, column, key) -> int
		@input before (dict): table -> count read before the removal
	'''
	missing = [t for t, _ in related if not exists(t)]
	if missing:
		raise AssertionError('tables not in this database: %s' % ', '.join(missing))
	empty = [t for t, _ in related if not before.get(t)]
	if empty:
		raise AssertionError('no fixture row before the removal in: %s' % ', '.join(empty))
	return {t: n for t, n in ((t, count(t, c, key)) for t, c in related) if n}


class DeferredDeletionFunctionTests(DeferredDeletionBase):
	'''	Section 3: requests, jobs, refusals and access
	'''

	# With deferred deletion disabled or absent

	def test_with_both_parts_disabled_the_delete_routes_answer_as_before(self):
		self.needs('absent', 'disabled')
		for asynchronous in (False, True):
			study = self.upload_study()
			r = study.delete(asynchronous=asynchronous)
			self.assertIsInstance(r, requests.Response)
			self.assertEqual(r.status_code, 200)
			self.assertNotIn('Preference-Applied', r.headers)
			self.assertFalse(self.exists(study))
		studies = [self.upload_study() for _ in range(2)]
		r = self.iserver.bulk_delete([s.pk for s in studies], asynchronous=True)
		self.assertIsInstance(r, requests.Response)
		self.assertEqual(r.status_code, 200)
		for s in studies:
			self.assertFalse(self.exists(s))

		# The answers themselves, against the release before deferred deletion
		with self.subTest('answers equal to the baseline release'):
			self.needs_env('SONADOR_FTESTS_BASELINE_URL')
			here = delete_answers(lambda m, path, **kw: self.orthanc(m, path, **kw))
			baseline_url = env('SONADOR_FTESTS_BASELINE_URL').rstrip('/') + '/'
			headers = self.iserver.orthanc_request_headers()
			there = delete_answers(lambda m, path, **kw: requests.request(m, baseline_url + path, timeout=120,
				headers=dict(headers, **kw.pop('headers', {})), verify=self.iserver.verify_ssl(), **kw))
			self.assertEqual(here, there)

	# Deferred delete

	def test_both_request_forms_answer_202_and_without_the_preference_200(self):
		self.needs('enabled')
		study = self.upload_study()
		r = self.orthanc('DELETE', study.resource_url, headers={'Prefer': 'respond-async'})
		self.assertEqual(r.status_code, 202, r.text[:200])
		self.assertEqual(r.headers.get('Preference-Applied'), 'respond-async')
		self.assertTrue(r.headers.get('Location', '').endswith(r.json()['ID']))
		bulk = self.upload_study()
		r = self.orthanc('POST', 'tools/bulk-delete', json={'Resources': [bulk.pk], 'Asynchronous': True})
		self.assertEqual(r.status_code, 202, r.text[:200])
		self.assertIn('/sonador/deletion-submissions/', r.json()['Path'])
		plain = self.upload_study()
		r = self.orthanc('DELETE', plain.resource_url)
		self.assertEqual(r.status_code, 200)
		self.assertNotIn('Preference-Applied', r.headers)
		plain_bulk = self.upload_study()
		r = self.orthanc('POST', 'tools/bulk-delete', json={'Resources': [plain_bulk.pk]})
		self.assertEqual(r.status_code, 200)
		self.assertFalse(self.exists(plain) or self.exists(plain_bulk))
		for s in (study, bulk):
			self.wait_gone(s)

	def test_a_deferred_study_leaves_the_study_list_and_is_purged(self):
		self.needs('enabled')
		study = self.upload_study(series=2, per_series=3)
		self.assertEqual(len(self.wait_listed()), 1)
		job = self.defer(study)
		self.assertEqual(self.listed(), [])                                      # the next request
		self.assertEqual(study.delete(asynchronous=True).pk, job.pk)            # a repeated request: the same job
		job.wait(timeout=600, interval=1)
		self.assertEqual(job.status, DELETION_JOB_PURGED)
		self.assertEqual((job.instances_remaining, job.objects_pending, job.objects_failed), (0, 0, 0))
		self.assertFalse(self.exists(study))

	def test_a_bulk_submission_closes_when_its_jobs_are_purged(self):
		self.needs('enabled')
		studies = [self.upload_study() for _ in range(2)]
		sub = self.iserver.bulk_delete([s.pk for s in studies], asynchronous=True)
		self.assertIsInstance(sub, DeletionSubmission)
		self.assertEqual(sub.wait(timeout=600, interval=1).outcome, DELETION_JOB_PURGED)
		for s in studies:
			self.assertFalse(self.exists(s))

	def test_at_the_admission_limit_a_deferred_request_is_refused_and_removes_nothing(self):
		self.needs('enabled')
		self.needs_env('SONADOR_FTESTS_MAX_OPEN_JOBS')
		studies = [self.upload_study(per_series=1) for _ in range(int(env('SONADOR_FTESTS_MAX_OPEN_JOBS')) + 1)]
		with self.assertRaises(AdmissionLimitError) as ctx:
			self.iserver.bulk_delete([s.pk for s in studies], asynchronous=True)
		self.assertEqual(ctx.exception.http_code, 503)
		self.assertTrue(ctx.exception.retry_after)
		for s in studies:
			self.assertTrue(self.exists(s))
			s.delete()

	# While a job is open

	def open_job(self):
		'''	A study whose deletion job is held open (paused once its worker holds it)
		'''
		study = self.upload_study(series=3, per_series=10)
		job = self.defer(study)
		deadline = time.monotonic() + 120
		while True:
			try:
				job.pause()
				break
			except ClientOperationError:
				if time.monotonic() > deadline or job.refresh().closed:
					self.skipTest('the job could not be paused before it finished')
				time.sleep(0.2)
		return study, job

	def test_an_instance_for_a_resource_with_an_open_job_is_refused_and_accepted_after_purge(self):
		self.needs('enabled')
		study, job = self.open_job()
		extra = synthetic_study(self.patient)[0]
		# Same study: rewrite the StudyInstanceUID of a new instance to the open study's
		import pydicom
		ds = pydicom.dcmread(io.BytesIO(extra))
		ds.StudyInstanceUID = pydicom.dcmread(io.BytesIO(study._files[0])).StudyInstanceUID
		buf = io.BytesIO()
		ds.save_as(buf)
		data = buf.getvalue()

		r = self.post_instance(data, check=False)
		self.assertFalse(r.ok, 'REST upload accepted while the job is open')
		stow = requests.post(self.iserver.orthanc_apiurl(posixpath_join(self.iserver.dicomweb_root, 'studies')),
			data=b'--BOUNDARY\r\nContent-Type: application/dicom\r\n\r\n' + data + b'\r\n--BOUNDARY--\r\n', timeout=300,
			headers=self.iserver.orthanc_request_headers(headers={'Content-Type': 'multipart/related; type="application/dicom"; boundary=BOUNDARY',
				'Accept': 'application/dicom+json'}), verify=self.iserver.verify_ssl())
		self.assertTrue(stow_refused(stow.status_code, stow.text, ds.SOPInstanceUID))
		with self.subTest('C-STORE while the job is open'):
			self.needs_listener()
			self.assertTrue(cstore_refused(self.c_store(ds)))

		job.resume()
		job.wait(timeout=600, interval=1)
		self.assertEqual(job.status, DELETION_JOB_PURGED)

		# After purge each protocol stores an instance of its own, so that one write cannot stand in for another
		r = self.post_instance(data)
		self.assertTrue(r.ok)
		self.assertTrue(self.stored(ds.SOPInstanceUID), 'the REST upload after purge was not stored')
		self.addCleanup(lambda: self.orthanc('DELETE', 'studies/%s' % r.json()['ParentStudy']))
		stow_ds = new_instance(ds)
		stow = self.stow(stow_ds)
		self.assertEqual(stow.status_code, 200, stow.text[:300])
		self.assertTrue(self.stored(stow_ds.SOPInstanceUID), 'the STOW-RS upload after purge was not stored')
		with self.subTest('C-STORE after purge'):
			self.needs_listener()
			store_ds = new_instance(ds)
			self.assertEqual(self.c_store(store_ds), 0x0000, 'the C-STORE after purge was not accepted')
			self.assertTrue(self.stored(store_ds.SOPInstanceUID), 'the C-STORE after purge was not stored')

	def stow(self, ds):
		buf = io.BytesIO()
		ds.save_as(buf)
		return requests.post(self.iserver.orthanc_apiurl(posixpath_join(self.iserver.dicomweb_root, 'studies')),
			data=b'--BOUNDARY\r\nContent-Type: application/dicom\r\n\r\n' + buf.getvalue() + b'\r\n--BOUNDARY--\r\n', timeout=300,
			headers=self.iserver.orthanc_request_headers(headers={'Content-Type': 'multipart/related; type="application/dicom"; boundary=BOUNDARY',
				'Accept': 'application/dicom+json'}), verify=self.iserver.verify_ssl())

	def stored(self, sop_uid):
		'''	True when the index holds an instance with this SOP Instance UID
		'''
		r = self.orthanc('POST', 'tools/lookup', data=sop_uid)
		r.raise_for_status()
		return any(m.get('Type') == 'Instance' for m in r.json())

	def needs_listener(self):
		'''	Skips the C-STORE subtest, visibly, when the DICOM listener is not described
		'''
		self.needs_env('SONADOR_FTESTS_DICOM_HOST', 'SONADOR_FTESTS_DICOM_PORT')

	def c_store(self, ds):
		try:
			from pynetdicom import AE
		except ImportError:
			self.skipTest('needs pynetdicom for C-STORE')
		ae = AE(ae_title='FTESTS5')
		ae.add_requested_context(ds.SOPClassUID, ds.file_meta.TransferSyntaxUID)
		assoc = ae.associate(env('SONADOR_FTESTS_DICOM_HOST'), int(env('SONADOR_FTESTS_DICOM_PORT')), ae_title=env('SONADOR_FTESTS_DICOM_AET') or 'ORTHANC')
		self.assertTrue(assoc.is_established)
		try:
			status = assoc.send_c_store(ds)
			return getattr(status, 'Status', None) if status else None
		finally:
			assoc.release()

	def test_a_synchronous_delete_a_reconstruct_and_a_synchronous_bulk_delete_are_refused(self):
		self.needs('enabled')
		study, job = self.open_job()
		with self.assertRaises(OpenJobError) as ctx:
			study.delete()
		self.assertEqual(ctx.exception.job_id, job.pk)
		r = self.orthanc('POST', posixpath_join(study.resource_url, 'reconstruct'), json={})
		self.assertEqual(r.status_code, 409, r.text[:200])
		self.assertEqual(r.json().get('Reason'), 'open-job')
		with self.assertRaises(OpenJobError):
			self.iserver.bulk_delete([study.pk])
		job.resume()
		self.assertEqual(job.wait(timeout=600, interval=1).status, DELETION_JOB_PURGED)

	# Server configuration and access

	def configuration(self, base_url=None, iserver=None):
		iserver = iserver or self.iserver
		url = (base_url.rstrip('/') + '/sonador/configuration/' + HOLD_RELEASE_KEY) if base_url else \
			iserver.orthanc_apiurl('sonador/configuration/' + HOLD_RELEASE_KEY)
		r = requests.get(url, headers=iserver.orthanc_request_headers(), verify=iserver.verify_ssl(), timeout=60)
		self.assertEqual(r.status_code, 200, r.text[:200])
		return r.json()

	def set_configuration(self, iserver, value):
		url = iserver.orthanc_apiurl('sonador/configuration/' + HOLD_RELEASE_KEY)
		kw = {'headers': iserver.orthanc_request_headers(), 'verify': iserver.verify_ssl(), 'timeout': 60}
		r = requests.put(url, json={'Value': value}, **kw) if value is not None else requests.delete(url, **kw)
		self.assertEqual(r.status_code, 200, r.text[:200])
		return r.json()

	def restored(self, iserver):
		return RestoredSetting(lambda: self.configuration(iserver=iserver), lambda v: self.set_configuration(iserver, v))

	def test_the_hold_release_time_is_read_by_every_instance_and_held_per_server(self):
		self.needs('enabled', 'disabled')
		with self.restored(self.iserver):
			self.set_configuration(self.iserver, 7200)
			for url in (env('SONADOR_FTESTS_INSTANCE_URLS') or '').split(','):
				if url.strip():
					self.assertEqual(self.configuration(url.strip())['Value'], 7200, url)
			self.assertEqual(self.configuration()['Value'], 7200)
			if env('SONADOR_FTESTS_SECOND_IMAGING_SERVER'):
				other = self.getImageServer(iserverid=env('SONADOR_FTESTS_SECOND_IMAGING_SERVER'))
				with self.restored(other):
					self.set_configuration(other, 10800)
					self.assertEqual(self.configuration(iserver=other)['Value'], 10800)
					self.assertEqual(self.configuration()['Value'], 7200)

	def test_the_administrative_routes_refuse_other_users(self):
		self.needs('enabled', 'disabled')
		self.needs_env('SONADOR_FTESTS_NONADMIN_APITOKEN')
		study = self.upload_study()
		# The user may not even read the imaging server's record: its credential is sent to the routes directly
		headers = dict(self.iserver.orthanc_request_headers(), Authorization='api-token %s' % env('SONADOR_FTESTS_NONADMIN_APITOKEN'))
		routes = (('GET', 'sonador/deletions'), ('GET', 'sonador/deletions/guard'), ('GET', 'sonador/configuration'),
			('PUT', 'sonador/configuration/' + HOLD_RELEASE_KEY), ('GET', 'sonador/storage'),
			('POST', 'sonador/storage/reconcile'), ('POST', 'sonador/deletions/guard/disable'))
		for method, path in routes:
			r = requests.request(method, self.iserver.orthanc_apiurl(path), json={'Value': 3600} if method == 'PUT' else {},
				headers=headers, verify=self.iserver.verify_ssl(), timeout=60)
			self.assertIn(r.status_code, (401, 403), '%s %s answered %s' % (method, path, r.status_code))
		self.assertTrue(self.exists(study))
		study.delete()


class QueuedRemovalFunctionTests(DeferredDeletionBase):
	'''	Section 3, queued object removal (orthanc-s3 only): the keys of a deleted study drain. Whether the
		delete returns without waiting for storage is not asserted here.
	'''
	def setUp(self):
		super().setUp()
		try:
			status = self.iserver.s3_deferred_delete_status()
		except CapabilityAbsentError:
			self.skipTest('queued object removal is not offered by this imaging server')
		self.status = status

	def test_the_queued_keys_of_a_deleted_study_drain(self):
		study = self.upload_study(per_series=3)
		uuids = [self.orthanc('GET', 'instances/%s/attachments/dicom/info' % i).json()['Uuid'] for i in
			[x['ID'] for x in self.orthanc('GET', posixpath_join(study.resource_url, 'instances')).json()]]
		self.assertEqual(len(uuids), 3)
		self.assertEqual(study.delete().status_code, 200)
		deadline = time.monotonic() + 300
		while time.monotonic() < deadline:
			if keys_drained(uuids, self.iserver.s3_deferred_delete_key_status(uuids)):
				return
			time.sleep(2)
		self.fail('the queued keys did not drain within 300 s')


class StorageDatabaseChecks(DeferredDeletionBase):
	'''	Rows tied to a removed study are removed with it (needs the plugin's database). The study is
		removed synchronously; a deferred job's cleanup is checked by the job reaching `purged`.
	'''
	RELATED = (('sonador_cache_study', 'uid'), ('sonador_study_comment', 'study_id'))

	def test_the_rows_of_a_removed_study_are_removed(self):
		self.needs_env('SONADOR_FTESTS_PLUGIN_DATABASE_URL')
		from sqlalchemy import create_engine, text
		engine = create_engine(env('SONADOR_FTESTS_PLUGIN_DATABASE_URL'))

		def exists(table):
			with engine.connect() as conn:
				return bool(conn.execute(text('SELECT to_regclass(:t)'), {'t': table}).scalar())

		def count(table, column, key):
			with engine.connect() as conn:
				return conn.execute(text('SELECT count(*) FROM %s WHERE %s = :k' % (table, column)), {'k': key}).scalar()

		try:
			study = self.upload_study()
			study.create_comment('ftests-5 comment')
			deadline = time.monotonic() + 120                                   # the cache row is written once the study settles
			while not all(count(t, c, study.pk) for t, c in self.RELATED if exists(t)) and time.monotonic() < deadline:
				time.sleep(1)
			before = {t: count(t, c, study.pk) if exists(t) else 0 for t, c in self.RELATED}
			study.delete()
			deadline = time.monotonic() + 120
			while True:
				left = rows_removed(exists, count, self.RELATED, study.pk, before)
				if not left or time.monotonic() > deadline:
					break
				time.sleep(1)
			self.assertEqual(left, {})
		finally:
			engine.dispose()


class ReconciliationFunctionTests(DeferredDeletionBase):
	'''	Section 3, reconciliation, on a disposable store only: removal acts on every candidate of the store
	'''
	S3 = ('SONADOR_FTESTS_RECONCILE_S3_ENDPOINT', 'SONADOR_FTESTS_RECONCILE_S3_ACCESS_KEY',
		'SONADOR_FTESTS_RECONCILE_S3_SECRET_KEY', 'SONADOR_FTESTS_RECONCILE_S3_BUCKET')

	def setUp(self):
		target = env('SONADOR_FTESTS_RECONCILE_DISPOSABLE')
		if not target or target != env('SONADOR_IMAGING_SERVER') or not all(env(k) for k in self.S3):
			self.skipTest('needs a disposable store: SONADOR_FTESTS_RECONCILE_DISPOSABLE naming the imaging server, and its S3 settings')
		super().setUp()
		self.needs('enabled', 'disabled')
		import boto3
		self.bucket = env('SONADOR_FTESTS_RECONCILE_S3_BUCKET')
		self.s3 = boto3.client('s3', endpoint_url=env('SONADOR_FTESTS_RECONCILE_S3_ENDPOINT'), region_name='us-east-1',
			aws_access_key_id=env('SONADOR_FTESTS_RECONCILE_S3_ACCESS_KEY'), aws_secret_access_key=env('SONADOR_FTESTS_RECONCILE_S3_SECRET_KEY'))

	def present(self, key):
		return object_present(self.s3, self.bucket, key)

	def test_reconciliation_reports_known_orphans_and_keeps_an_object_uploaded_after_the_report(self):
		orphans = sorted(str(uuid.uuid4()) for _ in range(3))
		for key in orphans:
			self.s3.put_object(Bucket=self.bucket, Key=key, Body=b'ftests-5 orphan')
		study = self.upload_study()
		held = self.orthanc('GET', 'instances/%s/attachments/dicom/info' % self.orthanc('GET', posixpath_join(study.resource_url, 'instances')).json()[0]['ID']).json()['Uuid']
		run = self.iserver.reconcile_storage()
		run.follow(timeout=600, interval=1)
		candidates = {i['Name'] for i in run.read_list('candidates')}
		self.assertTrue(set(orphans) <= candidates)
		self.assertNotIn(held, candidates)                                       # the index holds it
		# Uploaded after the report: a new study whose object exists only now
		late = self.upload_study()
		late_uuid = self.orthanc('GET', 'instances/%s/attachments/dicom/info' % self.orthanc('GET', posixpath_join(late.resource_url, 'instances')).json()[0]['ID']).json()['Uuid']
		try:
			run.remove(single_database=True).follow(timeout=600, interval=1)
		except ReconcileFinishedWithFailures:
			pass
		self.assertEqual([self.present(k) for k in orphans], [False] * 3)
		self.assertTrue(self.present(late_uuid))
		self.assertTrue(self.present(held))
		for s in (study, late):
			s.delete()



class EvidenceHelperTests(unittest.TestCase):
	'''	The helpers that decide what counts as evidence, with synthetic boundaries. No server is needed.
	'''
	def test_a_setting_is_restored_to_its_earlier_value_or_unset_state_even_after_a_failure(self):
		for before in ({'Value': 14400, 'IsSet': True}, {'Value': 86400, 'IsSet': False}):
			writes = []
			with self.assertRaises(RuntimeError):
				with RestoredSetting(lambda: dict(before), writes.append):
					writes.append(7200)
					raise RuntimeError('failure after the write')
			self.assertEqual(writes, [7200, 14400 if before['IsSet'] else None])

	def test_only_a_definite_not_found_is_absence(self):
		try:
			from botocore.exceptions import ClientError, EndpointConnectionError
		except ImportError:
			self.skipTest('needs botocore, the optional dependency of the reconciliation case')

		class S3(object):
			def __init__(self, error):
				self.error = error

			def head_object(self, **kw):
				if self.error:
					raise self.error

		self.assertTrue(object_present(S3(None), 'b', 'k'))
		self.assertFalse(object_present(S3(ClientError({'Error': {'Code': '404'}, 'ResponseMetadata': {'HTTPStatusCode': 404}}, 'HeadObject')), 'b', 'k'))
		with self.assertRaises(ClientError):
			object_present(S3(ClientError({'Error': {'Code': 'AccessDenied'}, 'ResponseMetadata': {'HTTPStatusCode': 403}}, 'HeadObject')), 'b', 'k')
		with self.assertRaises(EndpointConnectionError):
			object_present(S3(EndpointConnectionError(endpoint_url='http://store')), 'b', 'k')

	def test_keys_drain_only_with_an_absent_answer_for_every_requested_key(self):
		absent = lambda *ks: [{'Key': k, 'State': 'absent'} for k in ks]
		self.assertTrue(keys_drained(['a', 'b'], absent('a', 'b')))
		self.assertFalse(keys_drained(['a', 'b'], absent('a') + [{'Key': 'b', 'State': 'retrying'}]))
		for requested, answered in (([], []), (['a', 'b'], absent('a')), (['a'], []), (['a'], absent('a', 'z')),
				(['a'], absent('a', 'a')), (['a'], [{'Key': 'a', 'State': 'unknown', 'Reason': 'bucket-unreachable'}]),
				(['a'], [{'Key': 'a', 'State': 'failed'}])):
			with self.assertRaises(AssertionError, msg=(requested, answered)):
				keys_drained(requested, answered)

	def test_cleanup_needs_the_tables_and_fixture_rows_before_it_can_pass(self):
		related = (('cache', 'uid'), ('comment', 'study_id'))
		rows = {'cache': 0, 'comment': 0}
		count = lambda t, c, k: rows[t]
		self.assertEqual(rows_removed(lambda t: True, count, related, 's', {'cache': 1, 'comment': 1}), {})
		self.assertEqual(rows_removed(lambda t: True, lambda t, c, k: 1 if t == 'cache' else 0, related, 's',
			{'cache': 1, 'comment': 1}), {'cache': 1})
		with self.assertRaises(AssertionError):                                   # a table missing (another database)
			rows_removed(lambda t: t != 'comment', count, related, 's', {'cache': 1, 'comment': 1})
		with self.assertRaises(AssertionError):                                   # no fixture row before the removal
			rows_removed(lambda t: True, count, related, 's', {'cache': 1, 'comment': 0})

	def test_the_baseline_comparison_sends_each_request_in_its_contracted_form(self):
		class Answer(object):
			def __init__(self, status=200, body=None):
				self.status_code, self.headers = status, {}
				self.text = json.dumps(body) if body is not None else ''

			def json(self):
				return json.loads(self.text)

			def raise_for_status(self):
				pass

		sent, count = [], [0]

		def call(method, path, **kw):
			sent.append((method, path, kw))
			if method == 'POST' and path == 'instances':
				count[0] += 1
				return Answer(body={'ParentStudy': 'study-%d' % count[0], 'ParentPatient': 'patient-%d' % count[0]})
			return Answer(body={})

		try:
			delete_answers(call)
		except ImportError as err:
			self.skipTest('the synthetic study needs %s' % err)
		bulk = [kw for m, path, kw in sent if path == 'tools/bulk-delete']
		self.assertEqual(len(bulk), 1, sent)
		self.assertEqual(bulk[0]['json'].get('Asynchronous'), True, 'the bulk delete was not sent in its asynchronous form')
		self.assertEqual(len(bulk[0]['json']['Resources']), 2)
		deletes = [kw.get('headers', {}) for m, path, kw in sent if m == 'DELETE' and path.startswith('studies/')]
		self.assertIn({'Prefer': 'respond-async'}, deletes, 'the single delete was not also sent with the asynchronous preference')
		self.assertIn({}, deletes)

	def test_only_the_refusal_status_counts_as_a_refused_c_store(self):
		self.assertTrue(cstore_refused(0xA700))
		for status in (None, 0x0000, 0xB000, 0xC000):
			with self.assertRaises(AssertionError, msg=status):
				cstore_refused(status)

	def test_a_stow_answer_must_name_the_instance_as_failed(self):
		uid = '1.2.3.4'
		item = lambda u: {'00081155': {'vr': 'UI', 'Value': [u]}}
		failed = {'00081198': {'vr': 'SQ', 'Value': [item(uid)]}}
		self.assertTrue(stow_refused(503, '', uid))                                     # the guard path
		self.assertTrue(stow_refused(200, json.dumps(failed), uid))
		self.assertTrue(stow_refused(200, json.dumps([failed]), uid))
		for body in ('', 'not json', json.dumps({}), json.dumps({'00081198': {'vr': 'SQ', 'Value': []}}),
				json.dumps({'00081198': {'vr': 'SQ', 'Value': [item('9.9.9')]}}),
				json.dumps(dict(failed, **{'00081199': {'vr': 'SQ', 'Value': [item(uid)]}}))):
			with self.assertRaises(AssertionError, msg=body):
				stow_refused(200, body, uid)
