import logging, uuid
from time import sleep

from pydicom.uid import generate_uid

from sonador.apisettings.base import DCMHEADER_PATIENT_ID, IMAGING_SERVER_MODIFIED
from sonador.test import SonadorSeriesBaseTestCase
from sonador.test.acl import AclTestFile, AclTestStudy

from cli.acl import NihCxrAclTestData

logger = logging.getLogger(__name__)


# Three distinct source files used to create 3 independent series per run.
# Each is re-stamped with a fresh SeriesInstanceUID so results never collide
# across test runs (the source files share deterministic content hashes, but
# the UIDs do not).
_ORDERING_TESTFILE01 = AclTestFile('nih-cxr.test-patient05.dicom', 1)
_ORDERING_TESTFILE02 = AclTestFile('nih-cxr.test-patient06.dicom', 2)
_ORDERING_TESTFILE03 = AclTestFile('nih-cxr.test-patient01.dicom', 3)
_ORDERING_TESTFILES  = (_ORDERING_TESTFILE01, _ORDERING_TESTFILE02, _ORDERING_TESTFILE03)


class SonadorModifiedOrderingTests(SonadorSeriesBaseTestCase):
	"""Functional tests for Modified virtual-tag ordering in tools/secure-find.

	Uploads three unique series under a single test patient, then verifies
	that the series are returned in upload order when sorted ascending by
	Modified, and in reverse order when sorted descending.

	Refer to orthanc-sonador#27 for the server-side implementation of the
	Modified virtual tag and the OrderBy parameter.
	"""

	def test_modified_ordering(self):
		"""Series ordered by Modified (ascending) match upload order; ordered
		by -Modified (descending) match reverse upload order.

		Upload three series to a unique test patient, sleeping briefly between
		each upload so they receive distinct Modified timestamps.  Then:
		  1. Query with order_by='Modified' and assert the PKs match upload order.
		  2. Query with order_by='-Modified' and assert the PKs are reversed.
		"""
		iserver = self.getImageServer()

		# A per-run unique patient ID ensures this test is isolated from other
		# runs even when the server retains data between executions.
		test_patient_id = 'test.modified.ordering.%s' % uuid.uuid4().hex[:8]

		test_meta = AclTestStudy(
			patient=test_patient_id,
			patient_name='Modified Ordering Test Patient',
			number=0,
			accession='test.modified.ordering',
			description='Modified Ordering Functional Test',
			files=_ORDERING_TESTFILES,
		)

		# All series share one study so they map to a single patient record.
		study_uid = generate_uid()
		uploaded_series = []

		try:
			for i, tfile in enumerate(_ORDERING_TESTFILES):
				# Sleep BEFORE each upload after the first so the server assigns a
				# strictly later Modified timestamp to each successive series.
				if i > 0:
					sleep(2.0)

				dcm = NihCxrAclTestData._dcmread_testfile(
					test_meta, tfile, study_uid=study_uid)
				sx = NihCxrAclTestData._uploadAndIndexDcmfile(iserver, dcm)
				uploaded_series.append(sx)

			uploaded_pks = [sx.pk for sx in uploaded_series]

			# 1. Ascending: oldest Modified first → upload order
			results_asc = iserver.query_series(
				{DCMHEADER_PATIENT_ID: test_patient_id},
				order_by=IMAGING_SERVER_MODIFIED,
				rapid_lookup=True,
			)
			self.assertEqual(
				len(results_asc), len(uploaded_series),
				msg='Ascending Modified query returned %d result(s), expected %d'
					% (len(results_asc), len(uploaded_series)))
			self.assertEqual(
				[sx.pk for sx in results_asc], uploaded_pks,
				msg='Series order (ascending Modified) does not match upload order.\n'
					'Expected: %s\nGot:      %s'
					% (uploaded_pks, [sx.pk for sx in results_asc]))

			# 2. Descending: newest Modified first → reversed upload order
			results_desc = iserver.query_series(
				{DCMHEADER_PATIENT_ID: test_patient_id},
				order_by='-' + IMAGING_SERVER_MODIFIED,
				rapid_lookup=True,
			)
			self.assertEqual(
				len(results_desc), len(uploaded_series),
				msg='Descending Modified query returned %d result(s), expected %d'
					% (len(results_desc), len(uploaded_series)))
			self.assertEqual(
				[sx.pk for sx in results_desc], list(reversed(uploaded_pks)),
				msg='Series order (descending Modified) does not match reverse upload order.\n'
					'Expected: %s\nGot:      %s'
					% (list(reversed(uploaded_pks)), [sx.pk for sx in results_desc]))

		finally:
			for sx in uploaded_series:
				try:
					iserver.get_series(sx.pk).delete()
				except Exception as err:
					logger.warning('Cleanup of series=%s failed: %s' % (sx.pk, err))
