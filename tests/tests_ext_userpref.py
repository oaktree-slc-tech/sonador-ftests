'''	Functional tests for the Sonador User Preferences API (sonador#42).

	The API persists viewer and study-list display settings to Sonador on a per-user basis.
	Preferences live on a single record per user which carries two versioned JSON documents:
	`viewer` (the General, Hotkeys, Window Level, and Viewer Metadata categories of the
	Sonador Viewer) and `studylist` (the visible filters, selected columns, and column order
	of the Worklist, "All studies", "Shared", and upload interfaces).

	These tests exercise the endpoints through the Sonador client, under real user
	credentials, and cover the behaviors which cannot be observed from the viewer UI:
	section and version isolation, interface-level merge semantics, server-side validation,
	per-user isolation, concurrent writes, the authentication boundary, and the response
	shape of the whole-document endpoint retained for backward compatibility.
'''
import logging, requests, threading, traceback

from concurrent.futures import ThreadPoolExecutor

import client.apisettings as gcapi
from client.errors import ClientOperationError
from client.utils.general import create_token
from client.utils.urls import build_url

from sonador.apisettings.userpref import userpref_section_endpoint, \
	SONADOR_USERPREF_VERSION, SONADOR_USERPREF_LEGACY_VERSION, \
	SONADOR_USERPREF_VERSION_KEY, SONADOR_USERPREF_VALUES_KEY, \
	SONADOR_USERPREF_FIELD_VIEWER, SONADOR_USERPREF_FIELD_STUDYLIST, \
	SONADOR_USERPREF_GENERAL, SONADOR_USERPREF_HOTKEYS, SONADOR_USERPREF_WINDOW_LEVEL, \
	SONADOR_USERPREF_VIEWER_META, SONADOR_USERPREF_STUDYLIST, \
	SONADOR_USERPREF_SECTIONS, SONADOR_USERPREF_VIEWER_SECTIONS, \
	SONADOR_USERPREF_INTERFACE_WORKLIST, SONADOR_USERPREF_INTERFACE_ALLSTUDIES, \
	SONADOR_USERPREF_INTERFACE_SHARED, SONADOR_USERPREF_INTERFACE_UPLOAD, \
	SONADOR_USERPREF_INTERFACES, \
	SONADOR_USERPREF_SLICE_FILTERS, SONADOR_USERPREF_SLICE_COLUMNS, SONADOR_USERPREF_SLICE_COLUMN_ORDER

from sonador.test import SonadorBaseTestCase
from sonador.servers.auth import AdminSonadorApiToken

logger = logging.getLogger(__name__)


# Test users. The preference record is keyed to the user account, so a dedicated pair of
# accounts keeps the tests clear of the preferences belonging to the test runner's own
# account (and gives the isolation tests a second identity to check against).
TESTUSER_PREF01 = 'testuser-userpref01'
TESTUSER_PREF02 = 'testuser-userpref02'

TESTUSER_PREF_ATTRS = {
	'first_name': 'User Preference Test', 'last_name': 'User',
	'is_superuser': False, 'is_staff': False,
}


# Fixture payloads. These mirror the value shapes the Sonador Viewer produces for each
# section, trimmed to the smallest set which still exercises the structure of the keyset.

FIXTURE_GENERAL = { 'language': 'en-US' }

FIXTURE_HOTKEYS = {
	'setZoomTool': { 'label': 'Zoom', 'keys': ['z'] },
	'resetViewport': { 'label': 'Reset', 'keys': ['space'] },
	'nextImage': { 'label': 'Next Image', 'keys': ['down'] },
}

FIXTURE_WINDOW_LEVEL = {
	'1': { 'description': 'Soft tissue', 'window': '550', 'level': '40' },
	'2': { 'description': 'Lung', 'window': '150', 'level': '-600' },
	'3': { 'description': 'Bone', 'window': '2500', 'level': '480' },
}

FIXTURE_VIEWER_META = {
	'topLeftCorner': [
		{ 'title': 'Patient Name', 'value': 'patientName' },
		{ 'title': 'Patient Id', 'value': 'patientId' },
	],
	'topRightCorner': [{ 'title': 'Study Description', 'value': 'studyDescription' }],
	'bottomLeftCorner': [{ 'title': 'Series Number', 'value': 'seriesNumber' }],
	'bottomRightCorner': [{ 'title': 'Zoom Percentage', 'value': 'zoomPercentage' }],
}

# Section key -> fixture payload for the four viewer sections.
FIXTURE_VIEWER_SECTIONS = {
	SONADOR_USERPREF_GENERAL: FIXTURE_GENERAL,
	SONADOR_USERPREF_HOTKEYS: FIXTURE_HOTKEYS,
	SONADOR_USERPREF_WINDOW_LEVEL: FIXTURE_WINDOW_LEVEL,
	SONADOR_USERPREF_VIEWER_META: FIXTURE_VIEWER_META,
}

