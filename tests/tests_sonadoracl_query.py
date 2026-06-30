import requests, logging
from time import sleep

from client import apisettings as gcapi
from client.errors import ClientOperationError

from sonador.helpers import response2filearchive
from sonador.apisettings import DCMHEADER_SERIES_INSTANCE_UID

from sonador.test.acl import AclBaseTestCase, \
    TESTGROUP01, TESTGROUP02, TESTGROUP03, \
    TESTUSER01, TESTUSER02, TESTUSER03

logger = logging.getLogger(__name__)


class SonadorQueryPermissionTests(AclBaseTestCase):
    """First-class query permission tests per resource type.

    The existing testacl_server_query_data test in tests_sonadoracl_global.py
    covers the server-level query permission (tools/find vs tools/secure-find).
    This module adds discrete per-resource query-permission allow/deny assertions
    for series, study, and patient scopes so that query enforcement is a
    first-class citizen alongside view, modify, and remove.

    Pattern for each test:
      1. Create a view-only policy for the resource (no query flag).
         - Verify that tools/secure-find returns 0 results for the resource.
         - Verify that tools/find (rapid_lookup=False) raises 403.
      2. Update the policy to include query=True.
         - Verify that both endpoints now return the resource.
      3. Revoke query (set query=False).
         - Verify that both endpoints revert to deny behaviour.
    """

    def tearDown(self):
        self.tearDownAcl()

    # ------------------------------------------------------------------
    # Series-level query
    # ------------------------------------------------------------------

    def testacl_series_query_allow_deny(self, *args, **kwargs):
        """Global series policy: deny query → grant query → deny query.

        tools/secure-find returns 0 results without query permission (filtered
        endpoint omits resources the user cannot query).  tools/find (rapid_lookup=False)
        raises a 403 without query permission.
        """
        iserver, testgroup01, testuser01 = self.setupTestAuth(
            testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

        with self.getLimitedImageServer(
                iserver, testuser01,
                object_data={'description': 'Series query permission test'}) as iserver_test:

            r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

            with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

                sleep(0.15)
                test_sx.index()

                # 1. View-only policy (no query flag) — secure-find must return 0, find must 403
                testacl = iserver.admin_create_acl(testgroup01, {
                    'resource': 'series=%s' % test_sx.pk,
                    'view': True, 'query': False, 'duration': 1,
                })

                results = iserver_test.query_series(
                    {DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid})
                self.assertEqual(len(results), 0,
                    msg='tools/secure-find returned results for series without query permission')

                with self.assertRaises(ClientOperationError,
                        msg='tools/find did not raise 403 for series without query permission'):
                    iserver_test.query_series(
                        {DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid},
                        rapid_lookup=False)

                # 2. Grant query — both endpoints must return the series
                testacl.update({'query': True})
                testacl = iserver.get_acl(testacl.pk)
                sleep(0.5)

                results_secure = iserver_test.query_series(
                    {DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid})
                self.assertTrue(len(results_secure) > 0,
                    msg='tools/secure-find returned 0 results despite query=True series policy')

                results_find = iserver_test.query_series(
                    {DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid}, rapid_lookup=False)
                self.assertTrue(len(results_find) > 0,
                    msg='tools/find returned 0 results despite query=True series policy')

                # 3. Revoke query — revert to deny
                testacl.update({'query': False})
                testacl = iserver.get_acl(testacl.pk)
                sleep(0.5)

                results_revoked = iserver_test.query_series(
                    {DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid})
                self.assertEqual(len(results_revoked), 0,
                    msg='tools/secure-find returned results after query permission revoked')

                with self.assertRaises(ClientOperationError,
                        msg='tools/find did not raise 403 after query permission revoked'):
                    iserver_test.query_series(
                        {DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid},
                        rapid_lookup=False)

    # ------------------------------------------------------------------
    # Study-level query (child series visible via study grant)
    # ------------------------------------------------------------------

    def testacl_study_query_allow_deny(self, *args, **kwargs):
        """Global study policy: query permission allows/denies discovery of child series."""
        iserver, testgroup02, testuser02 = self.setupTestAuth(
            testuser_config=TESTUSER02, testgroup_name=TESTGROUP02, **kwargs)

        with self.getLimitedImageServer(
                iserver, testuser02,
                object_data={'description': 'Study query permission test'}) as iserver_test:

            r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

            with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

                sleep(0.15)
                test_sx.parent.index()
                test_sx.index()

                # 1. View-only study policy — query must be denied
                testacl = iserver.admin_create_acl(testgroup02, {
                    'resource': 'study=%s' % test_sx.parent.pk,
                    'view': True, 'query': False, 'duration': 1,
                })

                results = iserver_test.query_series(
                    {DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid})
                self.assertEqual(len(results), 0,
                    msg='tools/secure-find returned results for child series without study query permission')

                self.assertRaises(
                    ClientOperationError,
                    lambda: iserver_test.query_series(
                        {DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid},
                        rapid_lookup=False))

                # 2. Grant query at study level
                testacl.update({'query': True})
                testacl = iserver.get_acl(testacl.pk)
                sleep(0.5)

                results_secure = iserver_test.query_series(
                    {DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid})
                self.assertTrue(len(results_secure) > 0,
                    msg='tools/secure-find returned 0 results despite query=True study policy')

                results_find = iserver_test.query_series(
                    {DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid}, rapid_lookup=False)
                self.assertTrue(len(results_find) > 0,
                    msg='tools/find returned 0 results despite query=True study policy')

                # 3. Revoke query
                testacl.update({'query': False})
                testacl = iserver.get_acl(testacl.pk)
                sleep(0.5)

                results_revoked = iserver_test.query_series(
                    {DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid})
                self.assertEqual(len(results_revoked), 0,
                    msg='tools/secure-find returned results after study query revoked')

                self.assertRaises(
                    ClientOperationError,
                    lambda: iserver_test.query_series(
                        {DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid},
                        rapid_lookup=False))

    # ------------------------------------------------------------------
    # Patient-level query (all child series visible via patient grant)
    # ------------------------------------------------------------------

    def testacl_patient_query_allow_deny(self, *args, **kwargs):
        """Global patient policy: query permission allows/denies discovery of all child series."""
        iserver, testgroup03, testuser03 = self.setupTestAuth(
            testuser_config=TESTUSER03, testgroup_name=TESTGROUP03, **kwargs)

        with self.getLimitedImageServer(
                iserver, testuser03,
                object_data={'description': 'Patient query permission test'}) as iserver_test:

            r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

            with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

                sleep(0.15)
                test_sx.model_patient.index()
                test_sx.parent.index()
                test_sx.index()

                # 1. View-only patient policy — query must be denied
                testacl = iserver.admin_create_acl(testgroup03, {
                    'resource': 'patient=%s' % test_sx.model_patient.pk,
                    'view': True, 'query': False, 'duration': 1,
                })

                results = iserver_test.query_series(
                    {DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid})
                self.assertEqual(len(results), 0,
                    msg='tools/secure-find returned results for child series without patient query permission')

                self.assertRaises(
                    ClientOperationError,
                    lambda: iserver_test.query_series(
                        {DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid},
                        rapid_lookup=False))

                # 2. Grant query at patient level
                testacl.update({'query': True})
                testacl = iserver.get_acl(testacl.pk)
                sleep(0.5)

                results_secure = iserver_test.query_series(
                    {DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid})
                self.assertTrue(len(results_secure) > 0,
                    msg='tools/secure-find returned 0 results despite query=True patient policy')

                results_find = iserver_test.query_series(
                    {DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid}, rapid_lookup=False)
                self.assertTrue(len(results_find) > 0,
                    msg='tools/find returned 0 results despite query=True patient policy')

                # 3. Revoke query
                testacl.update({'query': False})
                testacl = iserver.get_acl(testacl.pk)
                sleep(0.5)

                results_revoked = iserver_test.query_series(
                    {DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid})
                self.assertEqual(len(results_revoked), 0,
                    msg='tools/secure-find returned results after patient query revoked')

                self.assertRaises(
                    ClientOperationError,
                    lambda: iserver_test.query_series(
                        {DCMHEADER_SERIES_INSTANCE_UID: test_sx.series_uid},
                        rapid_lookup=False))
