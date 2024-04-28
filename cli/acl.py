import os, datetime, traceback
from collections import namedtuple

from io import BytesIO
from time import sleep

from pydicom.uid import generate_uid

from sonador.helpers.local import dcmread_backfill
from sonador.apisettings import DCMHEADER_PATIENT_ID, DCMHEADER_SERIES_INSTANCE_UID, \
    DCMHEADER_PATIENT_NAME, DCMHEADER_STUDY_DESCRIPTION, \
    DCMHEADER_SERIES_DESCRIPTION, DCMHEADER_ACCESSION_NUMBER, DCMHEADER_MODALITY, DCM_MODALITY_MR, DCM_MODALITY_DX, \
    DCMHEADER_STUDY_DATE, DCMHEADER_STUDY_TIME, DCMHEADER_CONTENT_DATE, DCMHEADER_CONTENT_TIME, \
    DCMHEADER_SERIES_NUMBER


DATA_DIR = os.path.join(os.path.dirname(__file__), 'data')
DATA_DIR_NIHCXR = os.path.join(DATA_DIR, 'nih-cxr')


# NIH-CXR Dataset Properties
NIHCXR_SERIES_DESCRIPTION_TEMPLATE = 'NIH Chest X-ray: ACL / Study%d / Series%d'


# Patient, study, and series identifiers for test data
NIHCXR_TEST_PATIENTID = 'nihcxr.patient05'
NIHCXR_TEST_PATIENTNAME = 'NIH-CXR Sample Patient 5'


# Test users and groups
AclTestUser = namedtuple('AclTestUser', ('username', 'attrs'))

TESTGROUP01 = 'testgroup-acl01'
TESTGROUP02 = 'testgroup-acl02'
TESTGROUP03 = 'testgroup-acl03'

TESTUSER01_USERNAME = 'testuser-acl01'
TESTUSER01_ATTRS = {
	'email': '%s@example.com' % TESTUSER01_USERNAME, 'first_name': 'ACL Test 01', 'last_name': 'User',
	'is_supersuer': False, 'is_staff': False,
}
TESTUSER01 = AclTestUser(TESTUSER01_USERNAME, TESTUSER01_ATTRS)

TESTUSER02_USERNAME = 'testuser-acl02'
TESTUSER02_ATTRS = {
	'email': '%s@example.com' % TESTUSER02_USERNAME, 'first_name': 'ACL Test 02', 'last_name': 'User',
	'is_supersuer': False, 'is_staff': False,
}
TESTUSER02 = AclTestUser(TESTUSER02_USERNAME, TESTUSER02_ATTRS)

TESTUSER03_USERNAME = 'testuser-acl03'
TESTUSER03_ATTRS = {
	'email': '%s@example.com' % TESTUSER02_USERNAME, 'first_name': 'ACL Test 03', 'last_name': 'User',
	'is_supersuer': False, 'is_staff': False,
}
TESTUSER03 = AclTestUser(TESTUSER03_USERNAME, TESTUSER03_ATTRS)


# Study and series descriptions
NIHCXR_TEST_STUDY00_ACCESSION = 'sonador.acl00'
NIHCXR_TEST_STUDY00_DESCRIPTION = 'Sonador ACL Test Case'
NIHCXR_TEST_STUDY01_ACCESSION = 'sonador.acl05'
NIHCXR_TEST_STUDY01_DESCRIPTION = 'Sonador ACL Test Case 5'
NIHCXR_TEST_STUDY02_ACCESSION = 'sonador.acl06'
NIHCXR_TEST_STUDY02_DESCRIPTION = 'Sonador ACL Test Case 6'
NIHCXR_TEST_STUDY03_ACCESSION = 'sonador.acl04'
NIHCXR_TEST_STUDY03_DESCRIPTION = 'Sonador ACL Test Case 4'


# Data structures for test data
AclTestFile = namedtuple('AclTestFile', ('filename', 'number'))
AclTestStudy = namedtuple('AclTestStudy', ('patient', 'patient_name', 'number', 'accession', 'description', 'files'))