# Study-list slices. The upload interface has no filter row and carries no `selectedFilters`.
FIXTURE_STUDYLIST = {
	SONADOR_USERPREF_INTERFACE_WORKLIST: {
		SONADOR_USERPREF_SLICE_FILTERS: ['PatientBirthDate', 'PatientID', 'Modality'],
		SONADOR_USERPREF_SLICE_COLUMNS: ['AssignedUser', 'GroupName', 'PatientName', 'Status'],
		SONADOR_USERPREF_SLICE_COLUMN_ORDER: [
			'selector-settings-expander', 'AssignedUser', 'GroupName', 'PatientName', 'Status'],
	},
	SONADOR_USERPREF_INTERFACE_ALLSTUDIES: {
		SONADOR_USERPREF_SLICE_FILTERS: ['PatientID', 'StudyDescription'],
		SONADOR_USERPREF_SLICE_COLUMNS: ['PatientName', 'PatientID', 'StudyDate'],
		SONADOR_USERPREF_SLICE_COLUMN_ORDER: [
			'selector-settings-expander', 'PatientName', 'PatientID', 'StudyDate'],
	},
	SONADOR_USERPREF_INTERFACE_SHARED: {
		SONADOR_USERPREF_SLICE_FILTERS: ['Modality'],
		SONADOR_USERPREF_SLICE_COLUMNS: ['PatientName', 'AccessionNumber'],
		SONADOR_USERPREF_SLICE_COLUMN_ORDER: [
			'selector-settings-expander', 'PatientName', 'AccessionNumber'],
	},
	SONADOR_USERPREF_INTERFACE_UPLOAD: {
		SONADOR_USERPREF_SLICE_COLUMNS: ['PatientName', 'StudyDate'],
		SONADOR_USERPREF_SLICE_COLUMN_ORDER: ['selector-settings-expander', 'PatientName', 'StudyDate'],
	},
}


class UserPreferenceBaseTestCase(SonadorBaseTestCase):
	'''	Test case base which provisions two test users with their own API credentials and
		provides helpers for resetting and seeding their preference records.

		@property sconn: administrative Sonador connection (the test runner's own credentials)
		@property spref01: Sonador connection authenticated as the first test user
		@property spref02: Sonador connection authenticated as the second test user
	'''
	testuser01 = TESTUSER_PREF01
	testuser02 = TESTUSER_PREF02

	@classmethod
	def setUpClass(cls):
		'''	Create the test users, issue each an API token, and build a Sonador connection
			which authenticates as that user.
		'''
		super().setUpClass()

		cls.setup_failed = False
		cls.setup_error = None
		cls._tokens = []

		try:
			cls.sconn = SonadorBaseTestCase().getSonadorConnection()
			cls.spref01, cls.user01 = cls._connectTestUser(cls.testuser01)
			cls.spref02, cls.user02 = cls._connectTestUser(cls.testuser02)

		except Exception as err:
			logger.critical('Unable to provision user-preference test accounts. Error: "%s"\n%s'
				% (err, traceback.format_exc()))
			cls.setup_failed = True
			cls.setup_error = err

	@classmethod
	def tearDownClass(cls):
		'''	Remove the temporary API credentials issued to the test users. The accounts
			themselves are left in place and reused by subsequent runs.
		'''
		for _token in getattr(cls, '_tokens', []):
			try: _token.delete()
			except Exception as err:
				logger.warning('Unable to remove test API token: %s' % err)

		super().tearDownClass()

	@classmethod
	def _connectTestUser(cls, username):
		'''	Create (or fetch) the named test user, issue an API token, and return a Sonador
			connection which authenticates as that user.

			@returns (SonadorServer, user instance)
		'''
		attrs = dict(TESTUSER_PREF_ATTRS, email='%s@example.com' % username)
		user = cls.sconn.admin_create_user(username, create_token(), attrs=attrs)

		_auth = cls.sconn.admin_create_user_apitoken(user)
		_token = AdminSonadorApiToken(cls.sconn, _auth.get(gcapi.OBJECT_DATA), user=user)
		cls._tokens.append(_token)

		return cls.sconn.with_credentials(apitoken=_token.token), user

	def setUp(self):
		'''	Fail fast when the accounts could not be provisioned, then clear the preference
			record of both test users so that each test starts from a known state.
		'''
		super().setUp()

		if self.setup_failed:
			self.fail('setUpClass failed: %s' % self.setup_error)

		for sconn in (self.spref01, self.spref02):
			self.clearPreferences(sconn)

	def clearPreferences(self, sconn, versions=(SONADOR_USERPREF_VERSION, SONADOR_USERPREF_LEGACY_VERSION)):
		'''	Empty every preference section of the provided user for the given releases.

			Sections are cleared by writing an empty keyset rather than by deleting the
			record: the endpoints have no delete verb, and an empty section reads back the
			same way an absent one does.
		'''
		for version in versions:
			for section in SONADOR_USERPREF_VIEWER_SECTIONS:
				sconn.update_user_preference_section(section, {}, version=version)

			# The study-list form requires at least one interface per write, so the
			# interfaces are cleared one at a time.
			for interface in SONADOR_USERPREF_INTERFACES:
				sconn.update_studylist_preferences({ interface: {} }, version=version)

	def seedViewerSections(self, sconn, version=SONADOR_USERPREF_VERSION):
		'''	Write the fixture payload of all four viewer sections for the provided user.
		'''
		for section, values in FIXTURE_VIEWER_SECTIONS.items():
			sconn.update_user_preference_section(section, values, version=version)

	def seedStudylistInterfaces(self, sconn, version=SONADOR_USERPREF_VERSION):
		'''	Write the fixture slice of all four study-list interfaces for the provided user.
		'''
		sconn.update_studylist_preferences(FIXTURE_STUDYLIST, version=version)

	def assertSectionRejected(self, sconn, section, values, label, version=SONADOR_USERPREF_VERSION):
		'''	Assert that a section write is rejected with an HTTP 400 validation error.

			@input label (str): description of the payload defect, used in failure messages
		'''
		try:
			sconn.update_user_preference_section(section, values, version=version)

		except ClientOperationError as err:
			self.assertEqual(err.http_code, 400,
				msg='Section "%s" write with %s returned HTTP %s. Expected 400.'
					% (section, label, err.http_code))
			self.assertTrue(err.details.get(gcapi.ERRORS),
				msg='Section "%s" write with %s returned HTTP 400 without form errors.'
					% (section, label))

		else:
			self.fail('Section "%s" accepted a payload with %s. Expected an HTTP 400.'
				% (section, label))


