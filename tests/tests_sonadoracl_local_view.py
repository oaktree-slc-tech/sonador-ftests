import datetime, requests, logging
from time import sleep

from client import apisettings as gcapi
from client.errors import ClientOperationError

from sonador.helpers import response2filearchive

from sonador.test.acl import AclBaseTestCase, TESTGROUP01, TESTUSER01

from cli import acl as aclapi
from cli.acl import NihCxrAclTestData as AclTestData

logger = logging.getLogger(__name__)


class SonadorLocalAclViewTests(AclBaseTestCase):
    """Local (Orthanc resource-level) view ACL tests.

    Series-level and study-level grant/revoke are covered by test_user_acl_management
    and test_group_acl_management in sonador/ftests/tests_sonadorauth_acl.py (which
    also cross-check the DICOMweb API path).  This module adds:

      Test 1 — series data tenancy: limited user uploads a series via upload-only
               permission; asserts that upload alone does NOT grant view; admin grants
               a local series user ACL (View=True); user accesses; admin revokes; denied.

      Test 2 — patient-level user ACL: patient-scoped grant propagates view access
               to all child series; revoking the patient grant denies access.

      Test 3 — patient-level group ACL: same as Test 2 via group policy.
    """

    def tearDown(self):
        self.tearDownAcl()

    # ------------------------------------------------------------------
    # Test 1: data tenancy — limited user uploads, admin grants local ACL
    # ------------------------------------------------------------------

    def testacl_local_series_view_data_tenancy(self, *args, **kwargs):
        """Limited user uploads a series; admin grants a local series user ACL (View=True).
        Verify user can access.  Admin revokes the local ACL; verify user is denied (403).

        Key assertion: upload permission alone does NOT grant view access — an explicit
        local resource ACL is required.  Corresponds to sonador#55 Local Permissions Test 1.
        """
        iserver, testgroup01, testuser01 = self.setupTestAuth(
            testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

        # Grant upload (but not view) so the limited user can stage data
        server_acl = iserver.admin_create_acl(testgroup01, {
            'resource': '*', 'upload': True, 'duration': 1
        })

        test_sx = None
        try:
            with self.getLimitedImageServer(
                    iserver, testuser01,
                    object_data={'description': 'Local ACL view — data tenancy'}) as iserver_test:

                # Load a local scratch DICOM and upload as the limited user.
                # Admin server is used for all lookups/ACL management so no remove
                # permission is needed on the limited user account.
                test_dcm = AclTestData._dcmread_testfile(
                    aclapi.NIH_ACL_TEST00, aclapi.NIH_ACL_TESTFILE04,
                    test_ts=datetime.datetime.utcnow())
                AclTestData._upload_dcmfile(iserver_test, test_dcm, fetch_sx=False)

                test_sx = AclTestData._fetch_sx(iserver, test_dcm)
                sleep(0.15)
                test_sx.model_patient.index()
                test_sx.parent.index()
                test_sx.index()

                self.clearSeriesTestAcl(test_sx)

                # Upload permission alone must NOT grant view access
                try:
                    iserver_test.get_series(test_sx.pk)
                    self.fail(
                        'Limited user retrieved series=%s with upload-only permission '
                        '(no local ACL). View should be denied.' % test_sx.pk)
                except ClientOperationError as err:
                    _d = getattr(err, 'details', {})
                    self.assertEqual(
                        _d.get(gcapi.STATUS_CODE), 403,
                        msg='Expected 403 (upload-only, no local ACL). Got: %s'
                            % _d.get(gcapi.STATUS_CODE))

                # Admin grants local series user ACL with View=True
                testacl_sx = test_sx.create_user_acl(testuser01, {
                    'View': True, 'Modify': False, 'Remove': False,
                    'CommentEdit': False, 'CommentView': False, 'ACL': False,
                })
                sleep(0.5)

                # User should now be able to retrieve the series they uploaded
                try:
                    iserver_test.get_series(test_sx.pk)
                except ClientOperationError as err:
                    self.fail(
                        'Limited user unable to retrieve series=%s despite local '
                        'view ACL=%s. Error: "%s"' % (test_sx.pk, testacl_sx.pk, err))

                # Admin revokes the local ACL
                testacl_sx.delete()
                sleep(0.5)

                # User must be denied after revocation
                try:
                    iserver_test.get_series(test_sx.pk)
                    self.fail(
                        'Limited user retrieved series=%s after local view ACL revoked.' % test_sx.pk)
                except ClientOperationError as err:
                    _d = getattr(err, 'details', {})
                    self.assertEqual(
                        _d.get(gcapi.STATUS_CODE), 403,
                        msg='Expected 403 after local ACL revoked. Got: %s'
                            % _d.get(gcapi.STATUS_CODE))

        finally:
            # Admin cleans up the series (limited user has no remove permission)
            if test_sx is not None:
                try:
                    test_sx.delete()
                except Exception as err:
                    logger.warning('Cleanup of series=%s failed. Error: %s'
                                   % (getattr(test_sx, 'pk', '?'), err))

    # ------------------------------------------------------------------
    # Tests 2 & 3: patient-level local ACL (user and group)
    # ------------------------------------------------------------------

    def testacl_local_patient_view_user_grant(self, *args, **kwargs):
        """Patient-level user ACL grants view access to all child series.
        Revoking the patient-level ACL denies access to the child series.
        """
        iserver, testgroup01, testuser01 = self.setupTestAuth(
            testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

        server_acl = iserver.admin_create_acl(testgroup01, {'resource': '*', 'duration': 1})

        r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

        with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

            sleep(0.15)
            test_sx.model_patient.index()
            test_sx.parent.index()
            test_sx.index()

            self.clearSeriesTestAcl(test_sx)

            with self.getLimitedImageServer(
                    iserver, testuser01,
                    object_data={'description': 'Patient local ACL — user grant'}) as iserver_test:

                # No patient ACL — user must be denied
                try:
                    iserver_test.get_series(test_sx.pk)
                    self.fail(
                        'User retrieved series=%s without patient-level ACL.' % test_sx.pk)
                except ClientOperationError as err:
                    _d = getattr(err, 'details', {})
                    self.assertEqual(
                        _d.get(gcapi.STATUS_CODE), 403,
                        msg='Expected 403 (no patient ACL). Got: %s' % _d.get(gcapi.STATUS_CODE))

                # Admin creates patient-level user ACL
                testacl_patient = test_sx.model_patient.create_user_acl(testuser01, {
                    'View': True, 'Modify': False, 'Remove': False,
                    'CommentEdit': False, 'CommentView': False, 'ACL': False,
                })
                sleep(0.5)

                # Patient grant must propagate down to the child series
                try:
                    iserver_test.get_series(test_sx.pk)
                except ClientOperationError as err:
                    self.fail(
                        'Unable to retrieve child series=%s via patient-level user ACL=%s. '
                        'Error: "%s"' % (test_sx.pk, testacl_patient.pk, err))

                # Revoke patient ACL
                testacl_patient.delete()
                sleep(0.5)

                # Child series must now be denied
                try:
                    iserver_test.get_series(test_sx.pk)
                    self.fail(
                        'User retrieved child series=%s after patient-level ACL revoked.' % test_sx.pk)
                except ClientOperationError as err:
                    _d = getattr(err, 'details', {})
                    self.assertEqual(
                        _d.get(gcapi.STATUS_CODE), 403,
                        msg='Expected 403 after patient ACL revoked. Got: %s'
                            % _d.get(gcapi.STATUS_CODE))

    def testacl_local_patient_view_group_grant(self, *args, **kwargs):
        """Patient-level group ACL grants view access to all child series.
        Revoking the patient-level group ACL denies access to the child series.
        """
        iserver, testgroup01, testuser01 = self.setupTestAuth(
            testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

        server_acl = iserver.admin_create_acl(testgroup01, {'resource': '*', 'duration': 1})

        r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

        with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

            sleep(0.15)
            test_sx.model_patient.index()
            test_sx.parent.index()
            test_sx.index()

            # Clear both user and group ACLs at all resource levels to prevent
            # cross-test contamination from any prior test that may have left
            # local ACLs on these resources without cleaning up.
            for _acl in test_sx.model_patient.fetch_user_acl():
                _acl.delete()
            for _acl in test_sx.parent.fetch_user_acl():
                _acl.delete()
            for _acl in test_sx.fetch_user_acl():
                _acl.delete()
            for _acl in test_sx.model_patient.fetch_group_acl():
                _acl.delete()
            for _acl in test_sx.parent.fetch_group_acl():
                _acl.delete()
            for _acl in test_sx.fetch_group_acl():
                _acl.delete()

            with self.getLimitedImageServer(
                    iserver, testuser01,
                    object_data={'description': 'Patient local ACL — group grant'}) as iserver_test:

                # No patient group ACL — user must be denied
                try:
                    iserver_test.get_series(test_sx.pk)
                    self.fail(
                        'User retrieved series=%s without patient-level group ACL.' % test_sx.pk)
                except ClientOperationError as err:
                    _d = getattr(err, 'details', {})
                    self.assertEqual(
                        _d.get(gcapi.STATUS_CODE), 403,
                        msg='Expected 403 (no patient group ACL). Got: %s'
                            % _d.get(gcapi.STATUS_CODE))

                # Admin creates patient-level group ACL
                testacl_patient_grp = test_sx.model_patient.create_group_acl(testgroup01, {
                    'View': True, 'Modify': False, 'Remove': False,
                    'CommentEdit': False, 'CommentView': False, 'ACL': False,
                })
                sleep(0.5)

                # Patient grant must propagate down to the child series
                try:
                    iserver_test.get_series(test_sx.pk)
                except ClientOperationError as err:
                    self.fail(
                        'Unable to retrieve child series=%s via patient-level group ACL=%s. '
                        'Error: "%s"' % (test_sx.pk, testacl_patient_grp.pk, err))

                # Revoke patient group ACL
                testacl_patient_grp.delete()
                sleep(0.5)

                # Child series must now be denied
                try:
                    iserver_test.get_series(test_sx.pk)
                    self.fail(
                        'User retrieved child series=%s after patient-level group ACL revoked.'
                        % test_sx.pk)
                except ClientOperationError as err:
                    _d = getattr(err, 'details', {})
                    self.assertEqual(
                        _d.get(gcapi.STATUS_CODE), 403,
                        msg='Expected 403 after patient group ACL revoked. Got: %s'
                            % _d.get(gcapi.STATUS_CODE))
