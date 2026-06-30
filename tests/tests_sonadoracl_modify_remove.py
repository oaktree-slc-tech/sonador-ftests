import datetime, requests, logging, unittest
from time import sleep

from client import apisettings as gcapi
from client.utils.general import create_token
from client.errors import ClientOperationError

from sonador.helpers import response2filearchive
from sonador.apisettings import DCMHEADER_SERIES_DESCRIPTION

from sonador.test import SonadorBaseTestCase
from sonador.test.acl import AclBaseTestCase, \
    TESTGROUP01, TESTGROUP02, TESTGROUP03, \
    TESTUSER01, TESTUSER02, TESTUSER03

logger = logging.getLogger(__name__)


class SonadorModifyAclTests(AclBaseTestCase):
    """Functional tests for the 'modify' ACL permission.

    The modify permission gate is exercised via sx.modify(replace={...}), which
    sends a POST to /series/<id>/modify.  Orthanc enforces the ACL check before
    executing the operation.

    Coverage:
      - Global series policy:  deny (no flag) → grant → deny
      - Global study policy:   deny → grant → deny (child series modify)
      - Global patient policy: deny → grant → deny (child series modify)
      - Local series user ACL: deny → grant → deny
      - Local series group ACL: deny → grant → deny

    All tests use admin-staged NIH-CXR data and clean up via the admin server.
    """

    def tearDown(self):
        self.tearDownAcl()

    def _assert_modify_denied(self, iserver_test, sx, msg_prefix=''):
        """Assert that a modify attempt raises ClientOperationError with 403."""
        try:
            iserver_test.get_series(sx.pk).modify(
                replace={DCMHEADER_SERIES_DESCRIPTION: 'acl-modify-test'})
            self.fail('%sModify succeeded but should have been denied (403).' % msg_prefix)
        except ClientOperationError as err:
            _d = getattr(err, 'details', {})
            self.assertEqual(
                _d.get(gcapi.STATUS_CODE), 403,
                msg='%sExpected 403 on modify. Got: %s' % (msg_prefix, _d.get(gcapi.STATUS_CODE)))

    def _assert_modify_allowed(self, iserver_test, sx, msg_prefix='', admin_iserver=None):
        """Assert that a modify attempt succeeds (no ClientOperationError).

        When admin_iserver is provided the modified copy created by keep_source=True
        is deleted immediately, preventing orphaned series from accumulating on the server
        across test runs.  The original sx.pk is preserved for subsequent test steps.
        """
        try:
            r = iserver_test.get_series(sx.pk).modify(
                replace={DCMHEADER_SERIES_DESCRIPTION: 'acl-modify-test'},
                keep_source=True)
        except ClientOperationError as err:
            self.fail('%sModify failed despite modify permission granted. Error: %s'
                      % (msg_prefix, err))
        if admin_iserver is not None:
            try:
                new_pk = r.json().get('ID')
                if new_pk and new_pk != sx.pk:
                    admin_iserver.get_series(new_pk).delete()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Global policy: series-level modify
    # ------------------------------------------------------------------

    def testacl_global_series_modify_permission(self, *args, **kwargs):
        """Global series policy: deny → grant modify → deny.

        1. Limited user has view-only global series policy — modify must be denied.
        2. Admin updates policy to add modify=True — modify must succeed.
        3. Admin revokes modify — modify must be denied again.
        """
        iserver, testgroup01, testuser01 = self.setupTestAuth(
            testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

        with self.getLimitedImageServer(
                iserver, testuser01,
                object_data={'description': 'Global series modify test'}) as iserver_test:

            r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

            with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

                sleep(0.15)
                test_sx.index()

                # 1. View-only policy — modify must be denied
                testacl = iserver.admin_create_acl(testgroup01, {
                    'resource': 'series=%s' % test_sx.pk,
                    'view': True, 'modify': False, 'duration': 1,
                })
                self._assert_modify_denied(iserver_test, test_sx,
                                           msg_prefix='[view-only] ')

                # 2. Grant modify
                testacl.update({'modify': True})
                testacl = iserver.get_acl(testacl.pk)
                sleep(0.5)
                self._assert_modify_allowed(iserver_test, test_sx,
                                            msg_prefix='[modify granted] ',
                                            admin_iserver=iserver)

                # 3. Revoke modify
                testacl.update({'modify': False})
                testacl = iserver.get_acl(testacl.pk)
                sleep(0.5)
                self._assert_modify_denied(iserver_test, test_sx,
                                           msg_prefix='[modify revoked] ')

    # ------------------------------------------------------------------
    # Global policy: study-level modify (propagates to child series)
    # ------------------------------------------------------------------

    def testacl_global_study_modify_permission(self, *args, **kwargs):
        """Global study policy: modify permission propagates to child series."""
        iserver, testgroup01, testuser01 = self.setupTestAuth(
            testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

        with self.getLimitedImageServer(
                iserver, testuser01,
                object_data={'description': 'Global study modify test'}) as iserver_test:

            r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

            with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

                sleep(0.15)
                test_sx.parent.index()
                test_sx.index()

                # 1. View-only study policy — child series modify must be denied
                testacl = iserver.admin_create_acl(testgroup01, {
                    'resource': 'study=%s' % test_sx.parent.pk,
                    'view': True, 'modify': False, 'duration': 1,
                })
                self._assert_modify_denied(iserver_test, test_sx,
                                           msg_prefix='[study view-only] ')

                # 2. Grant modify at study level
                testacl.update({'modify': True})
                testacl = iserver.get_acl(testacl.pk)
                sleep(0.5)
                self._assert_modify_allowed(iserver_test, test_sx,
                                            msg_prefix='[study modify granted] ',
                                            admin_iserver=iserver)

                # 3. Revoke
                testacl.update({'modify': False})
                testacl = iserver.get_acl(testacl.pk)
                sleep(0.5)
                self._assert_modify_denied(iserver_test, test_sx,
                                           msg_prefix='[study modify revoked] ')

    # ------------------------------------------------------------------
    # Global policy: patient-level modify (propagates to all children)
    # ------------------------------------------------------------------

    def testacl_global_patient_modify_permission(self, *args, **kwargs):
        """Global patient policy: modify permission propagates to all child series."""
        iserver, testgroup01, testuser01 = self.setupTestAuth(
            testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

        with self.getLimitedImageServer(
                iserver, testuser01,
                object_data={'description': 'Global patient modify test'}) as iserver_test:

            r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

            with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

                sleep(0.15)
                test_sx.model_patient.index()
                test_sx.parent.index()
                test_sx.index()

                # 1. View-only patient policy — child series modify must be denied
                testacl = iserver.admin_create_acl(testgroup01, {
                    'resource': 'patient=%s' % test_sx.model_patient.pk,
                    'view': True, 'modify': False, 'duration': 1,
                })
                self._assert_modify_denied(iserver_test, test_sx,
                                           msg_prefix='[patient view-only] ')

                # 2. Grant modify at patient level
                testacl.update({'modify': True})
                testacl = iserver.get_acl(testacl.pk)
                sleep(0.5)
                self._assert_modify_allowed(iserver_test, test_sx,
                                            msg_prefix='[patient modify granted] ',
                                            admin_iserver=iserver)

                # 3. Revoke
                testacl.update({'modify': False})
                testacl = iserver.get_acl(testacl.pk)
                sleep(0.5)
                self._assert_modify_denied(iserver_test, test_sx,
                                           msg_prefix='[patient modify revoked] ')

    # ------------------------------------------------------------------
    # Local user ACL: series-level modify
    # ------------------------------------------------------------------

    def testacl_local_series_modify_user_acl(self, *args, **kwargs):
        """Local series user ACL: Modify=False → Modify=True → delete ACL (denied)."""
        iserver, testgroup01, testuser01 = self.setupTestAuth(
            testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

        # Server-level access (no resource permissions)
        server_acl = iserver.admin_create_acl(testgroup01, {'resource': '*', 'duration': 1})

        with self.getLimitedImageServer(
                iserver, testuser01,
                object_data={'description': 'Local series user ACL modify test'}) as iserver_test:

            r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

            with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

                sleep(0.15)
                test_sx.model_patient.index()
                test_sx.parent.index()
                test_sx.index()
                self.clearSeriesTestAcl(test_sx)

                # 1. Local ACL with View=True, Modify=False — modify must be denied
                testacl_sx = test_sx.create_user_acl(testuser01, {
                    'View': True, 'Modify': False, 'Remove': False,
                    'CommentEdit': False, 'CommentView': False, 'ACL': False,
                })
                sleep(0.5)
                self._assert_modify_denied(iserver_test, test_sx,
                                           msg_prefix='[local user ACL, Modify=False] ')

                # 2. Update local ACL to grant Modify=True.
                # Send all six fields to rule out any server-side backfill issue
                # (partial update via {'Modify': True} alone could leave other fields
                # at unexpected defaults if the PUT handler backfills from form
                # defaults rather than the existing row).
                testacl_sx.update({
                    'View': True, 'Modify': True, 'Remove': False,
                    'CommentView': False, 'CommentEdit': False, 'ACL': False,
                })
                sleep(0.5)
                _diag_acl = test_sx.get_user_acl(testacl_sx.pk)
                logger.debug('[diag] series user ACL after Modify update: %s',
                             _diag_acl._objectdata)
                self._assert_modify_allowed(iserver_test, test_sx,
                                            msg_prefix='[local user ACL, Modify=True] ',
                                            admin_iserver=iserver)

                # 3. Remove local ACL — modify must be denied
                testacl_sx.delete()
                sleep(0.5)
                self._assert_modify_denied(iserver_test, test_sx,
                                           msg_prefix='[local user ACL deleted] ')

    # ------------------------------------------------------------------
    # Local group ACL: series-level modify
    # ------------------------------------------------------------------

    def testacl_local_series_modify_group_acl(self, *args, **kwargs):
        """Local series group ACL: Modify=False → Modify=True → delete ACL (denied)."""
        iserver, testgroup01, testuser01 = self.setupTestAuth(
            testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

        server_acl = iserver.admin_create_acl(testgroup01, {'resource': '*', 'duration': 1})

        with self.getLimitedImageServer(
                iserver, testuser01,
                object_data={'description': 'Local series group ACL modify test'}) as iserver_test:

            r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

            with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

                sleep(0.15)
                test_sx.model_patient.index()
                test_sx.parent.index()
                test_sx.index()

                for _acl in test_sx.fetch_group_acl():
                    _acl.delete()

                # 1. Local group ACL: View=True, Modify=False
                testacl_sx_grp = test_sx.create_group_acl(testgroup01, {
                    'View': True, 'Modify': False, 'Remove': False,
                    'CommentEdit': False, 'CommentView': False, 'ACL': False,
                })
                sleep(0.5)
                self._assert_modify_denied(iserver_test, test_sx,
                                           msg_prefix='[local group ACL, Modify=False] ')

                # 2. Grant Modify=True via group ACL — send all six fields (see user ACL test comment)
                testacl_sx_grp.update({
                    'View': True, 'Modify': True, 'Remove': False,
                    'CommentView': False, 'CommentEdit': False, 'ACL': False,
                })
                sleep(0.5)
                _diag_acl_grp = test_sx.get_group_acl(testacl_sx_grp.pk)
                logger.debug('[diag] series group ACL after Modify update: %s',
                             _diag_acl_grp._objectdata)
                self._assert_modify_allowed(iserver_test, test_sx,
                                            msg_prefix='[local group ACL, Modify=True] ',
                                            admin_iserver=iserver)

                # 3. Remove group ACL
                testacl_sx_grp.delete()
                sleep(0.5)
                self._assert_modify_denied(iserver_test, test_sx,
                                           msg_prefix='[local group ACL deleted] ')


class SonadorRemoveAclTests(AclBaseTestCase):
    """Functional tests for the 'remove' ACL permission.

    The remove permission gate is exercised via sx.delete(), which sends a DELETE
    to /series/<id>.  Each test uploads a fresh series (admin), attempts delete as
    the limited user, then grants remove and verifies the delete succeeds.  Because
    the series is consumed by the delete, there is no revoke-after step — we verify
    instead that a second upload followed by a grant-then-delete cycle works.

    Coverage:
      - Global series policy: deny → grant → delete succeeds
      - Global study policy:  deny → grant → delete of child series succeeds
      - Global patient policy: deny → grant → delete of child series succeeds
      - Local series user ACL: deny → grant → delete succeeds
      - Local series group ACL: deny → grant → delete succeeds
    """

    def tearDown(self):
        self.tearDownAcl()

    def _upload_fresh_series(self, iserver, file_index=4):
        """Upload a fresh NIH-CXR scratch series as admin and return the series reference."""
        from cli import acl as aclapi
        from cli.acl import NihCxrAclTestData as AclTestData
        test_dcm = AclTestData._dcmread_testfile(
            aclapi.NIH_ACL_TEST00, aclapi.NIH_ACL_TESTFILE04,
            test_ts=datetime.datetime.utcnow())
        AclTestData._upload_dcmfile(iserver, test_dcm, fetch_sx=False)
        sx = AclTestData._fetch_sx(iserver, test_dcm)
        sleep(0.15)
        sx.model_patient.index()
        sx.parent.index()
        sx.index()
        return sx

    def _assert_delete_denied(self, iserver_test, sx, msg_prefix=''):
        """Assert that a delete attempt raises ClientOperationError with 403."""
        try:
            iserver_test.get_series(sx.pk).delete()
            self.fail('%sDelete succeeded but should have been denied (403).' % msg_prefix)
        except ClientOperationError as err:
            _d = getattr(err, 'details', {})
            self.assertEqual(
                _d.get(gcapi.STATUS_CODE), 403,
                msg='%sExpected 403 on delete. Got: %s' % (msg_prefix, _d.get(gcapi.STATUS_CODE)))

    def _assert_delete_allowed(self, iserver_test, sx, msg_prefix=''):
        """Assert that a delete attempt succeeds (no ClientOperationError)."""
        try:
            iserver_test.get_series(sx.pk).delete()
        except ClientOperationError as err:
            _d = getattr(err, 'details', {})
            self.fail('%sDelete failed despite remove permission granted. '
                      'Status: %s. Error: %s' % (msg_prefix, _d.get(gcapi.STATUS_CODE), err))

    # ------------------------------------------------------------------
    # Global policy: series-level remove
    # ------------------------------------------------------------------

    def testacl_global_series_remove_permission(self, *args, **kwargs):
        """Global series policy: deny remove → grant remove → delete succeeds."""
        iserver, testgroup01, testuser01 = self.setupTestAuth(
            testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

        with self.getLimitedImageServer(
                iserver, testuser01,
                object_data={'description': 'Global series remove test'}) as iserver_test:

            # Stage series A — used for the deny assertion
            sx_a = self._upload_fresh_series(iserver)
            try:
                testacl = iserver.admin_create_acl(testgroup01, {
                    'resource': 'series=%s' % sx_a.pk,
                    'view': True, 'remove': False, 'duration': 1,
                })
                self._assert_delete_denied(iserver_test, sx_a,
                                           msg_prefix='[view-only, no remove] ')
            finally:
                sx_a.delete()

            # Stage series B — used for the grant assertion
            sx_b = self._upload_fresh_series(iserver)
            testacl2 = iserver.admin_create_acl(testgroup01, {
                'resource': 'series=%s' % sx_b.pk,
                'view': True, 'remove': True, 'duration': 1,
            })
            self._assert_delete_allowed(iserver_test, sx_b,
                                        msg_prefix='[remove granted] ')
            # sx_b is now gone — no cleanup needed

    # ------------------------------------------------------------------
    # Global policy: study-level remove
    # ------------------------------------------------------------------

    def testacl_global_study_remove_permission(self, *args, **kwargs):
        """Global study policy: remove permission allows deletion of child series."""
        iserver, testgroup01, testuser01 = self.setupTestAuth(
            testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

        with self.getLimitedImageServer(
                iserver, testuser01,
                object_data={'description': 'Global study remove test'}) as iserver_test:

            # Series A: view-only study policy — remove must be denied
            sx_a = self._upload_fresh_series(iserver)
            try:
                iserver.admin_create_acl(testgroup01, {
                    'resource': 'study=%s' % sx_a.parent.pk,
                    'view': True, 'remove': False, 'duration': 1,
                })
                self._assert_delete_denied(iserver_test, sx_a,
                                           msg_prefix='[study view-only] ')
            finally:
                sx_a.delete()

            # Series B: study remove granted — child series delete must succeed
            sx_b = self._upload_fresh_series(iserver)
            iserver.admin_create_acl(testgroup01, {
                'resource': 'study=%s' % sx_b.parent.pk,
                'view': True, 'remove': True, 'duration': 1,
            })
            self._assert_delete_allowed(iserver_test, sx_b,
                                        msg_prefix='[study remove granted] ')

    # ------------------------------------------------------------------
    # Global policy: patient-level remove
    # ------------------------------------------------------------------

    def testacl_global_patient_remove_permission(self, *args, **kwargs):
        """Global patient policy: remove permission allows deletion of child series."""
        iserver, testgroup01, testuser01 = self.setupTestAuth(
            testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

        with self.getLimitedImageServer(
                iserver, testuser01,
                object_data={'description': 'Global patient remove test'}) as iserver_test:

            # Series A: patient view-only — remove must be denied
            sx_a = self._upload_fresh_series(iserver)
            try:
                iserver.admin_create_acl(testgroup01, {
                    'resource': 'patient=%s' % sx_a.model_patient.pk,
                    'view': True, 'remove': False, 'duration': 1,
                })
                self._assert_delete_denied(iserver_test, sx_a,
                                           msg_prefix='[patient view-only] ')
            finally:
                sx_a.delete()

            # Series B: patient remove granted
            sx_b = self._upload_fresh_series(iserver)
            iserver.admin_create_acl(testgroup01, {
                'resource': 'patient=%s' % sx_b.model_patient.pk,
                'view': True, 'remove': True, 'duration': 1,
            })
            self._assert_delete_allowed(iserver_test, sx_b,
                                        msg_prefix='[patient remove granted] ')

    # ------------------------------------------------------------------
    # Local user ACL: series-level remove
    # ------------------------------------------------------------------

    def testacl_local_series_remove_user_acl(self, *args, **kwargs):
        """Local series user ACL: Remove=False → Remove=True → delete succeeds."""
        iserver, testgroup01, testuser01 = self.setupTestAuth(
            testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

        server_acl = iserver.admin_create_acl(testgroup01, {'resource': '*', 'duration': 1})

        with self.getLimitedImageServer(
                iserver, testuser01,
                object_data={'description': 'Local series user ACL remove test'}) as iserver_test:

            # Series A: local ACL with Remove=False — delete must be denied
            sx_a = self._upload_fresh_series(iserver)
            self.clearSeriesTestAcl(sx_a)
            try:
                testacl_a = sx_a.create_user_acl(testuser01, {
                    'View': True, 'Modify': False, 'Remove': False,
                    'CommentEdit': False, 'CommentView': False, 'ACL': False,
                })
                sleep(0.5)
                self._assert_delete_denied(iserver_test, sx_a,
                                           msg_prefix='[local user ACL, Remove=False] ')
                testacl_a.delete()
            finally:
                sx_a.delete()

            # Series B: local ACL with Remove=True — delete must succeed
            sx_b = self._upload_fresh_series(iserver)
            self.clearSeriesTestAcl(sx_b)
            sx_b.create_user_acl(testuser01, {
                'View': True, 'Modify': False, 'Remove': True,
                'CommentEdit': False, 'CommentView': False, 'ACL': False,
            })
            sleep(0.5)
            self._assert_delete_allowed(iserver_test, sx_b,
                                        msg_prefix='[local user ACL, Remove=True] ')
            # sx_b deleted by the assertion above

    # ------------------------------------------------------------------
    # Local group ACL: series-level remove
    # ------------------------------------------------------------------

    def testacl_local_series_remove_group_acl(self, *args, **kwargs):
        """Local series group ACL: Remove=False → Remove=True → delete succeeds."""
        iserver, testgroup01, testuser01 = self.setupTestAuth(
            testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

        server_acl = iserver.admin_create_acl(testgroup01, {'resource': '*', 'duration': 1})

        with self.getLimitedImageServer(
                iserver, testuser01,
                object_data={'description': 'Local series group ACL remove test'}) as iserver_test:

            # Series A: local group ACL Remove=False — delete must be denied
            sx_a = self._upload_fresh_series(iserver)
            for _acl in sx_a.fetch_group_acl():
                _acl.delete()
            try:
                testacl_a = sx_a.create_group_acl(testgroup01, {
                    'View': True, 'Modify': False, 'Remove': False,
                    'CommentEdit': False, 'CommentView': False, 'ACL': False,
                })
                sleep(0.5)
                self._assert_delete_denied(iserver_test, sx_a,
                                           msg_prefix='[local group ACL, Remove=False] ')
                testacl_a.delete()
            finally:
                sx_a.delete()

            # Series B: local group ACL Remove=True — delete must succeed
            sx_b = self._upload_fresh_series(iserver)
            for _acl in sx_b.fetch_group_acl():
                _acl.delete()
            sx_b.create_group_acl(testgroup01, {
                'View': True, 'Modify': False, 'Remove': True,
                'CommentEdit': False, 'CommentView': False, 'ACL': False,
            })
            sleep(0.5)
            self._assert_delete_allowed(iserver_test, sx_b,
                                        msg_prefix='[local group ACL, Remove=True] ')
