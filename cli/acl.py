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
from sonador.test.acl import AclTestUser, TESTGROUP01, TESTGROUP02, TESTGROUP03, \
	TESTUSER01_USERNAME, TESTUSER01_ATTRS, TESTUSER01, \
	TESTUSER02_USERNAME, TESTUSER02_ATTRS, TESTUSER02, \
	TESTUSER03_USERNAME, TESTUSER03_ATTRS, TESTUSER03, \
	AclTestFile, AclTestStudy, AclTestBaseData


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


class NihCxrAclTestData(AclTestBaseData):
	'''	Set of data used by extended ACL test suite
	'''
	series_description_template = NIHCXR_SERIES_DESCRIPTION_TEMPLATE
	resource_dir = DATA_DIR_NIHCXR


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