class SonadorUserPreferenceSectionTests(UserPreferenceBaseTestCase):
	'''	Section endpoint behavior for the four viewer preference categories: round-trip
		persistence, isolation between sections and releases, validation, per-user
		isolation, and concurrent writes.
	'''

	def test_userpref_viewer_section_roundtrip(self):
		'''	Each viewer section persists its keyset and reads back byte for byte.

			1.	Write the fixture payload for each of the four sections.
			2.	Read each section back and confirm it matches what was written.
			3.	Confirm the values are visible in the whole preference document under the
				section key of the current release.
		'''
		sconn = self.spref01

		for section, values in FIXTURE_VIEWER_SECTIONS.items():
			stored = sconn.update_user_preference_section(section, values)
			self.assertEqual(stored.get(SONADOR_USERPREF_VERSION_KEY), SONADOR_USERPREF_VERSION,
				msg='Section "%s" write echoed release "%s". Expected "%s".'
					% (section, stored.get(SONADOR_USERPREF_VERSION_KEY), SONADOR_USERPREF_VERSION))
			self.assertEqual(stored.get(SONADOR_USERPREF_VALUES_KEY), values,
				msg='Section "%s" write echoed values which do not match the request.' % section)

		# Read each section back through its own endpoint
		for section, values in FIXTURE_VIEWER_SECTIONS.items():
			self.assertEqual(sconn.fetch_user_preference_section(section),
				{ SONADOR_USERPREF_VERSION_KEY: SONADOR_USERPREF_VERSION, SONADOR_USERPREF_VALUES_KEY: values },
				msg='Section "%s" did not read back the values which were written.' % section)

		# The same values are present in the whole preference document
		viewer = self.fetchViewerDocument(sconn)
		for section, values in FIXTURE_VIEWER_SECTIONS.items():
			self.assertEqual(viewer.get(SONADOR_USERPREF_VERSION, {}).get(section), values,
				msg='Section "%s" is missing (or does not match) in the preference document.' % section)

	def test_userpref_section_convenience_methods(self):
		'''	The per-section client methods read and write the same values as the generic
			section methods.
		'''
		sconn = self.spref01

		self.assertEqual(sconn.update_general_preferences(FIXTURE_GENERAL), FIXTURE_GENERAL)
		self.assertEqual(sconn.update_hotkey_preferences(FIXTURE_HOTKEYS), FIXTURE_HOTKEYS)
		self.assertEqual(sconn.update_windowlevel_preferences(FIXTURE_WINDOW_LEVEL), FIXTURE_WINDOW_LEVEL)
		self.assertEqual(sconn.update_viewermeta_preferences(FIXTURE_VIEWER_META), FIXTURE_VIEWER_META)

		self.assertEqual(sconn.fetch_general_preferences(), FIXTURE_GENERAL,
			msg='General preferences did not read back the values which were written.')
		self.assertEqual(sconn.fetch_hotkey_preferences(), FIXTURE_HOTKEYS,
			msg='Hotkey preferences did not read back the values which were written.')
		self.assertEqual(sconn.fetch_windowlevel_preferences(), FIXTURE_WINDOW_LEVEL,
			msg='Window level preferences did not read back the values which were written.')
		self.assertEqual(sconn.fetch_viewermeta_preferences(), FIXTURE_VIEWER_META,
			msg='Viewer metadata preferences did not read back the values which were written.')

	def test_userpref_section_write_leaves_other_sections_unchanged(self):
		'''	A write to one section leaves every other section, and every other release,
			exactly as it was.

			1.	Seed all four sections of the current release and the General section of the
				previous release.
			2.	Overwrite a single section.
			3.	Confirm the other three sections and the previous release are untouched.
		'''
		sconn = self.spref01
		legacy_general = { 'language': 'fr-FR' }

		self.seedViewerSections(sconn)
		sconn.update_general_preferences(legacy_general, version=SONADOR_USERPREF_LEGACY_VERSION)

		before = self.fetchViewerDocument(sconn)

		# Overwrite a single section with a value distinct from the fixture
		revised_hotkeys = { 'setZoomTool': { 'label': 'Magnify', 'keys': ['m'] } }
		sconn.update_hotkey_preferences(revised_hotkeys)

		after = self.fetchViewerDocument(sconn)

		self.assertEqual(after.get(SONADOR_USERPREF_VERSION, {}).get(SONADOR_USERPREF_HOTKEYS), revised_hotkeys,
			msg='Hotkeys section was not updated by the write.')

		for section in (SONADOR_USERPREF_GENERAL, SONADOR_USERPREF_WINDOW_LEVEL, SONADOR_USERPREF_VIEWER_META):
			self.assertEqual(
				after.get(SONADOR_USERPREF_VERSION, {}).get(section),
				before.get(SONADOR_USERPREF_VERSION, {}).get(section),
				msg='Section "%s" changed as a side effect of writing the hotkeys section.' % section)

		self.assertEqual(after.get(SONADOR_USERPREF_LEGACY_VERSION), before.get(SONADOR_USERPREF_LEGACY_VERSION),
			msg='Release "%s" changed as a side effect of a write to release "%s".'
				% (SONADOR_USERPREF_LEGACY_VERSION, SONADOR_USERPREF_VERSION))

	def test_userpref_section_release_scoping(self):
		'''	Sections are scoped to the release they were written under.

			1.	Write different values for the same section under two releases.
			2.	Confirm each release reads back its own values.
			3.	Confirm a release which holds nothing reads back an empty keyset.
		'''
		sconn = self.spref01
		current_general = { 'language': 'en-US' }
		legacy_general = { 'language': 'fr-FR' }

		sconn.update_general_preferences(current_general)
		sconn.update_general_preferences(legacy_general, version=SONADOR_USERPREF_LEGACY_VERSION)

		self.assertEqual(sconn.fetch_general_preferences(), current_general,
			msg='Release "%s" returned the values stored for another release.' % SONADOR_USERPREF_VERSION)
		self.assertEqual(sconn.fetch_general_preferences(version=SONADOR_USERPREF_LEGACY_VERSION), legacy_general,
			msg='Release "%s" returned the values stored for another release.' % SONADOR_USERPREF_LEGACY_VERSION)

		# A release which has never been written holds nothing
		self.assertEqual(sconn.fetch_general_preferences(version='9.9'), {},
			msg='An unwritten release returned values. Expected an empty keyset.')

	def test_userpref_section_validation(self):
		'''	Payloads which do not match the shape of a section are rejected with an HTTP 400
			and nothing is written.

			Covers a non-string value, an unrecognized key, an over-long corner list, and a
			malformed release string.
		'''
		sconn = self.spref01
		self.seedViewerSections(sconn)

		oversized_corner = [{ 'title': 'Entry %d' % i, 'value': 'value%d' % i } for i in range(11)]

		rejected = (
			(SONADOR_USERPREF_GENERAL, { 'language': 5 }, 'a non-string language'),
			(SONADOR_USERPREF_GENERAL, { 'lanugage': 'en-US' }, 'an unrecognized key'),
			(SONADOR_USERPREF_HOTKEYS, { 'setZoomTool': { 'label': 'Zoom', 'keys': 'z' } },
				'a hotkey whose keys are not a list'),
			(SONADOR_USERPREF_WINDOW_LEVEL, { '11': { 'description': '', 'window': '', 'level': '' } },
				'a window level preset outside the supported range'),
			(SONADOR_USERPREF_WINDOW_LEVEL, { '1': { 'description': 'Soft tissue', 'window': 550, 'level': 40 } },
				'non-string window level values'),
			(SONADOR_USERPREF_VIEWER_META, { 'middleCorner': [] }, 'an unrecognized corner'),
			(SONADOR_USERPREF_VIEWER_META, { 'topLeftCorner': oversized_corner },
				'more corner entries than the overlay allows'),
		)

		for section, values, label in rejected:
			self.assertSectionRejected(sconn, section, values, label)

		# A malformed release string is rejected before any section is considered
		self.assertSectionRejected(sconn, SONADOR_USERPREF_GENERAL, FIXTURE_GENERAL,
			'a malformed release string', version='0-4')

		# None of the rejected writes changed the stored preferences
		viewer = self.fetchViewerDocument(sconn)
		for section, values in FIXTURE_VIEWER_SECTIONS.items():
			self.assertEqual(viewer.get(SONADOR_USERPREF_VERSION, {}).get(section), values,
				msg='Section "%s" was modified by a payload which the API rejected.' % section)

	def test_userpref_isolated_between_users(self):
		'''	Preferences are stored per user: what one account writes is not visible to
			another, and a write by one account does not disturb the other.
		'''
		user01_general = { 'language': 'en-US' }
		user02_general = { 'language': 'de-DE' }

		self.spref01.update_general_preferences(user01_general)
		self.spref02.update_general_preferences(user02_general)

		self.assertEqual(self.spref01.fetch_general_preferences(), user01_general,
			msg='Preferences of the first test user were overwritten by the second.')
		self.assertEqual(self.spref02.fetch_general_preferences(), user02_general,
			msg='Preferences of the second test user were overwritten by the first.')

		self.assertNotEqual(
			self.spref01.fetch_user_preferences().get('user'),
			self.spref02.fetch_user_preferences().get('user'),
			msg='Both test connections resolved to the same preference record.')

	def test_userpref_concurrent_section_writes(self):
		'''	Simultaneous writes to different sections all persist; none clobbers another.

			The four section writes are released at the same moment through a barrier so
			that they overlap on the server, then every section is read back.
		'''
		sconn = self.spref01
		barrier = threading.Barrier(len(FIXTURE_VIEWER_SECTIONS))

		def write_section(item):
			section, values = item
			barrier.wait(timeout=30)
			return sconn.update_user_preference_section(section, values)

		with ThreadPoolExecutor(max_workers=len(FIXTURE_VIEWER_SECTIONS)) as executor:
			for future in [executor.submit(write_section, item) for item in FIXTURE_VIEWER_SECTIONS.items()]:
				future.result()

		viewer = self.fetchViewerDocument(sconn)
		for section, values in FIXTURE_VIEWER_SECTIONS.items():
			self.assertEqual(viewer.get(SONADOR_USERPREF_VERSION, {}).get(section), values,
				msg='Section "%s" was lost when four sections were written simultaneously.' % section)

	def fetchViewerDocument(self, sconn):
		'''	Retrieve the `viewer` document from the user's preference record.

			@returns dict
		'''
		return sconn.fetch_user_preferences().get(SONADOR_USERPREF_FIELD_VIEWER) or {}