class AclTestData:
	'''	Set of test data deployed for ACL tests

		@property server: imaging server used for the tests
		@property meta: AclTestStudy instance used for deploying the data
		@property data: data 
	'''
	series_description_template = NIHCXR_SERIES_DESCRIPTION_TEMPLATE

	def __init__(self, iserver, meta):
		self.iserver = iserver
		self.meta = meta
		self._data = None

	@property
	def data(self):
		if self._data is None:
			self.deploy()

		return self._data

	@classmethod
	def _dcmread_testfile(cls, meta, tfile, study_uid=None, test_ts=None, series_uid=None):
		''' Load the provided test file back-filled with the properties specified by the study
			and test file meta.

			@returns pydicom.FileDataset
		'''
		study_uid = study_uid or generate_uid()
		test_ts = test_ts or datetime.datetime.utcnow()
		series_uid = series_uid or generate_uid()

		return dcmread_backfill(os.path.join(DATA_DIR_NIHCXR, tfile.filename),
			patient_id=meta.patient, study_uid=study_uid, series_uid=series_uid, study_ts=test_ts, attrs={
				DCMHEADER_PATIENT_NAME: meta.patient_name,
				DCMHEADER_ACCESSION_NUMBER: meta.accession,
				DCMHEADER_STUDY_DESCRIPTION: meta.description,
				DCMHEADER_SERIES_DESCRIPTION: cls.series_description_template % (meta.number, tfile.number),
				DCMHEADER_MODALITY: DCM_MODALITY_DX,
				DCMHEADER_SERIES_NUMBER: tfile.number,
			})

	@classmethod
	def _upload_dcmfile(cls, iserver, test_dcm, fetch_sx=True):
		'''	Upload the the provided DICOM test file to the specified image server

			@returns series reference of uploaded file
		'''
		# Save test file to byte stream
		test_bstream = BytesIO()
		test_dcm.save_as(test_bstream)
		test_bstream.seek(0)

		# Upload to Sonador
		iserver.upload_image(test_bstream)

		if fetch_sx:
			return cls._fetch_sx(iserver, test_dcm)

	@classmethod
	def _fetch_sx(cls, iserver, test_dcm):
		'''	Retrieve the series reference for the provided series
		'''
		# Retrieve image series
		_uid = getattr(test_dcm, DCMHEADER_SERIES_INSTANCE_UID)
		_results = iserver.query({ DCMHEADER_SERIES_INSTANCE_UID: _uid }, rapid_lookup=False)
		if not len(_results):
			raise ValueError('Unable to retrieve series reference for uploaded file dcm-uid=%s' % _uid)

		return _results[0]

	def deploy(self, study_uid=None, test_ts=None):
		''' Deploy the files and other resources described by the metadata. The class returns 
			a copy of self to allow for data chaining.

			@returns self
		'''
		data = {}

		# Create timestamps for dataset
		test_ts = test_ts or datetime.datetime.utcnow()
		study_uid = study_uid or generate_uid()

		# Iterate through files and deploy, create one series per file
		for tfile in self.meta.files:

			# Create test DICOM
			test_dcm = self._dcmread_testfile(self.meta, tfile, study_uid=study_uid, test_ts=test_ts)

			# Add file meta and series reference to data
			data[tfile] = (test_dcm, self._upload_dcmfile(self.iserver, test_dcm))

		self._data = data
		return self


# Test files
NIH_ACL_TESTFILE01 = AclTestFile('nih-cxr.test-patient05.dicom', 1)
NIH_ACL_TESTFILE02 = AclTestFile('nih-cxr.test-patient06.dicom', 2)
NIH_ACL_TESTFILE03 = AclTestFile('nih-cxr.test-patient01.dicom', 3)
NIH_ACL_TESTFILE04 = AclTestFile('nih-cxr.test-patient04.dicom', 4)


# Test studies
NIH_ACL_TEST00 = AclTestStudy(NIHCXR_TEST_PATIENTID, NIHCXR_TEST_PATIENTNAME,
	0, NIHCXR_TEST_STUDY00_ACCESSION, NIHCXR_TEST_STUDY00_DESCRIPTION, tuple())

NIH_ACL_TEST01 = AclTestStudy(NIHCXR_TEST_PATIENTID, NIHCXR_TEST_PATIENTNAME, 
	1, NIHCXR_TEST_STUDY01_ACCESSION, NIHCXR_TEST_STUDY01_DESCRIPTION, (
	NIH_ACL_TESTFILE01, NIH_ACL_TESTFILE02
))

NIH_ACL_TEST02 = AclTestStudy(NIHCXR_TEST_PATIENTID, NIHCXR_TEST_PATIENTNAME, 
	2, NIHCXR_TEST_STUDY02_ACCESSION, NIHCXR_TEST_STUDY02_DESCRIPTION, (
	NIH_ACL_TESTFILE03,
))
