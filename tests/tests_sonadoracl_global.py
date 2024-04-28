import os, posixpath, unittest, requests, logging, json, zipfile, itertools, traceback, datetime, copy, contextlib
from io import BytesIO
from time import sleep

from collections import OrderedDict, namedtuple
import pathlib as Path

from io import BytesIO
from time import sleep

from concurrent.futures import ThreadPoolExecutor

# Tools for working with DICOM
from pydicom.uid import generate_uid

# Client utils
from client import apisettings as gcapi
from client.errors import ClientOperationError
from client.utils.general import first, create_token
from client.utils.conversion import str2bool

# Retrieve data from Sonador
from sonador import SonadorServer

# Tools from Sonador packages for working with resource access control lists
from sonador.apisettings import SONADOR_IMAGING_SERVER, IMAGING_SERVER_RESOURCE_STUDY, IMAGING_SERVER_RESOURCE_SERIES, \
	DCMHEADER_PATIENT_ID, DCMHEADER_SERIES_INSTANCE_UID, \
    DCMHEADER_PATIENT_NAME, DCMHEADER_STUDY_DESCRIPTION, \
    DCMHEADER_SERIES_DESCRIPTION, DCMHEADER_ACCESSION_NUMBER, DCMHEADER_MODALITY, DCM_MODALITY_MR, DCM_MODALITY_DX, \
    DCMHEADER_STUDY_DATE, DCMHEADER_STUDY_TIME, DCMHEADER_CONTENT_DATE, DCMHEADER_CONTENT_TIME, \
    DCMHEADER_SERIES_NUMBER
from sonador.helpers import initenv_sonador_server, response2filearchive
from sonador.helpers.local import dcmread_backfill

# Sonador functional test tools
from sonador.test import SonadorBaseTestCase

# Functional test utilities and tools
from cli import acl as aclapi
from cli.acl import AclTestData

logger = logging.getLogger(__name__)


EXAMPLES_DATA = os.path.join(os.path.dirname(os.getcwd()), 'sonador-ftests', 'tests', 'data', 'nih-cxr')