class SonadorStudylistPreferenceTests(UserPreferenceBaseTestCase):
	'''	Study-list section behavior: the interface-level merge which lets each study-list
		page persist its own slice, the validation rules for those slices, and concurrent
		writes from more than one interface.
	'''

	def test_studylist_interface_roundtrip(self):
		'''	Each study-list interface persists its visible filters, selected columns, and
			column order, and reads back byte for byte.
		'''
		sconn = self.spref01

		stored = sconn.update_studylist_preferences(FIXTURE_STUDYLIST)
		self.assertEqual(stored, FIXTURE_STUDYLIST,
			msg='Study-list write echoed a configuration which does not match the request.')

		self.assertEqual(sconn.fetch_studylist_preferences(), FIXTURE_STUDYLIST,
			msg='Study-list configuration did not read back the values which were written.')

		# The same values are present in the whole preference document
		studylist = sconn.fetch_user_preferences().get(SONADOR_USERPREF_FIELD_STUDYLIST) or {}
		self.assertEqual(studylist.get(SONADOR_USERPREF_VERSION), FIXTURE_STUDYLIST,
			msg='Study-list configuration is missing (or does not match) in the preference document.')

	def test_studylist_write_merges_at_the_interface_level(self):
		'''	A write which carries one interface replaces that interface in full and leaves
			the others exactly as they were.

			1.	Seed all four interfaces.
			2.	Write a revised slice for the worklist alone.
			3.	Confirm the worklist slice was replaced (not merged field by field) and the
				other three interfaces are unchanged.
		'''
		sconn = self.spref01
		self.seedStudylistInterfaces(sconn)

		# The revised slice omits `selectedFilters`, so a field-level merge would leave the
		# seeded filters in place while an interface-level replace drops them.
		revised_worklist = {
			SONADOR_USERPREF_SLICE_COLUMNS: ['Status', 'ReasonForReview'],
			SONADOR_USERPREF_SLICE_COLUMN_ORDER: ['ReasonForReview', 'Status'],
		}

		stored = sconn.update_studylist_interface_preferences(
			SONADOR_USERPREF_INTERFACE_WORKLIST, revised_worklist)

		self.assertEqual(stored.get(SONADOR_USERPREF_INTERFACE_WORKLIST), revised_worklist,
			msg='Worklist slice was not replaced in full by the write.')

		configuration = sconn.fetch_studylist_preferences()
		self.assertEqual(configuration.get(SONADOR_USERPREF_INTERFACE_WORKLIST), revised_worklist,
			msg='Worklist slice was not replaced in full by the write.')

		for interface in (SONADOR_USERPREF_INTERFACE_ALLSTUDIES, SONADOR_USERPREF_INTERFACE_SHARED,
				SONADOR_USERPREF_INTERFACE_UPLOAD):
			self.assertEqual(configuration.get(interface), FIXTURE_STUDYLIST[interface],
				msg='Interface "%s" changed as a side effect of writing the worklist slice.' % interface)

	def test_studylist_column_order_is_per_interface(self):
		'''	Column order is stored per interface: reordering the columns of one study-list
			interface does not reorder the columns of another.
		'''
		sconn = self.spref01
		self.seedStudylistInterfaces(sconn)

		reordered = list(reversed(FIXTURE_STUDYLIST[SONADOR_USERPREF_INTERFACE_WORKLIST][
			SONADOR_USERPREF_SLICE_COLUMN_ORDER]))
		worklist = dict(FIXTURE_STUDYLIST[SONADOR_USERPREF_INTERFACE_WORKLIST],
			**{ SONADOR_USERPREF_SLICE_COLUMN_ORDER: reordered })

		sconn.update_studylist_interface_preferences(SONADOR_USERPREF_INTERFACE_WORKLIST, worklist)

		configuration = sconn.fetch_studylist_preferences()
		self.assertEqual(configuration.get(SONADOR_USERPREF_INTERFACE_WORKLIST, {}).get(
				SONADOR_USERPREF_SLICE_COLUMN_ORDER), reordered,
			msg='Worklist column order was not updated by the write.')

		for interface in (SONADOR_USERPREF_INTERFACE_ALLSTUDIES, SONADOR_USERPREF_INTERFACE_SHARED,
				SONADOR_USERPREF_INTERFACE_UPLOAD):
			self.assertEqual(
				configuration.get(interface, {}).get(SONADOR_USERPREF_SLICE_COLUMN_ORDER),
				FIXTURE_STUDYLIST[interface][SONADOR_USERPREF_SLICE_COLUMN_ORDER],
				msg='Column order of "%s" changed when the worklist columns were reordered.' % interface)

	def test_studylist_validation(self):
		'''	Study-list payloads which do not match the shape of an interface slice are
			rejected with an HTTP 400 and nothing is written.

			Covers an unrecognized interface, a field which is not an array of strings, a
			filter list on the upload interface (which has no filter row), an unrecognized
			slice field, and an empty payload.
		'''
		sconn = self.spref01
		self.seedStudylistInterfaces(sconn)

		rejected = (
			({ 'bogusInterface': { SONADOR_USERPREF_SLICE_COLUMNS: ['PatientName'] } },
				'an unrecognized interface'),
			({ SONADOR_USERPREF_INTERFACE_WORKLIST: { SONADOR_USERPREF_SLICE_COLUMNS: [1, 2] } },
				'a column list which is not made of strings'),
			({ SONADOR_USERPREF_INTERFACE_WORKLIST: { SONADOR_USERPREF_SLICE_COLUMNS: 'PatientName' } },
				'a column list which is not an array'),
			({ SONADOR_USERPREF_INTERFACE_UPLOAD: {
					SONADOR_USERPREF_SLICE_FILTERS: ['PatientID'],
					SONADOR_USERPREF_SLICE_COLUMNS: ['PatientName'] } },
				'a filter list on the upload interface'),
			({ SONADOR_USERPREF_INTERFACE_SHARED: { 'selectedThings': ['PatientName'] } },
				'an unrecognized slice field'),
			({}, 'no interfaces at all'),
		)

		for values, label in rejected:
			self.assertSectionRejected(sconn, SONADOR_USERPREF_STUDYLIST, values, label)

		self.assertEqual(sconn.fetch_studylist_preferences(), FIXTURE_STUDYLIST,
			msg='Study-list configuration was modified by a payload which the API rejected.')

	def test_studylist_concurrent_interface_writes(self):
		'''	Simultaneous writes from different study-list interfaces all persist; none
			clobbers another.

			The study-list surfaces save as the user changes them rather than on an explicit
			save action, so writes from two interfaces can reach the server at the same
			moment. All four interface slices are written through a barrier so they overlap,
			then the whole configuration is read back.
		'''
		sconn = self.spref01
		self.seedStudylistInterfaces(sconn)

		revised = {
			SONADOR_USERPREF_INTERFACE_WORKLIST: {
				SONADOR_USERPREF_SLICE_COLUMNS: ['Status'],
				SONADOR_USERPREF_SLICE_COLUMN_ORDER: ['Status'],
			},
			SONADOR_USERPREF_INTERFACE_ALLSTUDIES: {
				SONADOR_USERPREF_SLICE_COLUMNS: ['StudyDate'],
				SONADOR_USERPREF_SLICE_COLUMN_ORDER: ['StudyDate'],
			},
			SONADOR_USERPREF_INTERFACE_SHARED: {
				SONADOR_USERPREF_SLICE_FILTERS: ['Modality'],
				SONADOR_USERPREF_SLICE_COLUMNS: ['AccessionNumber'],
				SONADOR_USERPREF_SLICE_COLUMN_ORDER: ['AccessionNumber'],
			},
			SONADOR_USERPREF_INTERFACE_UPLOAD: {
				SONADOR_USERPREF_SLICE_COLUMNS: ['PatientName'],
				SONADOR_USERPREF_SLICE_COLUMN_ORDER: ['PatientName'],
			},
		}

		barrier = threading.Barrier(len(revised))

		def write_interface(item):
			interface, values = item
			barrier.wait(timeout=30)
			return sconn.update_studylist_interface_preferences(interface, values)

		with ThreadPoolExecutor(max_workers=len(revised)) as executor:
			for future in [executor.submit(write_interface, item) for item in revised.items()]:
				future.result()

		configuration = sconn.fetch_studylist_preferences()
		for interface, values in revised.items():
			self.assertEqual(configuration.get(interface), values,
				msg='Interface "%s" was lost when four interfaces were written simultaneously.' % interface)


