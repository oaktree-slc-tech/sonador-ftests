import logging
from time import sleep

from client import apisettings as gapi
from client.errors import ClientOperationError

from sonador.helpers import response2filearchive
from sonador.apisettings.worklists import SONADOR_WORKLIST_STATUS_SCHEDULED, \
	SONADOR_WORKLIST_STATUS_INPROGRESS, SONADOR_WORKLIST_STATUS_COMPLETED, \
	SONADOR_WORKLIST_STATUS_CANCELLED, \
	SONADOR_WORKLIST_META_REQUESTED_PROCEDURE, SONADOR_WORKLIST_META_PERFORMED_PROCEDURE, \
	SONADOR_WORKLIST_META_REVIEW_HISTORY

from sonador.test.acl import AclBaseTestCase, \
	TESTGROUP01, TESTGROUP02, \
	TESTUSER01, TESTUSER02

logger = logging.getLogger(__name__)


def _worklist_meta(w):
	'''	Retrieve the Meta mapping of a worklist item (empty when the server sent none)
	'''
	return (w.json or {}).get('Meta') or {}


# Code Sequence Macro test fixtures (Code Value / Coding Scheme Designator / Code Meaning)
TESTCODE_REQUESTED = {
	'CodeValue': 'P5-12345', 'CodingSchemeDesignator': 'SRT', 'CodeMeaning': 'TKA plan review' }
TESTCODE_PERFORMED = {
	'CodeValue': 'P5-12346', 'CodingSchemeDesignator': 'SRT', 'CodeMeaning': 'Landmark verification' }