class SonadorGlobalAclTests(SonadorBaseTestCase):
	'''	Ensure that the Sonador environment is configured correctly.
	'''
	@classmethod
	def setUpClass(cls):
		'''	Deploy data for ACL tests. All studies share the same patient.

			1. Test study 1: comprised of two series
			2. Test study 2: comprised of one series
		'''
		super().setUpClass()

		# Deploy test data to the imaging server.
		try:
			instance = SonadorBaseTestCase()
			iserver = instance.getImageServer()

			# Deploy test studies and cache series references
			cls.test_study01 = cls.deployTestStudy(iserver, aclapi.NIH_ACL_TEST01)
			cls.test_study02 = cls.deployTestStudy(iserver, aclapi.NIH_ACL_TEST02)

		except Exception as err:
			logger.critical('Unable to deploy data to Orthanc test instance due to an error. Error: "%s"\n%s' 
				% (err, traceback.format_exc()))
			cls.setup_failed = True
			cls.setup_error = err
		else:
			cls.setup_failed = False

	@classmethod
	def tearDownClass(cls):
		super().tearDownClass()

		try:
			instance = SonadorBaseTestCase()
			iserver = instance.getImageServer()

			# Query server and remove any data associated with the ACL test patient
			for _sx in iserver.query_series({ DCMHEADER_PATIENT_ID: aclapi.NIHCXR_TEST_PATIENTID }):
				_sx.delete()

		except Exception as err:
			logger.critical('Unable to cleanup deployed data to Orthanc test instance due to an error. Error: "%s"\n%' 
				% (err, traceback.format_exc()))

	@classmethod
	def deployTestStudy(cls, iserver, test_study, *args, **kwargs):
		'''	Deploy test data to the provided imaging server
		'''
		testdata = AclTestData(iserver, test_study)
		return testdata.deploy(*args, **kwargs)

	def setUp(self):
		'''	Ensure deployment of the test data was successful
		'''
		super().setUp()
		
		# Initialize the imaging server connection before each test
		# # Skip tests if setup didnt work
		if self.setup_failed:	
			self.fail(f"setUpClass failed: {self.setup_error}")

	def tearDown(self):
		'''	Remove test series with study00. Study00 is used within tests to check
			server operations not related to resource access.
		'''
		iserver = self.getImageServer()

		# Clear out any studies associated with study00.
		for _sx in iserver.query_series({ DCMHEADER_ACCESSION_NUMBER: aclapi.NIHCXR_TEST_STUDY00_ACCESSION }, rapid_lookup=False):
			_sx.delete()

		# Remove all policies associated with test user or groups
		testgroup01 = iserver.server.admin_create_group(aclapi.TESTGROUP01)
		testgroup02 = iserver.server.admin_create_group(aclapi.TESTGROUP02)
		testgroup03 = iserver.server.admin_create_group(aclapi.TESTGROUP03)
		_group_uids = set((testgroup01.pk, testgroup02.pk, testgroup03.pk))

		for _acl_policy in iserver.fetch_acl():
			if _acl_policy.group in _group_uids:
				_acl_policy.delete()

	def setupTestAuth(self, *args, testuser_config=aclapi.TESTUSER01, testgroup_name=aclapi.TESTGROUP01, **kwargs):
		'''	Setup a test authentication structure:

			1. Retrieve image server reference
			2. Create primary test group
			3. Create test user
			
			@returns iserver, group, user 
		'''
		iserver = self.getImageServer(*args, **kwargs)

		# Create test group
		try: testgroup = iserver.server.admin_create_group(testgroup_name)
		except ClientOperationError as err:
			self.logErrorDetails('Unable to create group="%s" due to an error.' % testgroup_name, err)

		# Create test user
		try:
			# Add test user to the test group
			testuser_attrs = copy.deepcopy(testuser_config.attrs)
			testuser_attrs['groups'] = [testgroup.pk]
			testuser = iserver.server.admin_create_user(testuser_config.username, create_token(), attrs=testuser_attrs)
		
		except Exception as err:
			self.logErrorDetails('Unable to create user="%s" due to an error.' % testuser_config.username, err)

		return iserver, testgroup, testuser

	def testacl_server_upload_data(self, *args, **kwargs):
		'''	Check "upload" server permission for a limited user.

			1. 	Admin creates a policy to authorize upload to Sonador
			2. 	A limited user attempts to upload an image to the server
			3. 	Admin user updates the policy to include the "view" permission and the user 
				downloads the image. Downlaod is successful.
			4.	Admin revokes the upload and view permission.
			5.	Test user attempts to download the previously uploaded image and receives
				a 403 error.
			6. User attempts to upload the image again and receives a 403 error.
		'''
		iserver, testgroup01, testuser01 = self.setupTestAuth(*args, **kwargs)

		# Retrieve test server instance for test user
		with self.getLimitedImageServer(iserver, testuser01, object_data={'description': 'ACL integration testing'}) as iserver_test:

			# Create policy with upload permission
			try: testacl01 = iserver.admin_create_acl(testgroup01, { 'resource': '*', 'upload': True, 'duration': 1 })
			except ClientOperationError as err:
				self.logErrorDetails('Unable to create ACL for server="%s" group-uid="%s" group-name="%s" due to an error.' % (
					iserver.server_label, testgroup01.pk, testgroup01.name,
				), err)

			# Load test file
			test_dcm_ts01 = datetime.datetime.utcnow()
			test_dcm01 = AclTestData._dcmread_testfile(aclapi.NIH_ACL_TEST00, aclapi.NIH_ACL_TESTFILE04, test_ts=test_dcm_ts01)
			
			# 2. Attempt to upload the test file to the server
			try:
				# Upload test file with test server, retrieve image series reference with admin server
				AclTestData._upload_dcmfile(iserver_test, test_dcm01, fetch_sx=False)
				test_sx = AclTestData._fetch_sx(iserver, test_dcm01)

			except Exception as err:
				self.fail(
					'Unable to upload test file due to an error, despite "upload" permission granted to user. Error: "%s"' % err)

			# 3. Update policy to include "view" permission so the test user will be able to retrieve the image.
			try:

				# Update ACL policy to include view permission
				testacl01.update({ 'resource': 'series=%s' % test_sx.pk, 'view': True })
				testacl01 = iserver.get_acl(testacl01.pk)

				# Attempt to retrieve test series
				_sx = iserver_test.get_series(test_sx.pk)
				sleep(1)

			except Exception as err:
				self.fail(
					'Unable to retrieve test series=%s due to an error, despite "view" permission granted to user. Error: "%s"' % err)

			# 4. Admin revokes the upload and view permission
			try:

				# Revoke upload and view permissions
				testacl01.update({ 'resource': '*', 'view': False, 'upload': False })
				testacl01 = iserver.get_acl(testacl01.pk)

			except Exception as err:
				self.fail('Unable to update policy=%s due to an error. Error: "%s"' % err)

			# 5. Attempt to retrieve the series without a view permission
			self.assertRaises(ClientOperationError, lambda: iserver_test.get_series(test_sx.pk))

			# Load second DICOM file to test upload
			test_dcm_ts02 = datetime.datetime.utcnow()
			test_dcm02 = AclTestData._dcmread_testfile(aclapi.NIH_ACL_TEST00, aclapi.NIH_ACL_TESTFILE03, test_ts=test_dcm_ts02)

			# 6. Attempt upload without permission (should raise a ClientOperationError)
			self.assertRaises(
				ClientOperationError, lambda: AclTestData._upload_dcmfile(iserver_test, test_dcm02, fetch_sx=False))

	def testacl_server_query_data(self, *args, **kwargs):
		'''	Check "query" server permission for a limited user.

			1.	Admin creates a blank policy to authorize access for a test user to
				the image server.
			2.	Admin uploads a test file to the server and the limited user queries the "tools/secure-find"
				to search for the image. Ensure that the search results are empty. (Secure search filters
				user results to only those studies for which they have been explicitly authorized.)
			3.	Re-execute the search, but pass in "rapid_lookup=False" which should forward to "tools/find"
				(for which the user does not have permission), which should prompt a 403 error and exception.
			4.	Admin accounts updates the policy with a "query" permission. The search is repeated, ensure 
				that it is possible for the user to query both tools/secure-find (which should return the resource)
				and tools/find.
		'''
		iserver, testgroup01, testuser01 = self.setupTestAuth(*args, **kwargs)

		# Retrieve test server instance for test user
		with self.getLimitedImageServer(iserver, testuser01, object_data={'description': 'ACL integration testing'}) as iserver_test:

			# 1. Create policy to allow user access to server
			try: testacl01 = iserver.admin_create_acl(testgroup01, { 'resource': '*', 'duration': 1 })
			except ClientOperationError as err:
				self.logErrorDetails('Unable to create ACL for server="%s" group-uid="%s" group-name="%s" due to an error.' % (
					iserver.server_label, testgroup01.pk, testgroup01.name,
				), err)

			# 2. Upload test file to the server and ensure that search queries executed by the test user are empty
			try:

				# Upload test file to the server
				test_dcm_ts01 = datetime.datetime.utcnow()
				test_dcm01 = AclTestData._dcmread_testfile(aclapi.NIH_ACL_TEST00, aclapi.NIH_ACL_TESTFILE04, test_ts=test_dcm_ts01)
				test_sx = AclTestData._upload_dcmfile(iserver, test_dcm01)

				# Ensure sarch queries are empty
				self.assertEqual(len(iserver_test.query_series({ DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid })), 0,
					msg='Limited user query returned results for test series, despite not having an ACL policy authorizing access.')

			except Exception as err:
				self.fail('Unable to upload test file due to an error. Error: "%s"' % err)

			# 3. Ensure that queries requiring the query permission result in an error
			self.assertRaises(ClientOperationError, 
				lambda: iserver_test.query_series({ DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid }, rapid_lookup=False))

			# 4. Update the policy with "query" permission. Repeat sarches and ensure user can see the resource.
			try:

				# Update policy with query permission
				testacl01.update({ 'query': True })
				testacl01 = iserver.get_acl(testacl01.pk)

				# Re-execute searches, ensure that the uploaded test record is now visible
				self.assertTrue(len(iserver_test.query_series({ DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid })) > 0,
					msg='Limited user query unable to locate results with rapid_lookup=True, despite ACL policy authorizing access.')
				self.assertTrue(len(iserver_test.query_series({ DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid }, rapid_lookup=False)) > 0,
					msg='Limited user query unable to locate results with rapid_lookup=False, despite ACL policy authorizing access.')

			except Exception as err:
				self.fail('Unable to update query policy due to an error. Error: "%s"' % err)

	def testacl_sonador_series_access_permission(self, *args, **kwargs):
		'''Create global policy which defines the series and allows for retrieval of the series and indirect retrieval of the study and parent metadata. 
			* Retrieve the series to ensure that the policy is in-place and being observed by Orthanc.
			* Modify the ACL policy to prevent the user from viewing images (`view=False`), ensure that the user gets a permisison denied error.
		'''
		self.assertIsNotNone(getattr(self, 'test_study01', None), "Test case 01 undefined")
		self.assertIsNotNone(getattr(self, 'test_study02', None), 'Test case 02 undefined')

		iserver, testgroup01, testuser01 = self.setupTestAuth(*args, **kwargs)

		# Retrieve test server intance or test user
		with self.getLimitedImageServer(iserver, testuser01, object_data={'description': 'ACL integration testing'}) as iserver_test:

			# Create series policy from first series
			try:
				# Create global access policy from first series
				_,test01_sx = self.test_study01.data.get(self.test_study01.meta.files[0])
				testacl01 = iserver.admin_create_acl(testgroup01, { 
					'resource': 'series=%s' % test01_sx.pk, 'view': True, 'duration': 1
				})

			except Excetion as err:
				self.fail('Unable to create ACL policy. Error: "%s"' % err)
			
			# Attempt to retrieve series 
			try:
				_test01_sx = iserver_test.get_series(test01_sx.pk)
				sleep(1)

			except ClientOperationError as err:
				self.fail('Unable to retrieve DICOM series="%s". Error: "%s"' % (test01_sx.pk, err))

			# Revoke permission and ensure that the user is no longer able to retrieve series
			testacl01.update({ 'view': False })
			testacl01 = iserver.get_acl(testacl01.pk)
			self.assertRaises(ClientOperationError, lambda: iserver_test.get_series(test01_sx.pk))
	
	def testacl_sonador_study_access_permission(self, *args, **kwargs):
		'''* Create global policy which authorizes access to the study and allows for retrieval of both study and child series resources, with indirect access to parent metadata.
			
			* Retrieve the primary series to ensure that the policy is in-place and being observed by Orthanc.
			* Attempt to retrieve the third test case, which is associated with a different study, to ensure that only access to the primary study was authorized.
			* Modify the policy to prevent the user from viewing images (`view=False`), ensure that the user gets a permission denied error.
		'''
		self.assertIsNotNone(getattr(self, 'test_study01', None), 'Test case 01 undefined')
		self.assertIsNotNone(getattr(self, 'test_study02', None), 'Test case 02 undefined')

		iserver, testgroup02, testuser02 = self.setupTestAuth(
			testuser_config=aclapi.TESTUSER02, testgroup_name=aclapi.TESTGROUP02)

		with self.getLimitedImageServer(iserver, testuser02, object_data={'description': 'ACL integration testing'}) as iserver_test:
			
			# Retrieve references to test series
			_,test01_sx = self.test_study01.data.get(self.test_study01.meta.files[0])
			_,test02_sx = self.test_study01.data.get(self.test_study01.meta.files[0])
			_,test03_sx = self.test_study02.data.get(self.test_study02.meta.files[0])

			# Update global group policy to refer to the study
			testacl01 = iserver.admin_create_acl(testgroup02, { 
				'resource': 'study=%s' % test01_sx.parent.pk, 'view': True, 'duration': 1
			})
		
			# Make sure that series 1 and 2 share the same parent
			self.assertTrue(test01_sx.parent.pk == test02_sx.parent.pk, 
				f'Test01 parent {test01_sx.parent.pk} does not match Test02 parent {test02_sx.parent.pk}')

			# Use limited server to retrieve series 1
			try: _test01_sx = iserver_test.get_series(test01_sx.pk)                            
			except ClientOperationError as err:
				self.fail('Limited user unable to view series 1 (child of study=%s) despite authorization by policy=%s\n\tresource01="%s" view=%s' % (
					test01_sx.parent.pk, testacl01.pk, testacl01.resource, testacl01.view
				))

			# Use limited server to retrieve series 2 (part of same study)
			try: _test02_sx = iserver_test.get_series(test02_sx.pk)
			except ClientOperationError as err:
				self.fail('Limited user unable to view series 2 (child of study=%s) despite authorization by policy=%s\n\tresource01="%s" view=%s' % (
					test02_sx.parent.pk, testacl01.pk, testacl01.resource, testacl01.view
				))

			# Ensure that test 3 series or the parent study is not authorized
			testacl01 = iserver.get_acl(testacl01.pk)
			self.assertFalse(test03_sx.pk in testacl01.resource)
			self.assertFalse(test03_sx.parent.pk in testacl01.resource)

			# Use limited user to attempt to retrieve the resource
			try:
				_test03_sx = iserver_test.get_series(test03_sx.pk)
				self.fail('Limited user able to view example image series03 despite ACL policy=%s not authorizing access.' % testacl01.pk)
			except ClientOperationError as err: 
				_details = getattr(err, 'details', {})
				self.assertEqual(_details.get(gcapi.STATUS_CODE), 403, 
					msg='Orthanc returned a non-403 status code when unauthorized user attempted to access study')

			# Revoke view permission
			testacl01.update({ 'resource': 'study=%s' % test01_sx.parent.pk, 'view': False, 'duration': 1 })
			testacl01 = iserver.get_acl(testacl01.pk)
			sleep(1)

			# Make sure that series 1 and 2 share the same parent and that the resoruce view permission is set to False
			self.assertTrue(test01_sx.parent.pk == test02_sx.parent.pk)
			self.assertTrue(testacl01.view == False)

			# Use limited user to attempt to retrieve the resource
			try:
				_test01_sx = iserver_test.get_series(test01_sx.pk)
				self.fail('Limited user able to view example image series01 despite ACL policy=%s designed to prevent access.' % testacl01.pk)
			except ClientOperationError as err:
				_details = getattr(err, 'details', {})
				self.assertEqual(_details.get(gcapi.STATUS_CODE), 403, 
					msg='Orthanc returned a non-403 status code when unauthorized user attempted to access a resource')
			
			# Use limited user to attempt to retrieve the resource
			try:
				_test02_sx = iserver_test.get_series(test02_sx.pk)
				self.fail('Limited user able to view example image series02 despite ACL policy=%s designed to prevent access.' % testacl01.pk)
			except ClientOperationError as err:
				_details = getattr(err, 'details', {})
				self.assertEqual(_details.get(gcapi.STATUS_CODE), 403, 
					msg='Orthanc returned a non-403 status code when unauthorized user attempted to access a resource')

	def testacl_sonador_patient_access_permission(self, *args, **kwargs):
		'''* Create global policy which authorizes access to the patient and allows for retrieval of child study and series resources. _Authorization to a patient provides direct access to all child resources._
			* Retrieve all test cases to ensure that the policy is in-place and being observed by Orthanc.
			* Modify the policy to prevent the user from viewing images (`view=False`), ensure that the user gets a permission denied error.
		'''
		self.assertIsNotNone(getattr(self, 'test_study01', None), 'Test case 01 undefined')
		self.assertIsNotNone(getattr(self, 'test_study02', None), 'Test case 02 undefined')

		iserver, testgroup03, testuser03 = self.setupTestAuth(
			testuser_config=aclapi.TESTUSER03, testgroup_name=aclapi.TESTGROUP03)

		with self.getLimitedImageServer(iserver, testuser03, object_data={'description': 'ACL integration testing'}) as iserver_test:		
			
			# Retrieve references to test series
			_,test01_sx = self.test_study01.data.get(self.test_study01.meta.files[0])
			_,test02_sx = self.test_study01.data.get(self.test_study01.meta.files[0])
			_,test03_sx = self.test_study02.data.get(self.test_study02.meta.files[0])

			# Create global patient policy
			testacl01 = iserver.admin_create_acl(testgroup03, { 
				'resource': 'patient=%s' % test01_sx.model_patient.pk, 'view': True, 'duration': 1 
			})

			# Ensure that the test instances share the same parent patient, that series 1 and 2 share a parent study,
			# and that series 3 is in a different study than 1 and 2. This demonstrates that patient permissions
			# apply to all child studies and series.
			self.assertTrue(test01_sx.model_patient.pk == test01_sx.model_patient.pk == test01_sx.model_patient.pk)
			self.assertTrue(test01_sx.parent.pk == test02_sx.parent.pk)
			self.assertTrue(test01_sx.parent.pk != test03_sx.parent.pk)
			self.assertTrue(test02_sx.parent.pk != test03_sx.parent.pk)

			# Use limited server to attempt to retrieve sources: series 1
			try: _test01_sx = iserver_test.get_series(test01_sx.pk)                            
			except ClientOperationError as err:
				self.fail('Limited user unable to view series 1 (child of study=%s) despite authorization by policy=%s\n\tresource01="%s" view=%s' % (
					test01_sx.parent.pk, testacl01.pk, testacl01.resource, testacl01.view
				))

			# Use limited server to attempt to retrieve sources: series 2
			try: _test02_sx = iserver_test.get_series(test02_sx.pk)
			except ClientOperationError as err:
				self.fail('Limited user unable to view series 2 (child of study=%s) despite authorization by policy=%s\n\tresource01="%s" view=%s' % (
					test02_sx.parent.pk, testacl01.pk, testacl01.resource, testacl01.view
				))

			# Use limited server to attempt to retrieve sources: series 3
			try: _test03_sx = iserver_test.get_series(test03_sx.pk)
			except ClientOperationError as err:
				self.fail('Limited user unable to view series 3 (child of study=%s) despite authorization by policy=%s\n\tresource01="%s" view=%s' % (
					test03_sx.parent.pk, testacl01.pk, testacl01.resource, testacl01.view
				))

			# Revoke view permission
			testacl01.update({ 'resource': 'patient=%s' % test01_sx.model_patient.pk, 'view': False, 'duration': 1 })
			testacl01 = iserver.get_acl(testacl01.pk)
			sleep(1)

			# Make sure that series 1 and 2 share the same parent
			self.assertTrue(test01_sx.parent.pk == test02_sx.parent.pk)
			self.assertTrue(testacl01.view == False)
			self.assertTrue(test01_sx.parent.pk != test03_sx.parent.pk)
			self.assertTrue(test02_sx.parent.pk != test03_sx.parent.pk)

			# Use limited user to attempt to retrieve series01
			try:
				_test01_sx = iserver_test.get_series(test01_sx.pk)
				self.fail('Limited user able to view example image series01 despite ACL policy=%s designed to prevent access.' % testacl01.pk)
			except ClientOperationError as err:
				_details = getattr(err, 'details', {})
				self.assertEqual(_details.get(gcapi.STATUS_CODE), 403, 
					msg='Orthanc returned a non-403 status code when unauthorized user attempted to access a resource')
			
			# Use limited user to attempt to retrieve series02
			try:
				_test02_sx = iserver_test.get_series(test02_sx.pk)
				self.fail('Limited user able to view example image series02 despite ACL policy=%s designed to prevent access.' % testacl01.pk)
			except ClientOperationError as err:
				_details = getattr(err, 'details', {})
				self.assertEqual(_details.get(gcapi.STATUS_CODE), 403, 
					msg='Orthanc returned a non-403 status code when unauthorized user attempted to access a resource')
			
			# Use limited user to attempt to retrieve series03
			try:
				_test03_sx = iserver_test.get_series(test03_sx.pk)
				self.fail('Limited user able to view example image series03 despite ACL policy=%s designed to prevent access.' % testacl01.pk)
			except ClientOperationError as err:
				_details = getattr(err, 'details', {})
				self.assertEqual(_details.get(gcapi.STATUS_CODE), 403, 
					msg='Orthanc returned a non-403 status code when unauthorized user attempted to access a resource')
				