class SonadorUserPreferenceDocumentTests(UserPreferenceBaseTestCase):
	'''	Behavior of the whole-document endpoint, which pre-dates the section endpoints and
		is retained so that clients can read the complete preference record in a single
		request (and resolve their settings across releases from it).
	'''

	def test_userpref_document_response_shape(self):
		'''	The whole-document endpoint returns the complete preference record: the user it
			belongs to, and both the `viewer` and `studylist` documents with every release
			each contains.

			The record is returned directly rather than inside an operation-results envelope
			— the shape existing clients were written against.
		'''
		sconn = self.spref01

		self.seedViewerSections(sconn)
		self.seedViewerSections(sconn, version=SONADOR_USERPREF_LEGACY_VERSION)
		self.seedStudylistInterfaces(sconn)

		document = sconn.fetch_user_preferences()

		self.assertEqual(set(document.keys()), { 'user', SONADOR_USERPREF_FIELD_VIEWER, SONADOR_USERPREF_FIELD_STUDYLIST },
			msg='Whole-document response carries unexpected keys: %s' % sorted(document.keys()))
		self.assertEqual(document.get('user'), self.user01.pk,
			msg='Whole-document response is not bound to the requesting user.')

		# Both releases of the viewer document are returned in the same request
		viewer = document.get(SONADOR_USERPREF_FIELD_VIEWER) or {}
		for version in (SONADOR_USERPREF_VERSION, SONADOR_USERPREF_LEGACY_VERSION):
			self.assertEqual(viewer.get(version), FIXTURE_VIEWER_SECTIONS,
				msg='Release "%s" of the viewer document is missing from the whole-document response.' % version)

		studylist = document.get(SONADOR_USERPREF_FIELD_STUDYLIST) or {}
		self.assertEqual(studylist.get(SONADOR_USERPREF_VERSION), FIXTURE_STUDYLIST,
			msg='Study-list document is missing from the whole-document response.')

	def test_userpref_document_write(self):
		'''	The whole-document endpoint accepts a write of both documents and binds the
			result to the requesting user.

			The endpoint is retained for backward compatibility alongside the section
			endpoints. Because the form no longer accepts a user field, the view is
			responsible for binding the record to the requesting account. Regression: the
			write previously failed with an HTTP 500 because nothing bound the record, so
			the insert went out with no user.
		'''
		sconn = self.spref01

		viewer = { SONADOR_USERPREF_VERSION: dict(FIXTURE_VIEWER_SECTIONS) }
		studylist = { SONADOR_USERPREF_VERSION: dict(FIXTURE_STUDYLIST) }

		self.writeDocument(sconn, viewer=viewer, studylist=studylist)

		document = sconn.fetch_user_preferences()
		self.assertEqual(document.get('user'), self.user01.pk,
			msg='Whole-document write was not bound to the requesting user.')
		self.assertEqual(document.get(SONADOR_USERPREF_FIELD_VIEWER), viewer,
			msg='Whole-document write did not persist the viewer document.')
		self.assertEqual(document.get(SONADOR_USERPREF_FIELD_STUDYLIST), studylist,
			msg='Whole-document write did not persist the study-list document.')

	def test_userpref_document_write_repeats_against_the_same_record(self):
		'''	A user who already has a preference record can write again: the second write
			updates that record rather than trying to create a second one.

			The record is one-to-one with the account, so a write which tried to create
			instead of update would fail outright on the uniqueness of the account. That the
			second write succeeds, and that a single record still answers with the newer
			content, is what shows the update path is taken.
		'''
		sconn = self.spref01

		first = { SONADOR_USERPREF_VERSION: { SONADOR_USERPREF_GENERAL: { 'language': 'en-US' } } }
		second = { SONADOR_USERPREF_VERSION: { SONADOR_USERPREF_GENERAL: { 'language': 'de-DE' } } }

		self.writeDocument(sconn, viewer=first)
		self.writeDocument(sconn, viewer=second)

		document = sconn.fetch_user_preferences()
		self.assertEqual(document.get('user'), self.user01.pk,
			msg='Repeat whole-document write left the record bound to a different account.')
		self.assertEqual(document.get(SONADOR_USERPREF_FIELD_VIEWER), second,
			msg='Repeat whole-document write did not replace the stored viewer document.')

	def test_userpref_document_write_ignores_a_user_in_the_payload(self):
		'''	The account a write lands on is taken from the credentials, never from the
			request body: a payload which names another account is written to the caller's
			own record and leaves the named account alone.

			The request is issued directly rather than through the client methods, which do
			not model a user field precisely because it is not one.
		'''
		sconn, other = self.spref01, self.spref02

		# Give the other account a marker so an unwanted write to it would be visible
		marker = { SONADOR_USERPREF_VERSION: { SONADOR_USERPREF_GENERAL: { 'language': 'ja-JP' } } }
		self.writeDocument(other, viewer=marker)

		claimed = { SONADOR_USERPREF_VERSION: { SONADOR_USERPREF_GENERAL: { 'language': 'en-US' } } }
		response = requests.post(sconn.userpref_apiurl(method='POST'),
			json={ SONADOR_USERPREF_FIELD_VIEWER: claimed, 'user': self.user02.pk },
			headers=sconn.sonador_request_headers(), verify=sconn.verify)

		self.assertTrue(response.ok,
			msg='Whole-document write naming another account returned HTTP %s.' % response.status_code)

		document = sconn.fetch_user_preferences()
		self.assertEqual(document.get('user'), self.user01.pk,
			msg='Whole-document write was bound to the account named in the payload.')
		self.assertEqual(document.get(SONADOR_USERPREF_FIELD_VIEWER), claimed,
			msg='Whole-document write did not land on the calling account.')

		other_document = other.fetch_user_preferences()
		self.assertEqual(other_document.get('user'), self.user02.pk,
			msg='Preference record of the named account is bound to the wrong user.')
		self.assertEqual(other_document.get(SONADOR_USERPREF_FIELD_VIEWER), marker,
			msg='Whole-document write reached the account named in the payload.')

	def test_userpref_document_partial_write_retains_the_omitted_document(self):
		'''	A write which carries only one of the two documents leaves the other as it is.

			Both documents are optional on this endpoint, so a client which only has viewer
			settings to store must not destroy the study-list configuration by omission.
		'''
		sconn = self.spref01

		viewer = { SONADOR_USERPREF_VERSION: dict(FIXTURE_VIEWER_SECTIONS) }
		studylist = { SONADOR_USERPREF_VERSION: dict(FIXTURE_STUDYLIST) }
		self.writeDocument(sconn, viewer=viewer, studylist=studylist)

		revised_viewer = { SONADOR_USERPREF_VERSION: { SONADOR_USERPREF_GENERAL: { 'language': 'de-DE' } } }
		self.writeDocument(sconn, viewer=revised_viewer)

		document = sconn.fetch_user_preferences()
		self.assertEqual(document.get(SONADOR_USERPREF_FIELD_VIEWER), revised_viewer,
			msg='Partial whole-document write did not replace the viewer document.')
		self.assertEqual(document.get(SONADOR_USERPREF_FIELD_STUDYLIST), studylist,
			msg='Partial whole-document write discarded the study-list document it did not carry.')

	def test_userpref_document_write_clears_a_document_sent_empty(self):
		'''	A document which is sent explicitly but carries nothing is cleared. This is the
			counterpart to omission: leaving a document out keeps it, sending it empty
			removes it, so a client can still reset a record on purpose.

			Both spellings of empty are accepted — an explicit null and an empty object.
		'''
		sconn = self.spref01
		studylist = { SONADOR_USERPREF_VERSION: dict(FIXTURE_STUDYLIST) }

		for emptied, label in ((None, 'null'), ({}, 'an empty object')):
			self.writeDocument(sconn, studylist=studylist)
			self.assertIsNotNone(sconn.fetch_user_preferences().get(SONADOR_USERPREF_FIELD_STUDYLIST),
				msg='Unable to seed the study-list document before clearing it with %s.' % label)

			self.writeDocument(sconn, studylist=emptied)

			self.assertIsNone(sconn.fetch_user_preferences().get(SONADOR_USERPREF_FIELD_STUDYLIST),
				msg='Study-list document sent as %s was not cleared.' % label)

	def test_userpref_document_write_interoperates_with_the_section_endpoints(self):
		'''	Both write paths address the same record: a section written after a
			whole-document write updates that document in place, and the result is visible
			from both endpoints.
		'''
		sconn = self.spref01

		viewer = { SONADOR_USERPREF_VERSION: dict(FIXTURE_VIEWER_SECTIONS) }
		self.writeDocument(sconn, viewer=viewer)

		revised_general = { 'language': 'fr-FR' }
		sconn.update_general_preferences(revised_general)

		self.assertEqual(sconn.fetch_general_preferences(), revised_general,
			msg='Section write after a whole-document write did not take effect.')

		stored = (sconn.fetch_user_preferences().get(SONADOR_USERPREF_FIELD_VIEWER) or {}) \
			.get(SONADOR_USERPREF_VERSION, {})
		self.assertEqual(stored.get(SONADOR_USERPREF_GENERAL), revised_general,
			msg='Section write did not update the document written through the whole-document endpoint.')

		for section in (SONADOR_USERPREF_HOTKEYS, SONADOR_USERPREF_WINDOW_LEVEL, SONADOR_USERPREF_VIEWER_META):
			self.assertEqual(stored.get(section), FIXTURE_VIEWER_SECTIONS[section],
				msg='Section "%s" was lost when a section was written over a whole-document write.' % section)

	def writeDocument(self, sconn, **kwargs):
		'''	Write the preference documents for the provided user, reporting a server error as
			a test failure rather than an exception traceback.

			Keyword arguments are passed through to update_user_preferences: a document which
			is not named keeps its stored value, and one passed as None is cleared.
		'''
		try:
			return sconn.update_user_preferences(**kwargs)

		except ClientOperationError as err:
			# The body of a server error is an HTML debug page, so only the leading
			# fragment is reported.
			self.fail('Whole-document write failed with HTTP %s. The endpoint is retained for '
				'backward compatibility and must bind the record to the requesting user. Response: %s'
				% (err.http_code, (err.details.get(gcapi.SERVER_RESPONSE) or b'')[:200]))