class SonadorWorklistProcedureHistoryTests(AclBaseTestCase):
	'''	Functional tests for structured Requested/Performed Procedure capture and the
		per-transition review history added to reviewer worklist items.

		Covers the testing checklist of orthanc-sonador#54 (per the worklist testing plan in
		imaging-development-env#87):

		  * Procedure block validation via the API, including the FR-3 content rule that a
		    facet is valid with a coded concept and/or a free-text description (code-only and
		    description-only are both first-class; empty facets are rejected).
		  * One `ReviewHistory` entry on creation and per status transition, with notes linked
		    via `CommentUID` (FR-4/FR-5) and entries in chronological order.
		  * Reserved `Meta` keys (`RequestedProcedure`, `PerformedProcedure`, `ReviewHistory`)
		    survive client `Meta` writes and cannot be forged through the general channel (FR-7).
		  * The full review arc — request (with Requested Procedure) -> process -> complete
		    (with Performed Procedure + note) — over both the standard and DICOMweb endpoints.
		  * ACL parity: history rides in the worklist payload and is gated by the same local
		    resource permissions as the rest of the drawer (NFR-5).

		Server-side implementation: orthanc-sonador!54.
	'''

	def tearDown(self):
		self.tearDownAcl()

	# -----------------------------------------------------------------
	# Helpers
	# -----------------------------------------------------------------

	def assertRejected(self, request_callable, status_code=400, msg=None):
		'''	Assert that the provided request raises a client error with the expected status code
		'''
		try:
			request_callable()
			self.fail(msg or 'Request succeeded but should have been rejected by the server')

		except AssertionError:
			raise

		except Exception as err:
			_details = getattr(err, 'details', {})
			self.assertEqual(_details.get(gapi.STATUS_CODE), status_code,
				msg='Server sent incorrect status code: %s. Expected: %s. (%s)'
					% (_details.get(gapi.STATUS_CODE), status_code, msg or 'rejected request'))

	def assertHistoryEntry(self, entry, previous_state, state, user_pk=None, comment_required=False):
		'''	Assert that a single ReviewHistory entry matches the expected transition
		'''
		self.assertEqual(entry.get('PreviousState'), previous_state,
			msg='ReviewHistory entry has incorrect PreviousState. Expected: %s. Actual: %s'
				% (previous_state, entry.get('PreviousState')))
		self.assertEqual(entry.get('State'), state,
			msg='ReviewHistory entry has incorrect State. Expected: %s. Actual: %s'
				% (state, entry.get('State')))
		self.assertTrue(entry.get('Timestamp'),
			msg='ReviewHistory entry is missing its Timestamp')

		if user_pk is not None:
			self.assertEqual(entry.get('User'), user_pk,
				msg='ReviewHistory entry attributes the transition to the wrong user. '
					'Expected: %s. Actual: %s' % (user_pk, entry.get('User')))

		if comment_required:
			self.assertTrue(entry.get('CommentUID'),
				msg='ReviewHistory entry for %s -> %s transition is missing its linked CommentUID'
					% (previous_state, state))

	# -----------------------------------------------------------------
	# Procedure capture and validation
	# -----------------------------------------------------------------

	def test_requested_procedure_capture(self, *args, **kwargs):
		'''	A worklist item created with a Requested Procedure (coded sequence, description,
			priority, and reason) surfaces the server-owned `RequestedProcedure` Meta key with
			attribution, and seeds the review history with a creation entry (FR-1/FR-5).
		'''
		iserver, testgroup01, testuser01 = self.setupTestAuth(
			testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

		r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

		with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

			test_s = iserver.get_study(test_sx.parent.pk)
			testacl = iserver.admin_create_acl(testgroup01, { 'resource': '*', 'worklist': True, 'duration': 1 })

			# Create worklist item carrying a fully populated Requested Procedure
			w01 = test_s.create_reviewer_worklist_item(
				testgroup01, testuser01, SONADOR_WORKLIST_STATUS_SCHEDULED,
				worklist={ 'Procedure': { SONADOR_WORKLIST_META_REQUESTED_PROCEDURE: {
					'RequestedProcedureID': 'RP-FTEST-01',
					'RequestedProcedureDescription': 'Review TKA alignment',
					'RequestedProcedureCodeSequence': [TESTCODE_REQUESTED],
					'RequestedProcedurePriority': 'ROUTINE',
					'ReasonForTheRequestedProcedure': 'Pre-op planning',
				}}})

			w01 = test_s.get_reviewer_worklist_item(w01.pk)

			# Requested Procedure attributes round-trip through Meta
			requested = _worklist_meta(w01).get(SONADOR_WORKLIST_META_REQUESTED_PROCEDURE)
			self.assertTrue(requested,
				msg='Worklist Meta is missing the RequestedProcedure reserved key')
			self.assertEqual(requested.get('RequestedProcedureDescription'), 'Review TKA alignment',
				msg='RequestedProcedureDescription did not round-trip through the worklist Meta')
			self.assertEqual(requested.get('ReasonForTheRequestedProcedure'), 'Pre-op planning',
				msg='ReasonForTheRequestedProcedure did not round-trip through the worklist Meta')
			self.assertEqual(requested.get('RequestedProcedureCodeSequence'), [TESTCODE_REQUESTED],
				msg='RequestedProcedureCodeSequence did not round-trip through the worklist Meta')

			# Server-side attribution metadata is applied by the view
			self.assertTrue(requested.get('RequestedBy'),
				msg='RequestedProcedure is missing its RequestedBy attribution')
			self.assertTrue(requested.get('RequestedDateTime'),
				msg='RequestedProcedure is missing its RequestedDateTime attribution')

			# Review history was seeded with a single creation entry
			history = _worklist_meta(w01).get(SONADOR_WORKLIST_META_REVIEW_HISTORY)
			self.assertTrue(isinstance(history, list) and len(history) == 1,
				msg='Expected exactly one ReviewHistory entry after creation. Actual: %s'
					% (len(history) if isinstance(history, list) else history))
			self.assertHistoryEntry(history[0], None, SONADOR_WORKLIST_STATUS_SCHEDULED)
			self.assertEqual(history[0].get('User'), requested.get('RequestedBy'),
				msg='Creation ReviewHistory entry and RequestedBy attribute the request to different users')

			w01.delete()

	def test_procedure_facets_description_or_code(self, *args, **kwargs):
		'''	FR-3: description-only and code-only procedure facets are both first-class.
			A Requested Procedure with only a description is accepted on create; a Performed
			Procedure with only a coded sequence is accepted on update.
		'''
		iserver, testgroup01, testuser01 = self.setupTestAuth(
			testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

		r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

		with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

			test_s = iserver.get_study(test_sx.parent.pk)
			testacl = iserver.admin_create_acl(testgroup01, { 'resource': '*', 'worklist': True, 'duration': 1 })

			# Description-only Requested Procedure (no coded concepts)
			w01 = test_s.create_reviewer_worklist_item(
				testgroup01, testuser01, SONADOR_WORKLIST_STATUS_SCHEDULED,
				worklist={ 'Procedure': { SONADOR_WORKLIST_META_REQUESTED_PROCEDURE: {
					'RequestedProcedureDescription': 'Description-only review request',
				}}})

			w01 = test_s.get_reviewer_worklist_item(w01.pk)
			requested = _worklist_meta(w01).get(SONADOR_WORKLIST_META_REQUESTED_PROCEDURE) or {}
			self.assertEqual(requested.get('RequestedProcedureDescription'), 'Description-only review request',
				msg='Description-only RequestedProcedure was not accepted/persisted (FR-3)')
			self.assertTrue(requested.get('RequestedProcedureCodeSequence') is None,
				msg='Description-only RequestedProcedure should not carry a coded sequence')

			# Code-only Performed Procedure (no description)
			w01.update({
				'State': SONADOR_WORKLIST_STATUS_COMPLETED,
				'Procedure': { SONADOR_WORKLIST_META_PERFORMED_PROCEDURE: {
					'ProcedureCodeSequence': [TESTCODE_PERFORMED],
				}},
			})

			w01 = test_s.get_reviewer_worklist_item(w01.pk)
			performed = _worklist_meta(w01).get(SONADOR_WORKLIST_META_PERFORMED_PROCEDURE) or {}
			self.assertEqual(performed.get('ProcedureCodeSequence'), [TESTCODE_PERFORMED],
				msg='Code-only PerformedProcedure was not accepted/persisted (FR-3)')
			self.assertTrue(performed.get('PerformedBy'),
				msg='PerformedProcedure is missing its PerformedBy attribution')

	def test_procedure_validation_rejected(self, *args, **kwargs):
		'''	Malformed Procedure blocks are rejected with a 400: empty facets, facets with no
			content-bearing attribute, unknown facets, unknown attributes, and malformed Code
			Sequence items (FR-3, namespace integrity).
		'''
		iserver, testgroup01, testuser01 = self.setupTestAuth(
			testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

		r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

		with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

			test_s = iserver.get_study(test_sx.parent.pk)
			testacl = iserver.admin_create_acl(testgroup01, { 'resource': '*', 'worklist': True, 'duration': 1 })

			# Create: completely empty facet
			self.assertRejected(lambda: test_s.create_reviewer_worklist_item(
					testgroup01, testuser01, SONADOR_WORKLIST_STATUS_SCHEDULED,
					worklist={ 'Procedure': { SONADOR_WORKLIST_META_REQUESTED_PROCEDURE: {} } }),
				msg='Empty RequestedProcedure facet accepted; FR-3 requires at least one '
					'content-bearing attribute')

			# Create: facet with only a non-content attribute (an ID alone carries no content)
			self.assertRejected(lambda: test_s.create_reviewer_worklist_item(
					testgroup01, testuser01, SONADOR_WORKLIST_STATUS_SCHEDULED,
					worklist={ 'Procedure': { SONADOR_WORKLIST_META_REQUESTED_PROCEDURE: {
						'RequestedProcedureID': 'RP-FTEST-EMPTY' } } }),
				msg='RequestedProcedure facet with only an ID accepted; FR-3 requires a coded '
					'concept and/or description')

			# Create: unknown top-level facet
			self.assertRejected(lambda: test_s.create_reviewer_worklist_item(
					testgroup01, testuser01, SONADOR_WORKLIST_STATUS_SCHEDULED,
					worklist={ 'Procedure': { 'ScheduledProcedure': {
						'RequestedProcedureDescription': 'Unknown facet' } } }),
				msg='Unknown procedure facet accepted; the Procedure namespace must stay tight')

			# Valid item used to exercise update-side validation
			w01 = test_s.create_reviewer_worklist_item(
				testgroup01, testuser01, SONADOR_WORKLIST_STATUS_SCHEDULED)

			# Update: unknown attribute within a facet
			self.assertRejected(lambda: w01.update({
					'State': SONADOR_WORKLIST_STATUS_INPROGRESS,
					'Procedure': { SONADOR_WORKLIST_META_PERFORMED_PROCEDURE: {
						'PerformedProcedureStepDescription': 'Valid description',
						'NotADicomAttribute': 'invalid' } } }),
				msg='Unknown attribute within PerformedProcedure facet accepted; attribute keys '
					'must mirror the DICOM mapping (section 6.2)')

			# Update: malformed Code Sequence item (missing CodeValue)
			self.assertRejected(lambda: w01.update({
					'State': SONADOR_WORKLIST_STATUS_INPROGRESS,
					'Procedure': { SONADOR_WORKLIST_META_PERFORMED_PROCEDURE: {
						'ProcedureCodeSequence': [
							{ 'CodingSchemeDesignator': 'SRT', 'CodeMeaning': 'No code value' } ] } } }),
				msg='Malformed Code Sequence item (missing CodeValue) accepted')

			# Rejected requests must not have modified the item
			w01 = test_s.get_reviewer_worklist_item(w01.pk)
			self.assertEqual(w01.state, SONADOR_WORKLIST_STATUS_SCHEDULED,
				msg='Worklist state changed by a request that was rejected by validation')
			self.assertTrue(_worklist_meta(w01).get(SONADOR_WORKLIST_META_PERFORMED_PROCEDURE) is None,
				msg='PerformedProcedure persisted by a request that was rejected by validation')

			w01.delete()

	# -----------------------------------------------------------------
	# Review history
	# -----------------------------------------------------------------

	def _runReviewArc(self, dicomweb_api=False, **kwargs):
		'''	Exercise the full review arc as a limited (non-admin) user and verify the
			resulting history timeline:

			  1. Request review with a Requested Procedure (scheduled)
			  2. Take up the item with a note (in-progress)
			  3. Complete with a Performed Procedure and note (completed)

			Verifies one ReviewHistory entry per transition (plus the creation entry), the
			PreviousState/State chain, chronological ordering, actor attribution, and that
			notes are linked via CommentUID and retrievable through the comments API.
		'''
		iserver, testgroup01, testuser01 = self.setupTestAuth(
			testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

		# Server-level worklist permission for the test group
		server_acl = iserver.admin_create_acl(testgroup01, {
			'resource': '*', 'worklist': True, 'duration': 5,
		})

		r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

		with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

			sleep(0.15)
			test_sx.parent.index()
			test_sx.index()

			test_s = iserver.get_study(test_sx.parent.pk)

			# Local study permissions: view/modify for the worklist, comment permissions
			# so transition notes can be created and read back
			local_acl = test_s.create_group_acl(testgroup01, {
				'View': True, 'Modify': True, 'Remove': False,
				'CommentEdit': True, 'CommentView': True, 'ACL': False,
			})
			sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser01,
					object_data={ 'description': 'Worklist procedure/history functional arc' }) as iserver_ltd:

				test_s_ltd = iserver_ltd.get_study(test_s.pk)

				# Step 1: request review with a Requested Procedure
				w01 = test_s_ltd.create_reviewer_worklist_item(
					testgroup01, testuser01, SONADOR_WORKLIST_STATUS_SCHEDULED,
					dicomweb_api=dicomweb_api,
					worklist={ 'Procedure': { SONADOR_WORKLIST_META_REQUESTED_PROCEDURE: {
						'RequestedProcedureDescription': 'Review TKA alignment',
						'ReasonForTheRequestedProcedure': 'Pre-op planning',
					}}})

				# Step 2: reviewer takes up the item, attaching a note to the transition
				w01 = test_s_ltd.get_reviewer_worklist_item(w01.pk, dicomweb_api=dicomweb_api)
				w01.update({
					'State': SONADOR_WORKLIST_STATUS_INPROGRESS,
					'Comment': { 'Text': 'Starting review of femoral/tibial landmarks.' },
				})

				# Step 3: reviewer completes with a Performed Procedure and note
				w01 = test_s_ltd.get_reviewer_worklist_item(w01.pk, dicomweb_api=dicomweb_api)
				w01.update({
					'State': SONADOR_WORKLIST_STATUS_COMPLETED,
					'Comment': { 'Text': 'Confirmed landmarks; alignment within spec.' },
					'Procedure': { SONADOR_WORKLIST_META_PERFORMED_PROCEDURE: {
						'ProcedureCodeSequence': [TESTCODE_PERFORMED],
						'PerformedProcedureStepDescription': 'Confirmed femoral/tibial landmarks',
					}},
				})

			# Verify the assembled timeline (retrieved as admin over the same endpoint family)
			w01 = test_s.get_reviewer_worklist_item(w01.pk, dicomweb_api=dicomweb_api)

			# Requested/Performed procedures both survive the full arc, attributed to the reviewer
			requested = _worklist_meta(w01).get(SONADOR_WORKLIST_META_REQUESTED_PROCEDURE) or {}
			performed = _worklist_meta(w01).get(SONADOR_WORKLIST_META_PERFORMED_PROCEDURE) or {}
			self.assertEqual(requested.get('RequestedProcedureDescription'), 'Review TKA alignment',
				msg='RequestedProcedure did not survive the review arc')
			self.assertEqual(requested.get('RequestedBy'), testuser01.pk,
				msg='RequestedProcedure attributes the request to the wrong user')
			self.assertEqual(performed.get('PerformedProcedureStepDescription'), 'Confirmed femoral/tibial landmarks',
				msg='PerformedProcedure description was not persisted on completion')
			self.assertEqual(performed.get('PerformedBy'), testuser01.pk,
				msg='PerformedProcedure attributes the work to the wrong user')

			# One history entry per transition, in order: create, take-up, complete
			history = _worklist_meta(w01).get(SONADOR_WORKLIST_META_REVIEW_HISTORY) or []
			self.assertEqual(len(history), 3,
				msg='Expected 3 ReviewHistory entries (create + 2 transitions). Actual: %s' % len(history))

			self.assertHistoryEntry(history[0], None, SONADOR_WORKLIST_STATUS_SCHEDULED,
				user_pk=testuser01.pk)
			self.assertHistoryEntry(history[1], SONADOR_WORKLIST_STATUS_SCHEDULED,
				SONADOR_WORKLIST_STATUS_INPROGRESS, user_pk=testuser01.pk, comment_required=True)
			self.assertHistoryEntry(history[2], SONADOR_WORKLIST_STATUS_INPROGRESS,
				SONADOR_WORKLIST_STATUS_COMPLETED, user_pk=testuser01.pk, comment_required=True)

			# Entries are in chronological order
			timestamps = [_e.get('Timestamp') for _e in history]
			self.assertEqual(timestamps, sorted(timestamps),
				msg='ReviewHistory entries are not in chronological order: %s' % timestamps)

			# Transition notes are linked via CommentUID and retrievable through the comments API
			comments = { _c.pk: _c for _c in test_s.fetch_comments() }
			self.assertIn(history[1].get('CommentUID'), comments,
				msg='CommentUID of the in-progress transition does not match any study comment')
			self.assertIn(history[2].get('CommentUID'), comments,
				msg='CommentUID of the completion transition does not match any study comment')
			self.assertEqual(comments[history[1].get('CommentUID')].text,
				'Starting review of femoral/tibial landmarks.',
				msg='Comment linked to the in-progress transition has the wrong text')
			self.assertEqual(comments[history[2].get('CommentUID')].text,
				'Confirmed landmarks; alignment within spec.',
				msg='Comment linked to the completion transition has the wrong text')

	def test_review_history_full_arc(self, *args, **kwargs):
		'''	Full review arc over the standard worklist API: request (with Requested Procedure)
			-> in-progress (with note) -> complete (with Performed Procedure + note), verified
			via the assembled ReviewHistory timeline (FR-1/FR-2/FR-4/FR-5/FR-6).
		'''
		self._runReviewArc(dicomweb_api=False, **kwargs)

	def test_review_history_full_arc_dicomweb(self, *args, **kwargs):
		'''	Full review arc over the DICOMweb worklist endpoints; behavior must match the
			standard API (both endpoint families share the same server views).
		'''
		self._runReviewArc(dicomweb_api=True, **kwargs)

	def test_comment_only_update_appends_history(self, *args, **kwargs):
		'''	A note submitted without a state change still appends a ReviewHistory entry with a
			linked CommentUID (FR-4: notes on any update, not just transitions).
		'''
		iserver, testgroup01, testuser01 = self.setupTestAuth(
			testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

		r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

		with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

			test_s = iserver.get_study(test_sx.parent.pk)
			testacl = iserver.admin_create_acl(testgroup01, { 'resource': '*', 'worklist': True, 'duration': 1 })

			w01 = test_s.create_reviewer_worklist_item(
				testgroup01, testuser01, SONADOR_WORKLIST_STATUS_SCHEDULED)

			# Update with a note but no state change
			w01.update({
				'State': SONADOR_WORKLIST_STATUS_SCHEDULED,
				'Comment': { 'Text': 'Flagging for second read before take-up.' },
			})

			w01 = test_s.get_reviewer_worklist_item(w01.pk)
			history = _worklist_meta(w01).get(SONADOR_WORKLIST_META_REVIEW_HISTORY) or []
			self.assertEqual(len(history), 2,
				msg='Expected a ReviewHistory entry for the note-only update (create + note). '
					'Actual entries: %s' % len(history))
			self.assertHistoryEntry(history[1], SONADOR_WORKLIST_STATUS_SCHEDULED,
				SONADOR_WORKLIST_STATUS_SCHEDULED, comment_required=True)

			# Linked note is retrievable through the comments API
			comments = { _c.pk: _c for _c in test_s.fetch_comments() }
			self.assertIn(history[1].get('CommentUID'), comments,
				msg='CommentUID of the note-only update does not match any study comment')
			self.assertEqual(comments[history[1].get('CommentUID')].text,
				'Flagging for second read before take-up.',
				msg='Comment linked to the note-only update has the wrong text')

			w01.delete()

	# -----------------------------------------------------------------
	# Namespace protection and state locks
	# -----------------------------------------------------------------

	def test_meta_reserved_keys_protected(self, *args, **kwargs):
		'''	FR-7: reserved keys submitted through the general `Meta` channel are stripped.
			Server-owned procedure/history values survive a client Meta update, forged values
			never land, and free-form client Meta keys continue to round-trip.
		'''
		iserver, testgroup01, testuser01 = self.setupTestAuth(
			testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

		r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

		with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

			test_s = iserver.get_study(test_sx.parent.pk)
			testacl = iserver.admin_create_acl(testgroup01, { 'resource': '*', 'worklist': True, 'duration': 1 })

			w01 = test_s.create_reviewer_worklist_item(
				testgroup01, testuser01, SONADOR_WORKLIST_STATUS_SCHEDULED,
				worklist={ 'Procedure': { SONADOR_WORKLIST_META_REQUESTED_PROCEDURE: {
					'RequestedProcedureDescription': 'Server-owned request',
				}}})

			# Attempt to forge/overwrite every reserved key through the Meta channel
			w01.update({
				'State': SONADOR_WORKLIST_STATUS_SCHEDULED,
				'Meta': {
					'ClientKey': 'client-value',
					SONADOR_WORKLIST_META_REQUESTED_PROCEDURE: { 'RequestedProcedureDescription': 'FORGED request' },
					SONADOR_WORKLIST_META_PERFORMED_PROCEDURE: { 'PerformedProcedureStepDescription': 'FORGED procedure' },
					SONADOR_WORKLIST_META_REVIEW_HISTORY: [ { 'PreviousState': None,
						'State': SONADOR_WORKLIST_STATUS_COMPLETED, 'User': 0,
						'Timestamp': '1970-01-01T00:00:00+00:00', 'CommentUID': None } ],
				},
			})

			w01 = test_s.get_reviewer_worklist_item(w01.pk)

			# Free-form client Meta keys round-trip
			self.assertEqual(_worklist_meta(w01).get('ClientKey'), 'client-value',
				msg='Free-form client Meta key did not round-trip alongside the reserved keys')

			# Server-owned RequestedProcedure survives; the forged value never lands
			requested = _worklist_meta(w01).get(SONADOR_WORKLIST_META_REQUESTED_PROCEDURE) or {}
			self.assertEqual(requested.get('RequestedProcedureDescription'), 'Server-owned request',
				msg='Client Meta write overwrote the server-owned RequestedProcedure (FR-7)')

			# Forged PerformedProcedure was stripped (none was ever legitimately written)
			self.assertTrue(_worklist_meta(w01).get(SONADOR_WORKLIST_META_PERFORMED_PROCEDURE) is None,
				msg='Client Meta write forged a PerformedProcedure through the general channel (FR-7)')

			# History still contains only the creation entry: the forged array was discarded
			# and a same-state update without a note does not append
			history = _worklist_meta(w01).get(SONADOR_WORKLIST_META_REVIEW_HISTORY) or []
			self.assertEqual(len(history), 1,
				msg='ReviewHistory was replaced or extended by a forged client Meta write. '
					'Entries: %s' % len(history))
			self.assertHistoryEntry(history[0], None, SONADOR_WORKLIST_STATUS_SCHEDULED)

			w01.delete()

	def test_cancelled_with_note_locked(self, *args, **kwargs):
		'''	Cancelling an item with a note records the transition + linked comment, and the
			item is locked afterwards: further updates are rejected with a 400 (state lock,
			exercising the repaired completed/cancelled validation path).
		'''
		iserver, testgroup01, testuser01 = self.setupTestAuth(
			testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

		r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

		with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

			test_s = iserver.get_study(test_sx.parent.pk)
			testacl = iserver.admin_create_acl(testgroup01, { 'resource': '*', 'worklist': True, 'duration': 1 })

			w01 = test_s.create_reviewer_worklist_item(
				testgroup01, testuser01, SONADOR_WORKLIST_STATUS_SCHEDULED)

			# Cancel with an explanatory note
			w01.update({
				'State': SONADOR_WORKLIST_STATUS_CANCELLED,
				'Comment': { 'Text': 'Duplicate request; superseded by a new worklist item.' },
			})

			w01 = test_s.get_reviewer_worklist_item(w01.pk)
			self.assertEqual(w01.state, SONADOR_WORKLIST_STATUS_CANCELLED,
				msg='Worklist item did not transition to cancelled')

			history = _worklist_meta(w01).get(SONADOR_WORKLIST_META_REVIEW_HISTORY) or []
			self.assertEqual(len(history), 2,
				msg='Expected 2 ReviewHistory entries after cancellation (create + cancel). '
					'Actual: %s' % len(history))
			self.assertHistoryEntry(history[1], SONADOR_WORKLIST_STATUS_SCHEDULED,
				SONADOR_WORKLIST_STATUS_CANCELLED, comment_required=True)

			# Cancelled items are locked: state changes and procedure writes are both rejected
			self.assertRejected(lambda: w01.update({ 'State': SONADOR_WORKLIST_STATUS_INPROGRESS }),
				msg='Able to change the state of a cancelled worklist item')
			self.assertRejected(lambda: w01.update({
					'State': SONADOR_WORKLIST_STATUS_CANCELLED,
					'Procedure': { SONADOR_WORKLIST_META_PERFORMED_PROCEDURE: {
						'PerformedProcedureStepDescription': 'Should not be writable' } } }),
				msg='Able to write a Performed Procedure to a cancelled worklist item')

	# -----------------------------------------------------------------
	# ACL parity
	# -----------------------------------------------------------------

	def test_history_acl_parity(self, *args, **kwargs):
		'''	NFR-5: the history timeline is gated by the same local resource permissions as the
			rest of the drawer. A user with local View (and NO local Modify) can both read the
			worklist item (including its procedure/history Meta) AND perform state transitions /
			procedure writes.

			Local `Modify` is intentionally NOT required: it grants the unrelated (and far more
			powerful) ability to edit DICOM resource data directly, and is not a prerequisite for
			reviewing or working a worklist. The auth plugin tags the patient-ancestor call of a
			worklist request with action="worklist", which ResourceAuthorization.resource_perm
			resolves via a `view`-only check rather than falling back to a generic modify check.
		'''
		iserver, testgroup01, testuser01 = self.setupTestAuth(
			testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)
		iserver, testgroup02, testuser02 = self.setupTestAuth(
			testuser_config=TESTUSER02, testgroup_name=TESTGROUP02, **kwargs)

		server_acl01 = iserver.admin_create_acl(testgroup01, {
			'resource': '*', 'worklist': True, 'duration': 5 })
		server_acl02 = iserver.admin_create_acl(testgroup02, {
			'resource': '*', 'worklist': True, 'duration': 5 })

		r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

		with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

			sleep(0.15)
			test_sx.parent.index()
			test_sx.index()

			test_s = iserver.get_study(test_sx.parent.pk)

			# Worklist item owned by group 1, created by the admin with a Requested Procedure
			local_acl01 = test_s.create_group_acl(testgroup01, {
				'View': True, 'Modify': True, 'Remove': False,
				'CommentEdit': False, 'CommentView': False, 'ACL': False,
			})
			w01 = test_s.create_reviewer_worklist_item(
				testgroup01, testuser01, SONADOR_WORKLIST_STATUS_SCHEDULED,
				worklist={ 'Procedure': { SONADOR_WORKLIST_META_REQUESTED_PROCEDURE: {
					'RequestedProcedureDescription': 'ACL parity check',
				}}})

			# Group 2 has local View only (no Modify) — reads AND worklist writes are both allowed
			local_acl02 = test_s.create_group_acl(testgroup02, {
				'View': True, 'Modify': False, 'Remove': False,
				'CommentEdit': False, 'CommentView': False, 'ACL': False,
			})
			sleep(0.5)

			with self.getLimitedImageServer(
					iserver, testuser02,
					object_data={ 'description': 'Worklist history ACL parity' }) as iserver_ltd:

				test_s_ltd = iserver_ltd.get_study(test_s.pk)

				# Read: the item and its history Meta are visible with local View
				try:
					w01_ltd = test_s_ltd.get_reviewer_worklist_item(w01.pk)
				except ClientOperationError as err:
					self.fail('User with local View unable to read the worklist item and its '
						'history timeline. Error: %s' % err)

				self.assertTrue(_worklist_meta(w01_ltd).get(SONADOR_WORKLIST_META_REVIEW_HISTORY),
					msg='ReviewHistory missing from the worklist Meta for a user with local View')
				self.assertEqual(
					(_worklist_meta(w01_ltd).get(SONADOR_WORKLIST_META_REQUESTED_PROCEDURE) or {}).get('RequestedProcedureDescription'),
					'ACL parity check',
					msg='RequestedProcedure missing from the worklist Meta for a user with local View')

				# Write: state transitions succeed WITHOUT local Modify
				try:
					w01_ltd.update({ 'State': SONADOR_WORKLIST_STATUS_INPROGRESS })
				except ClientOperationError as err:
					self.fail('User with local View but no local Modify was unable to change the '
						'worklist state. Error: %s' % err)

				w01_ltd = test_s_ltd.get_reviewer_worklist_item(w01.pk)
				self.assertEqual(w01_ltd.state, SONADOR_WORKLIST_STATUS_INPROGRESS,
					msg='Worklist state was not updated by a user with local View but no local Modify')

				# Write: procedure writes succeed WITHOUT local Modify
				try:
					w01_ltd.update({
						'State': SONADOR_WORKLIST_STATUS_INPROGRESS,
						'Procedure': { SONADOR_WORKLIST_META_PERFORMED_PROCEDURE: {
							'PerformedProcedureStepDescription': 'Recorded without local Modify' } } })
				except ClientOperationError as err:
					self.fail('User with local View but no local Modify was unable to write a '
						'Performed Procedure. Error: %s' % err)

				w01_ltd = test_s_ltd.get_reviewer_worklist_item(w01.pk)
				performed = _worklist_meta(w01_ltd).get(SONADOR_WORKLIST_META_PERFORMED_PROCEDURE) or {}
				self.assertEqual(performed.get('PerformedProcedureStepDescription'), 'Recorded without local Modify',
					msg='PerformedProcedure was not persisted by a user with local View but no local Modify')

			w01.delete()
