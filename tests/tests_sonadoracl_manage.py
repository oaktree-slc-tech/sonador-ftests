import datetime, logging
from time import sleep

from client.errors import ClientOperationError

from sonador.apisettings import DCMHEADER_SERIES_INSTANCE_UID, DCMHEADER_STUDY_INSTANCE_UID

from sonador.test.acl import AclBaseTestCase, \
	TESTGROUP01, TESTGROUP02, \
	TESTUSER01, TESTUSER02

from cli import acl as aclapi
from cli.acl import NihCxrAclTestData as AclTestData

logger = logging.getLogger(__name__)


# Full local-ACL payload (Orthanc/PascalCase keys). Existing suite convention (see
# tests_sonadoracl_local_view.py) passes the full six-key payload uniformly, including
# CommentEdit/CommentView on patient-level grants even though UserPatientAuth/GroupPatientAuth
# have no comment columns -- the validation form tolerates the extra keys.
def _local_policy(view=False, modify=False, remove=False, comment_edit=False, comment_view=False, acl=False):
	return {
		'View': view, 'Modify': modify, 'Remove': remove,
		'CommentEdit': comment_edit, 'CommentView': comment_view, 'ACL': acl,
	}


class SonadorAclPermissionTests(AclBaseTestCase):
	'''	Functional tests for the Sonador/Orthanc `acl` permission: covers the 7 primary
		(Global TC1-4, Local TC1-3) and 4 negative/regression test cases specified in
		oak-tree/medical-imaging/sonador#73.

		Server-side precursor: an enforcement fix is required in `sonador`
		(`lib/orthancapi/auth/acl.py::ResourceAuthorization.resource_perm()` currently has
		no branch returning `self.acl`; ACL-management requests fall through to view/modify/
		remove) and possibly a companion in `orthanc-sonador` (ancestor-traversal signal for
		exploded `/…/acl/…` requests). These tests are specified to FAIL against current
		master and are drafted ahead of that fix landing -- see #73 note #note_32748 for the
		corrected technical findings (note #note_32709 conflated the ACL policy-management
		routes with the separate, unrelated `resource-acl` permission-lookup endpoint).

		Design decision pinned by these tests (#73 note #note_32715): `acl` does **not**
		imply `view` -- a principal may manage access to a resource without being able to
		retrieve its data (Negative TC4).

		Actors (per #note_32709's test-implementation notes), provisioned together by
		`setupAclActors`/`setupAclScenario`:
		* Creator -- the account whose `acl` permission is under test: TESTUSER01/TESTGROUP01.
		* Beneficiary -- receives the policies the creator creates: TESTUSER02/TESTGROUP02,
			with no grants of its own, so a successful view by the beneficiary proves the
			created policy (not some other grant) is what authorized it.

		Fixture: `deployAclFixture` stages one patient with study A (two sibling series,
		A1/A2) by default -- enough for the series-vs-study-vs-patient and
		series-vs-sibling-series boundaries most test cases need. The two cases that
		specifically assert a patient/study-scoped policy's reach against a *sibling
		study* (testacl_global_scoped_patient, testacl_global_scoped_study) opt into a
		second study B (one series, B1) via `two_studies=True`:
		* patient scope -> authorizes study A, study B, and all three series
		* study A scope -> authorizes A1/A2, but not sibling study B (or its series)
		* series A1 scope -> authorizes ONLY A1, not parent study A or sibling A2

		The policy-creation call under test always runs through the CREATOR's limited
		session, per #note_32709 ("existing suites always create ACLs as admin; here the
		creation itself is the operation being authorized").
	'''

	def tearDown(self):
		self.tearDownAcl()

	# -----------------------------------------------------------------
	# Actor / fixture setup
	# -----------------------------------------------------------------

	def setupAclActors(self, **kwargs):
		'''	Provision the creator and beneficiary actors used throughout this suite, and
			grant the beneficiary group a baseline blank global policy -- any group
			referenced in a local ACL grant must have at least one global policy (even an
			all-false one) associating it with the server, independent of whatever resource
			permissions the creator's policy under test carries.

			@returns iserver, testgroup01, testuser01, testgroup02, testuser02
		'''
		iserver, testgroup01, testuser01 = self.setupTestAuth(
			testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)
		iserver, testgroup02, testuser02 = self.setupTestAuth(
			testuser_config=TESTUSER02, testgroup_name=TESTGROUP02, **kwargs)

		iserver.admin_create_acl(testgroup02, {'resource': '*', 'duration': 1})

		return iserver, testgroup01, testuser01, testgroup02, testuser02

	def deployAclFixture(self, iserver, two_studies=False):
		'''	Stage a patient with test data for scope testing (admin session).

			By default, stages only study A with two sibling series (sx_a1, sx_a2) --
			enough to exercise the series-vs-study-vs-patient and series-vs-sibling-series
			boundaries most test cases need. Pass two_studies=True to additionally stage a
			second study B (1 series: sx_b1) under the same patient, for the two cases that
			specifically assert reach against a sibling *study*
			(testacl_global_scoped_patient, testacl_global_scoped_study).

			Indexes patient/study/series and clears any pre-existing local ACLs on every
			resource staged (via the shared clearSeriesTestAcl helper), to prevent
			cross-test contamination.

			@returns dict with keys: patient, study_a, sx_a1, sx_a2, and (only if
				two_studies=True) study_b, sx_b1
		'''
		ts = datetime.datetime.utcnow()

		study_a = AclTestData(iserver, aclapi.NIH_ACL_TEST01).deploy(test_ts=ts)
		sx_a1, sx_a2 = (sx for _dcm, sx in study_a.data.values())

		fixture = { 'patient': sx_a1.model_patient, 'study_a': sx_a1.parent, 'sx_a1': sx_a1, 'sx_a2': sx_a2 }

		if two_studies:
			study_b = AclTestData(iserver, aclapi.NIH_ACL_TEST02).deploy(test_ts=ts)
			(sx_b1,) = (sx for _dcm, sx in study_b.data.values())
			fixture.update({ 'study_b': sx_b1.parent, 'sx_b1': sx_b1 })

		sleep(0.15)
		fixture['patient'].index()
		fixture['study_a'].index()
		sx_a1.index()
		sx_a2.index()
		if two_studies:
			fixture['study_b'].index()
			fixture['sx_b1'].index()

		# clearSeriesTestAcl (AclBaseTestCase) also clears the series' parent study/patient,
		# so sx_a1 covers study_a + patient and sx_a2 only needs its own clearing.
		self.clearSeriesTestAcl(sx_a1, clear_parent=True)
		self.clearSeriesTestAcl(sx_a2, clear_parent=False)
		if two_studies:
			self.clearSeriesTestAcl(fixture['sx_b1'], clear_parent=True)

		return fixture

	def setupAclScenario(self, two_studies=False, **kwargs):
		'''	Combine setupAclActors and deployAclFixture -- the setup every test case in
			this suite starts with.

			@returns iserver, testgroup01, testuser01, testgroup02, testuser02, fixture
		'''
		iserver, testgroup01, testuser01, testgroup02, testuser02 = self.setupAclActors(**kwargs)
		fixture = self.deployAclFixture(iserver, two_studies=two_studies)
		return iserver, testgroup01, testuser01, testgroup02, testuser02, fixture

	def cleanupAclFixture(self, fixture):
		'''	Delete the series staged by deployAclFixture (admin session; limited creator/
			beneficiary sessions have no `remove` permission).
		'''
		for _key in ('sx_a1', 'sx_a2', 'sx_b1'):
			if _key not in fixture:
				continue
			try:
				fixture[_key].delete()
			except Exception as err:
				logger.warning('Cleanup of %s=%s failed. Error: %s' % (_key, fixture[_key].pk, err))

	# assertRejected/assertDenied are inherited from AclBaseTestCase (sonador.test.acl).

	# -----------------------------------------------------------------
	# Global Test Case 1: wildcard (*) global acl policy
	# -----------------------------------------------------------------

	def testacl_global_wildcard(self, *args, **kwargs):
		'''	A group with a wildcard (`*`) global `acl` (+`view`) policy: the creator can
			create local policies for patient, study, and series resources; the created
			policies authorize the beneficiary as expected.
		'''
		iserver, testgroup01, testuser01, testgroup02, testuser02, fixture = self.setupAclScenario(**kwargs)
		try:
			iserver.admin_create_acl(testgroup01, {
				'resource': '*', 'view': True, 'acl': True, 'duration': 1,
			})
			sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser01,
					object_data={'description': 'ACL global TC1 (wildcard) — creator'}) as iserver_creator:

				patient_ltd = iserver_creator.get_patient(fixture['patient'].pk)
				study_ltd = iserver_creator.get_study(fixture['study_a'].pk)
				series_ltd = iserver_creator.get_series(fixture['sx_a1'].pk)

				# Creator can create local policies at all three levels for the beneficiary
				try:
					patient_ltd.create_group_acl(testgroup02, _local_policy(view=True))
					study_ltd.create_group_acl(testgroup02, _local_policy(view=True))
					series_ltd.create_group_acl(testgroup02, _local_policy(view=True, modify=True))
				except ClientOperationError as err:
					self.fail('Creator with wildcard global acl=True unable to create local '
						'policies. Error: %s' % err)
				sleep(0.5)

			# Beneficiary can now view all three resources
			with self.getLimitedImageServer(
					iserver, testuser02,
					object_data={'description': 'ACL global TC1 (wildcard) — beneficiary'}) as iserver_beneficiary:
				try:
					iserver_beneficiary.get_patient(fixture['patient'].pk)
					iserver_beneficiary.get_study(fixture['study_a'].pk)
					iserver_beneficiary.get_series(fixture['sx_a1'].pk)
				except ClientOperationError as err:
					self.fail('Beneficiary unable to access resources authorized by the creator '
						'under a wildcard global acl policy. Error: %s' % err)

		finally:
			self.cleanupAclFixture(fixture)

	# -----------------------------------------------------------------
	# Global Test Case 2: scoped patient=<uid> global acl policy
	# -----------------------------------------------------------------

	def testacl_global_scoped_patient(self, *args, **kwargs):
		'''	A `patient=<uid>` scoped global `acl` policy authorizes the creator to create
			local policies for the patient itself and for studies/series belonging to it.
		'''
		iserver, testgroup01, testuser01, testgroup02, testuser02, fixture = \
			self.setupAclScenario(two_studies=True, **kwargs)
		try:
			iserver.admin_create_acl(testgroup01, {
				'resource': 'patient=%s' % fixture['patient'].pk,
				'view': True, 'acl': True, 'duration': 1,
			})
			sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser01,
					object_data={'description': 'ACL global TC2 (patient scope) — creator'}) as iserver_creator:

				patient_ltd = iserver_creator.get_patient(fixture['patient'].pk)
				study_a_ltd = iserver_creator.get_study(fixture['study_a'].pk)
				study_b_ltd = iserver_creator.get_study(fixture['study_b'].pk)
				sx_a1_ltd = iserver_creator.get_series(fixture['sx_a1'].pk)

				try:
					patient_ltd.create_group_acl(testgroup02, _local_policy(view=True))
					study_a_ltd.create_group_acl(testgroup02, _local_policy(view=True))
					study_b_ltd.create_group_acl(testgroup02, _local_policy(view=True))
					sx_a1_ltd.create_group_acl(testgroup02, _local_policy(view=True))
				except ClientOperationError as err:
					self.fail('Creator with patient-scoped global acl=True unable to create '
						'local policies for the patient or its studies/series. Error: %s' % err)
				sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser02,
					object_data={'description': 'ACL global TC2 (patient scope) — beneficiary'}) as iserver_beneficiary:
				try:
					iserver_beneficiary.get_patient(fixture['patient'].pk)
					iserver_beneficiary.get_study(fixture['study_a'].pk)
					iserver_beneficiary.get_study(fixture['study_b'].pk)
					iserver_beneficiary.get_series(fixture['sx_a1'].pk)
				except ClientOperationError as err:
					self.fail('Beneficiary unable to access resources authorized under a '
						'patient-scoped global acl policy. Error: %s' % err)

		finally:
			self.cleanupAclFixture(fixture)

	# -----------------------------------------------------------------
	# Global Test Case 3: scoped study=<uid> global acl policy
	# -----------------------------------------------------------------

	def testacl_global_scoped_study(self, *args, **kwargs):
		'''	A `study=<uid>` scoped global `acl` policy authorizes the creator to create
			local policies for the study and its child series, but NOT for a sibling study
			(the natural corollary of the descend-only semantics pinned by Global TC4).
		'''
		iserver, testgroup01, testuser01, testgroup02, testuser02, fixture = \
			self.setupAclScenario(two_studies=True, **kwargs)
		try:
			iserver.admin_create_acl(testgroup01, {
				'resource': 'study=%s' % fixture['study_a'].pk,
				'view': True, 'acl': True, 'duration': 1,
			})
			sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser01,
					object_data={'description': 'ACL global TC3 (study scope) — creator'}) as iserver_creator:

				study_a_ltd = iserver_creator.get_study(fixture['study_a'].pk)
				sx_a1_ltd = iserver_creator.get_series(fixture['sx_a1'].pk)
				sx_a2_ltd = iserver_creator.get_series(fixture['sx_a2'].pk)

				# Study scope authorizes the study itself and its child series
				try:
					study_a_ltd.create_group_acl(testgroup02, _local_policy(view=True))
					sx_a1_ltd.create_group_acl(testgroup02, _local_policy(view=True))
					sx_a2_ltd.create_group_acl(testgroup02, _local_policy(view=True))
				except ClientOperationError as err:
					self.fail('Creator with study-scoped global acl=True unable to create local '
						'policies for the study or its child series. Error: %s' % err)
				sleep(0.5)

				# Must NOT extend to a sibling study (constructed without a view-mediated GET,
				# since the creator's scope does not include study B -- see #note_32715 §3)
				study_b_handle = iserver_creator.study_from_json({
					'ID': fixture['study_b'].pk, DCMHEADER_STUDY_INSTANCE_UID: fixture['study_b'].study_uid,
				})
				self.assertDenied(
					lambda: study_b_handle.create_group_acl(testgroup02, _local_policy(view=True)),
					msg='Study-scoped acl policy authorized policy creation on a sibling study')

			with self.getLimitedImageServer(
					iserver, testuser02,
					object_data={'description': 'ACL global TC3 (study scope) — beneficiary'}) as iserver_beneficiary:
				try:
					iserver_beneficiary.get_study(fixture['study_a'].pk)
					iserver_beneficiary.get_series(fixture['sx_a1'].pk)
					iserver_beneficiary.get_series(fixture['sx_a2'].pk)
				except ClientOperationError as err:
					self.fail('Beneficiary unable to access resources authorized under a '
						'study-scoped global acl policy. Error: %s' % err)

		finally:
			self.cleanupAclFixture(fixture)

	# -----------------------------------------------------------------
	# Global Test Case 4: scoped series=<uid> global acl policy
	# -----------------------------------------------------------------

	def testacl_global_scoped_series(self, *args, **kwargs):
		'''	A `series=<uid>` scoped global `acl` policy authorizes the creator to create a
			local policy ONLY for that series -- NOT for the parent study or a sibling series.
			Pins the descend-only scope semantics required by #note_32709/#note_32715.
		'''
		iserver, testgroup01, testuser01, testgroup02, testuser02, fixture = self.setupAclScenario(**kwargs)
		try:
			iserver.admin_create_acl(testgroup01, {
				'resource': 'series=%s' % fixture['sx_a1'].pk,
				'view': True, 'acl': True, 'duration': 1,
			})
			sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser01,
					object_data={'description': 'ACL global TC4 (series scope) — creator'}) as iserver_creator:

				sx_a1_ltd = iserver_creator.get_series(fixture['sx_a1'].pk)

				# Series scope authorizes the series itself
				try:
					sx_a1_ltd.create_group_acl(testgroup02, _local_policy(view=True))
				except ClientOperationError as err:
					self.fail('Creator with series-scoped global acl=True unable to create a '
						'local policy for the series itself. Error: %s' % err)
				sleep(0.5)

				# Must NOT authorize the parent study
				study_a_handle = iserver_creator.study_from_json({
					'ID': fixture['study_a'].pk, DCMHEADER_STUDY_INSTANCE_UID: fixture['study_a'].study_uid,
				})
				self.assertDenied(
					lambda: study_a_handle.create_group_acl(testgroup02, _local_policy(view=True)),
					msg='Series-scoped acl policy authorized policy creation on the parent study')

				# Must NOT authorize a sibling series
				sx_a2_handle = iserver_creator.series_from_json({
					'ID': fixture['sx_a2'].pk, DCMHEADER_SERIES_INSTANCE_UID: fixture['sx_a2'].series_uid,
				})
				self.assertDenied(
					lambda: sx_a2_handle.create_group_acl(testgroup02, _local_policy(view=True)),
					msg='Series-scoped acl policy authorized policy creation on a sibling series')

			with self.getLimitedImageServer(
					iserver, testuser02,
					object_data={'description': 'ACL global TC4 (series scope) — beneficiary'}) as iserver_beneficiary:
				try:
					iserver_beneficiary.get_series(fixture['sx_a1'].pk)
				except ClientOperationError as err:
					self.fail('Beneficiary unable to access the series authorized under a '
						'series-scoped global acl policy. Error: %s' % err)

		finally:
			self.cleanupAclFixture(fixture)

	# -----------------------------------------------------------------
	# Local Test Case 1: local acl policy on a patient
	# -----------------------------------------------------------------

	def testacl_local_scoped_patient(self, *args, **kwargs):
		'''	A local (Orthanc-metadata) patient ACL with ACL=True authorizes the creator to
			create local policies for studies/series belonging to the patient.
		'''
		iserver, testgroup01, testuser01, testgroup02, testuser02, fixture = self.setupAclScenario(**kwargs)
		try:
			# Baseline server association only -- no resource permissions at the global layer
			iserver.admin_create_acl(testgroup01, {'resource': '*', 'duration': 1})

			creator_patient_acl = fixture['patient'].create_group_acl(
				testgroup01, _local_policy(view=True, acl=True))
			sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser01,
					object_data={'description': 'ACL local TC1 (patient) — creator'}) as iserver_creator:

				patient_ltd = iserver_creator.get_patient(fixture['patient'].pk)
				study_a_ltd = iserver_creator.get_study(fixture['study_a'].pk)
				sx_a1_ltd = iserver_creator.get_series(fixture['sx_a1'].pk)

				try:
					study_a_ltd.create_group_acl(testgroup02, _local_policy(view=True))
					sx_a1_ltd.create_group_acl(testgroup02, _local_policy(view=True))
				except ClientOperationError as err:
					self.fail('Creator with local patient acl=True unable to create local '
						'policies for a child study/series. Error: %s' % err)
				sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser02,
					object_data={'description': 'ACL local TC1 (patient) — beneficiary'}) as iserver_beneficiary:
				try:
					iserver_beneficiary.get_study(fixture['study_a'].pk)
					iserver_beneficiary.get_series(fixture['sx_a1'].pk)
				except ClientOperationError as err:
					self.fail('Beneficiary unable to access resources authorized under a '
						'local patient acl policy. Error: %s' % err)

		finally:
			self.cleanupAclFixture(fixture)

	# -----------------------------------------------------------------
	# Local Test Case 2: local acl policy on a study
	# -----------------------------------------------------------------

	def testacl_local_scoped_study(self, *args, **kwargs):
		'''	A local study ACL with ACL=True authorizes the creator to create local policies
			for the study's child series (but not for a sibling study, per descend-only
			semantics; exercised more directly in Local TC3 at the series level).
		'''
		iserver, testgroup01, testuser01, testgroup02, testuser02, fixture = self.setupAclScenario(**kwargs)
		try:
			iserver.admin_create_acl(testgroup01, {'resource': '*', 'duration': 1})

			creator_study_acl = fixture['study_a'].create_group_acl(
				testgroup01, _local_policy(view=True, acl=True))
			sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser01,
					object_data={'description': 'ACL local TC2 (study) — creator'}) as iserver_creator:

				study_a_ltd = iserver_creator.get_study(fixture['study_a'].pk)
				sx_a1_ltd = iserver_creator.get_series(fixture['sx_a1'].pk)
				sx_a2_ltd = iserver_creator.get_series(fixture['sx_a2'].pk)

				try:
					sx_a1_ltd.create_group_acl(testgroup02, _local_policy(view=True))
					sx_a2_ltd.create_group_acl(testgroup02, _local_policy(view=True))
				except ClientOperationError as err:
					self.fail('Creator with local study acl=True unable to create local '
						'policies for child series. Error: %s' % err)
				sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser02,
					object_data={'description': 'ACL local TC2 (study) — beneficiary'}) as iserver_beneficiary:
				try:
					iserver_beneficiary.get_series(fixture['sx_a1'].pk)
					iserver_beneficiary.get_series(fixture['sx_a2'].pk)
				except ClientOperationError as err:
					self.fail('Beneficiary unable to access series authorized under a '
						'local study acl policy. Error: %s' % err)

		finally:
			self.cleanupAclFixture(fixture)

	# -----------------------------------------------------------------
	# Local Test Case 3: local acl policy on a series
	# -----------------------------------------------------------------

	def testacl_local_scoped_series(self, *args, **kwargs):
		'''	A local series ACL with ACL=True authorizes the creator to create a local policy
			ONLY for that series -- not for the parent study.
		'''
		iserver, testgroup01, testuser01, testgroup02, testuser02, fixture = self.setupAclScenario(**kwargs)
		try:
			iserver.admin_create_acl(testgroup01, {'resource': '*', 'duration': 1})

			creator_series_acl = fixture['sx_a1'].create_group_acl(
				testgroup01, _local_policy(view=True, acl=True))
			sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser01,
					object_data={'description': 'ACL local TC3 (series) — creator'}) as iserver_creator:

				sx_a1_ltd = iserver_creator.get_series(fixture['sx_a1'].pk)

				try:
					sx_a1_ltd.create_group_acl(testgroup02, _local_policy(view=True))
				except ClientOperationError as err:
					self.fail('Creator with local series acl=True unable to create a local '
						'policy for the series itself. Error: %s' % err)
				sleep(0.5)

				# Must NOT authorize the parent study (constructed without a view-mediated GET)
				study_a_handle = iserver_creator.study_from_json({
					'ID': fixture['study_a'].pk, DCMHEADER_STUDY_INSTANCE_UID: fixture['study_a'].study_uid,
				})
				self.assertDenied(
					lambda: study_a_handle.create_group_acl(testgroup02, _local_policy(view=True)),
					msg='Local series acl policy authorized policy creation on the parent study')

			with self.getLimitedImageServer(
					iserver, testuser02,
					object_data={'description': 'ACL local TC3 (series) — beneficiary'}) as iserver_beneficiary:
				try:
					iserver_beneficiary.get_series(fixture['sx_a1'].pk)
				except ClientOperationError as err:
					self.fail('Beneficiary unable to access the series authorized under a '
						'local series acl policy. Error: %s' % err)

		finally:
			self.cleanupAclFixture(fixture)

	# -----------------------------------------------------------------
	# Negative Test Case 1: query=True, acl=False -> DICOMweb route denied
	# -----------------------------------------------------------------

	def testacl_negative_query_not_acl_dicomweb(self, *args, **kwargs):
		'''	A user whose global policy grants `query` but not `acl` must receive a 403 when
			attempting to create a resource policy via the DICOMweb (`acl/{user|group}`)
			route. Guards the interim `query`-permission shim regression described in
			#note_32709/#note_32748 (the shim itself only affects the separate `resource-acl`
			lookup endpoint, but this pins the intended behavior of the real management route).
		'''
		iserver, testgroup01, testuser01, testgroup02, testuser02, fixture = self.setupAclScenario(**kwargs)
		try:
			iserver.admin_create_acl(testgroup01, {
				'resource': '*', 'view': True, 'query': True, 'acl': False, 'duration': 1,
			})
			sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser01,
					object_data={'description': 'ACL negative TC1 (query, no acl) — DICOMweb'}) as iserver_creator:

				sx_a1_ltd = iserver_creator.get_series(fixture['sx_a1'].pk)

				self.assertDenied(
					lambda: sx_a1_ltd.create_group_acl(testgroup02, _local_policy(view=True), dicomweb_api=True),
					msg='User with query=True, acl=False created a policy via the DICOMweb acl route')

		finally:
			self.cleanupAclFixture(fixture)

	# -----------------------------------------------------------------
	# Negative Test Case 2: modify=True, acl=False -> internal route denied
	# -----------------------------------------------------------------

	def testacl_negative_modify_not_acl_internal(self, *args, **kwargs):
		'''	A user whose global policy grants `modify` but not `acl` must receive a 403 when
			attempting to create a resource policy via the internal (`/{resource}/{uid}/acl/
			{user|group}`) route. Pins that policy management is gated by `acl`, not `modify`
			(the current, pre-fix fallthrough behavior).
		'''
		iserver, testgroup01, testuser01, testgroup02, testuser02, fixture = self.setupAclScenario(**kwargs)
		try:
			iserver.admin_create_acl(testgroup01, {
				'resource': '*', 'view': True, 'modify': True, 'acl': False, 'duration': 1,
			})
			sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser01,
					object_data={'description': 'ACL negative TC2 (modify, no acl) — internal'}) as iserver_creator:

				sx_a1_ltd = iserver_creator.get_series(fixture['sx_a1'].pk)

				self.assertDenied(
					lambda: sx_a1_ltd.create_group_acl(testgroup02, _local_policy(view=True), dicomweb_api=False),
					msg='User with modify=True, acl=False created a policy via the internal acl route')

		finally:
			self.cleanupAclFixture(fixture)

	# -----------------------------------------------------------------
	# Negative Test Case 3: revocation (global and local variants)
	# -----------------------------------------------------------------

	def testacl_negative_revocation(self, *args, **kwargs):
		'''	After the creator's `acl` grant is revoked -- both the global-policy variant and
			the local-policy variant -- further policy creation attempts must receive a 403.
		'''
		iserver, testgroup01, testuser01, testgroup02, testuser02, fixture = self.setupAclScenario(**kwargs)
		try:
			# --- Global variant: series=<uid> scoped acl=True, then revoked ---
			global_acl = iserver.admin_create_acl(testgroup01, {
				'resource': 'series=%s' % fixture['sx_a1'].pk,
				'view': True, 'acl': True, 'duration': 1,
			})
			sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser01,
					object_data={'description': 'ACL negative TC3 (revocation) — global grant'}) as iserver_creator:

				sx_a1_ltd = iserver_creator.get_series(fixture['sx_a1'].pk)
				try:
					sx_a1_ltd.create_group_acl(testgroup02, _local_policy(view=True))
				except ClientOperationError as err:
					self.fail('Creator unable to create a local policy before revocation. Error: %s' % err)
			sleep(0.5)

			global_acl.update({'acl': False})
			sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser01,
					object_data={'description': 'ACL negative TC3 (revocation) — global revoked'}) as iserver_creator:

				sx_a1_ltd = iserver_creator.get_series(fixture['sx_a1'].pk)
				self.assertDenied(
					lambda: sx_a1_ltd.create_user_acl(testuser02, _local_policy(view=True)),
					msg='Creator still able to create local policies after global acl grant revoked')

			# --- Local variant: local series acl=True, then revoked ---
			global_acl.update({'acl': True})
			sleep(0.5)
			local_acl = fixture['sx_a2'].create_group_acl(testgroup01, _local_policy(view=True, acl=True))
			sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser01,
					object_data={'description': 'ACL negative TC3 (revocation) — local grant'}) as iserver_creator:

				sx_a2_ltd = iserver_creator.get_series(fixture['sx_a2'].pk)
				try:
					sx_a2_ltd.create_user_acl(testuser02, _local_policy(view=True))
				except ClientOperationError as err:
					self.fail('Creator unable to create a local policy under a local acl grant '
						'before revocation. Error: %s' % err)
			sleep(0.5)

			local_acl.delete()
			sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser01,
					object_data={'description': 'ACL negative TC3 (revocation) — local revoked'}) as iserver_creator:

				# Constructed WITHOUT a view-mediated GET: the deleted local grant was the only
				# thing giving this creator `view` on sx_a2 (the global policy stays scoped to
				# sx_a1 throughout), so a plain get_series() here would itself be correctly
				# denied and raise uncaught instead of exercising the intended assertion below.
				sx_a2_ltd = iserver_creator.series_from_json({
					'ID': fixture['sx_a2'].pk, DCMHEADER_SERIES_INSTANCE_UID: fixture['sx_a2'].series_uid,
				})
				self.assertDenied(
					lambda: sx_a2_ltd.create_user_acl(testuser02, _local_policy(view=True)),
					msg='Creator still able to create local policies after local acl grant revoked')

		finally:
			self.cleanupAclFixture(fixture)

	# -----------------------------------------------------------------
	# Negative Test Case 4: acl=True, view=False separation (binding design decision)
	# -----------------------------------------------------------------

	def testacl_negative_acl_without_view_separation(self, *args, **kwargs):
		'''	A principal whose policy grants `acl` but not `view` must be able to create and
			enumerate resource policies, but must receive a 403 when attempting view-mediated
			retrieval of the same resource. Pins the binding design decision in #note_32715:
			`acl` does not imply `view` (models a policy-management-only service account).

			The creator has no `view` anywhere, so the resource handle used to exercise the
			acl-gated operations is constructed from known Orthanc/DICOM UIDs via
			`series_from_json`/`study_from_json` rather than a view-mediated `get_series`/
			`get_study` GET -- see #note_32715 §"Implementation detail for the separation test".
		'''
		iserver, testgroup01, testuser01, testgroup02, testuser02, fixture = self.setupAclScenario(**kwargs)
		try:
			# acl=True, view explicitly False/omitted -- no view anywhere for this creator
			iserver.admin_create_acl(testgroup01, {
				'resource': 'series=%s' % fixture['sx_a1'].pk,
				'view': False, 'acl': True, 'duration': 1,
			})
			sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser01,
					object_data={'description': 'ACL negative TC4 (acl without view) — creator'}) as iserver_creator:

				# Resource handle constructed WITHOUT a view-mediated GET
				sx_a1_handle = iserver_creator.series_from_json({
					'ID': fixture['sx_a1'].pk, DCMHEADER_SERIES_INSTANCE_UID: fixture['sx_a1'].series_uid,
				})

				# acl=True: creator can create AND enumerate resource policies
				try:
					created = sx_a1_handle.create_group_acl(testgroup02, _local_policy(view=True))
					_policies = list(sx_a1_handle.fetch_group_acl())
					self.assertTrue(any(_p.pk == created.pk for _p in _policies),
						msg='Created policy not present when creator enumerates group ACLs')
				except ClientOperationError as err:
					self.fail('Creator with acl=True, view=False unable to create/enumerate '
						'resource policies. Error: %s' % err)

				# view=False: creator must be denied view-mediated retrieval of the same resource
				self.assertDenied(
					lambda: iserver_creator.get_series(fixture['sx_a1'].pk),
					msg='Creator with acl=True, view=False was able to retrieve series data (get_series)')

		finally:
			self.cleanupAclFixture(fixture)