class SonadorUserPreferenceAuthTests(UserPreferenceBaseTestCase):
	'''	Authentication boundary of the user-preference routes. Preferences are personal
		data, so every route — the five section endpoints and the whole-document endpoint —
		must refuse anonymous callers while still answering the preflight request a browser
		client issues before a cross-origin write.
	'''

	# Every route exposed by the API: the whole-document endpoint plus the five sections.
	userpref_routes = (None,) + SONADOR_USERPREF_SECTIONS

	def routeUrl(self, section):
		'''	Full URL for a preference route, built without any credential material so that
			the request reaches the server unauthenticated.

			@returns str
		'''
		return build_url(self.sconn.scheme, self.sconn.netloc, userpref_section_endpoint(section))

	def test_userpref_routes_reject_anonymous_requests(self):
		'''	Every preference route refuses a request which carries no credentials.

			Both the read and the write verb are checked on each of the six routes.
		'''
		for section in self.userpref_routes:
			url = self.routeUrl(section)
			label = section or 'whole-document'

			for verb, response in (
					('GET', requests.get(url, verify=self.sconn.verify)),
					('POST', requests.post(url, json={
						SONADOR_USERPREF_VERSION_KEY: SONADOR_USERPREF_VERSION,
						SONADOR_USERPREF_VALUES_KEY: {} }, verify=self.sconn.verify))):

				self.assertEqual(response.status_code, 401,
					msg='Anonymous %s of the "%s" preference route returned HTTP %s. Expected 401.'
						% (verb, label, response.status_code))

	def test_userpref_routes_reject_invalid_credentials(self):
		'''	Every preference route refuses a request made with credentials which do not
			resolve to a user.
		'''
		sconn = self.getSonadorConnection(
			apitoken=create_token(), access_id=create_token(), secret_key=create_token())

		for section in SONADOR_USERPREF_SECTIONS:
			try:
				sconn.fetch_user_preference_section(section)

			except ClientOperationError as err:
				self.assertIn(err.http_code, (401, 403),
					msg='Section "%s" returned HTTP %s for an unresolvable credential. Expected 401 or 403.'
						% (section, err.http_code))

			else:
				self.fail('Section "%s" served preferences to a caller with an unresolvable credential.'
					% section)

		try:
			sconn.fetch_user_preferences()

		except ClientOperationError as err:
			self.assertIn(err.http_code, (401, 403),
				msg='Whole-document route returned HTTP %s for an unresolvable credential. Expected 401 or 403.'
					% err.http_code)

		else:
			self.fail('Whole-document route served preferences to a caller with an unresolvable credential.')

	def test_userpref_routes_answer_options(self):
		'''	Every preference route answers an OPTIONS request and advertises the verbs the
			API supports, so that a browser client's preflight succeeds.
		'''
		sconn = self.spref01

		for section in self.userpref_routes:
			label = section or 'whole-document'
			response = requests.options(sconn.userpref_apiurl(section=section, method='OPTIONS'),
				headers=sconn.sonador_request_headers(), verify=sconn.verify)

			self.assertTrue(response.ok,
				msg='OPTIONS on the "%s" preference route returned HTTP %s.'
					% (label, response.status_code))

			allowed = { verb.strip().upper() for verb in (response.headers.get('allow') or '').split(',') }
			for verb in ('GET', 'POST', 'OPTIONS'):
				self.assertIn(verb, allowed,
					msg='OPTIONS on the "%s" preference route does not advertise %s. Advertised: %s.'
						% (label, verb, sorted(allowed)))
