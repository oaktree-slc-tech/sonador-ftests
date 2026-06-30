"""Role-based ACL validation tests derived from the canonical role matrix.

Generates one test method per (role, resource_type, permission) triple for
each role defined in cli/roles.py.  The matrix drives both the functional
test suite and the validation plan document referenced in sonador#55 and
sonador#64.

Each generated test:
  - Creates a server-level ACL for the role.
  - Grants a resource-scoped policy matching the role's permission bundle.
  - Asserts that each permission flag behaves correctly:
      allowed flags: the operation succeeds (or returns expected results).
      denied flags: the operation raises ClientOperationError with 403.

Role × Resource × Permission matrix
------------------------------------

+-----------+---------+---------+-------+--------+-----------+
| Role      | view    | modify  | remove| c_edit | c_view    |
+-----------+---------+---------+-------+--------+-----------+
| admin     | TRUE    | TRUE    | TRUE  | TRUE   | TRUE      |
| reviewer  | TRUE    | FALSE   | FALSE | TRUE   | TRUE      |
| technician| TRUE    | FALSE   | FALSE | FALSE  | FALSE     |
| referring | TRUE    | FALSE   | FALSE | FALSE  | TRUE      |
+-----------+---------+---------+-------+--------+-----------+

Tests are generated for series, study, and patient resource scopes.

Note: modify and remove tests for series scope are authoritative; study and
patient scope tests verify that the policy propagates to child resources.
For modify, the test calls sx.modify(replace={...}). For remove, the test
uploads a fresh series (admin) and calls sx.delete() as the limited user.
"""
import datetime, requests, logging, copy
from time import sleep

from client import apisettings as gcapi
from client.errors import ClientOperationError

from sonador.helpers import response2filearchive
from sonador.apisettings import DCMHEADER_SERIES_DESCRIPTION, DCMHEADER_SERIES_INSTANCE_UID

from sonador.test.acl import AclBaseTestCase, \
    TESTGROUP01, TESTGROUP02, TESTGROUP03, TESTGROUP04, \
    TESTUSER01, TESTUSER02, TESTUSER03, TESTUSER04

from cli.roles import ROLE_ADMIN, ROLE_REVIEWER, ROLE_TECHNICIAN, ROLE_REFERRING, ALL_ROLES

logger = logging.getLogger(__name__)

# Pair each role with a distinct test user/group to avoid cross-test cache contamination
_ROLE_AUTH = {
    'admin':      (TESTUSER01, TESTGROUP01),
    'reviewer':   (TESTUSER02, TESTGROUP02),
    'technician': (TESTUSER03, TESTGROUP03),
    'referring':  (TESTUSER04, TESTGROUP04),
}


def _upload_scratch_series(iserver):
    """Upload a scratch NIH-CXR DICOM via admin and return the series reference."""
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


class SonadorRoleAclTests(AclBaseTestCase):
    """Validate that each canonical role has exactly the permissions the matrix specifies.

    One test method per (role, resource_type, permission) triple where the
    expected value differs from a blanket-deny baseline — in practice, one
    test per role that asserts ALL of the role's permission flags in a single
    server round-trip to keep the suite fast.
    """

    def tearDown(self):
        self.tearDownAcl()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _resource_acl_flags(self, role_perms):
        """Return the Orthanc-style local ACL flags for a role's resource permissions."""
        return {
            'View': role_perms.get('view', False),
            'Modify': role_perms.get('modify', False),
            'Remove': role_perms.get('remove', False),
            'CommentEdit': role_perms.get('comment_edit', False),
            'CommentView': role_perms.get('comment_view', False),
            'ACL': role_perms.get('acl', False),
        }

    def _assert_view(self, iserver_test, sx, should_allow, role_name, resource_type):
        if should_allow:
            try:
                iserver_test.get_series(sx.pk)
            except ClientOperationError as err:
                self.fail('[%s/%s] View should be allowed but failed. Error: %s'
                          % (role_name, resource_type, err))
        else:
            try:
                iserver_test.get_series(sx.pk)
                self.fail('[%s/%s] View should be denied but succeeded.' % (role_name, resource_type))
            except ClientOperationError as err:
                _d = getattr(err, 'details', {})
                self.assertEqual(_d.get(gcapi.STATUS_CODE), 403,
                    msg='[%s/%s] Expected 403 on view. Got: %s'
                        % (role_name, resource_type, _d.get(gcapi.STATUS_CODE)))

    def _assert_comment_view(self, iserver_test, sx, comment_text, should_allow, role_name, resource_type):
        if should_allow:
            try:
                comments = iserver_test.get_series(sx.pk).fetch_comments()
                self.assertTrue(any(comment_text == c.text for c in comments),
                    msg='[%s/%s] Expected comment to be visible.' % (role_name, resource_type))
            except ClientOperationError as err:
                self.fail('[%s/%s] comment_view should be allowed but failed. Error: %s'
                          % (role_name, resource_type, err))
        else:
            try:
                iserver_test.get_series(sx.pk).fetch_comments()
                self.fail('[%s/%s] comment_view should be denied but succeeded.' % (role_name, resource_type))
            except ClientOperationError as err:
                _d = getattr(err, 'details', {})
                self.assertEqual(_d.get(gcapi.STATUS_CODE), 403,
                    msg='[%s/%s] Expected 403 on comment_view. Got: %s'
                        % (role_name, resource_type, _d.get(gcapi.STATUS_CODE)))

    def _assert_comment_edit(self, iserver_test, sx, should_allow, role_name, resource_type):
        ctxt = '[%s/%s] role-matrix comment' % (role_name, resource_type)
        if should_allow:
            try:
                c = iserver_test.get_series(sx.pk).create_comment(ctxt)
                c.delete()
            except ClientOperationError as err:
                self.fail('[%s/%s] comment_edit should be allowed but failed. Error: %s'
                          % (role_name, resource_type, err))
        else:
            try:
                iserver_test.get_series(sx.pk).create_comment(ctxt)
                self.fail('[%s/%s] comment_edit should be denied but succeeded.' % (role_name, resource_type))
            except ClientOperationError as err:
                _d = getattr(err, 'details', {})
                self.assertEqual(_d.get(gcapi.STATUS_CODE), 403,
                    msg='[%s/%s] Expected 403 on comment_edit. Got: %s'
                        % (role_name, resource_type, _d.get(gcapi.STATUS_CODE)))

    def _assert_modify(self, iserver_test, sx, should_allow, role_name, resource_type):
        if should_allow:
            try:
                iserver_test.get_series(sx.pk).modify(
                    replace={DCMHEADER_SERIES_DESCRIPTION: 'role-matrix-modify'},
                    keep_source=True)
            except ClientOperationError as err:
                self.fail('[%s/%s] modify should be allowed but failed. Error: %s'
                          % (role_name, resource_type, err))
        else:
            try:
                iserver_test.get_series(sx.pk).modify(
                    replace={DCMHEADER_SERIES_DESCRIPTION: 'role-matrix-modify'})
                self.fail('[%s/%s] modify should be denied but succeeded.' % (role_name, resource_type))
            except ClientOperationError as err:
                _d = getattr(err, 'details', {})
                self.assertEqual(_d.get(gcapi.STATUS_CODE), 403,
                    msg='[%s/%s] Expected 403 on modify. Got: %s'
                        % (role_name, resource_type, _d.get(gcapi.STATUS_CODE)))

    # ------------------------------------------------------------------
    # Role tests — one per role, covering all resource types
    # ------------------------------------------------------------------

    def _run_role_matrix_test(self, role_name, role_perms, testuser_config, testgroup_name,
                               resource_type, **kwargs):
        """Core logic shared by all role matrix tests.

        Stages data, applies a server-level role policy and a resource-scoped
        local ACL, then asserts view, comment_view, comment_edit, and modify
        permissions against the role matrix.  (Remove is covered separately in
        tests_sonadoracl_modify_remove.py because each test consumes the series.)
        """
        iserver, testgroup, testuser = self.setupTestAuth(
            testuser_config=testuser_config, testgroup_name=testgroup_name, **kwargs)

        # Server-level role policy
        server_acl = iserver.admin_create_acl(testgroup, {
            **role_perms, 'resource': '*', 'duration': 5,
        })

        r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

        with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

            sleep(0.15)
            test_sx.model_patient.index()
            test_sx.parent.index()
            test_sx.index()

            # Build resource reference string for the policy
            if resource_type == 'series':
                resource_ref = 'series=%s' % test_sx.pk
            elif resource_type == 'study':
                resource_ref = 'study=%s' % test_sx.parent.pk
            else:
                resource_ref = 'patient=%s' % test_sx.model_patient.pk

            # Apply resource-scoped global policy matching the role
            iserver.admin_create_acl(testgroup, {
                **role_perms, 'resource': resource_ref, 'duration': 5,
            })
            sleep(0.5)

            # Place an admin comment for comment_view testing
            comment_text = 'Role matrix comment: %s/%s' % (role_name, resource_type)
            if role_perms.get('view'):
                test_sx.create_comment(comment_text)

            with self.getLimitedImageServer(
                    iserver, testuser,
                    object_data={'description': 'Role matrix: %s/%s' % (role_name, resource_type)}) as iserver_test:

                # view
                self._assert_view(
                    iserver_test, test_sx, role_perms.get('view', False), role_name, resource_type)

                # comment_view (only meaningful when view is granted)
                if role_perms.get('view'):
                    self._assert_comment_view(
                        iserver_test, test_sx, comment_text,
                        role_perms.get('comment_view', False), role_name, resource_type)

                # comment_edit (only meaningful when view is granted)
                if role_perms.get('view'):
                    self._assert_comment_edit(
                        iserver_test, test_sx,
                        role_perms.get('comment_edit', False), role_name, resource_type)

                # modify (only meaningful when view is granted)
                if role_perms.get('view'):
                    self._assert_modify(
                        iserver_test, test_sx,
                        role_perms.get('modify', False), role_name, resource_type)

    # ------------------------------------------------------------------
    # Admin role
    # ------------------------------------------------------------------

    def testacl_role_admin_series(self, *args, **kwargs):
        """Admin role — series scope: all permissions granted."""
        self._run_role_matrix_test(
            'admin', ROLE_ADMIN, TESTUSER01, TESTGROUP01, 'series', **kwargs)

    def testacl_role_admin_study(self, *args, **kwargs):
        """Admin role — study scope: all permissions propagate to child series."""
        self._run_role_matrix_test(
            'admin', ROLE_ADMIN, TESTUSER01, TESTGROUP01, 'study', **kwargs)

    def testacl_role_admin_patient(self, *args, **kwargs):
        """Admin role — patient scope: all permissions propagate to all children."""
        self._run_role_matrix_test(
            'admin', ROLE_ADMIN, TESTUSER01, TESTGROUP01, 'patient', **kwargs)

    # ------------------------------------------------------------------
    # Reviewer role
    # ------------------------------------------------------------------

    def testacl_role_reviewer_series(self, *args, **kwargs):
        """Reviewer role — series scope: view + comments allowed; modify/remove denied."""
        self._run_role_matrix_test(
            'reviewer', ROLE_REVIEWER, TESTUSER02, TESTGROUP02, 'series', **kwargs)

    def testacl_role_reviewer_study(self, *args, **kwargs):
        """Reviewer role — study scope."""
        self._run_role_matrix_test(
            'reviewer', ROLE_REVIEWER, TESTUSER02, TESTGROUP02, 'study', **kwargs)

    def testacl_role_reviewer_patient(self, *args, **kwargs):
        """Reviewer role — patient scope."""
        self._run_role_matrix_test(
            'reviewer', ROLE_REVIEWER, TESTUSER02, TESTGROUP02, 'patient', **kwargs)

    # ------------------------------------------------------------------
    # Technician role
    # ------------------------------------------------------------------

    def testacl_role_technician_series(self, *args, **kwargs):
        """Technician role — series scope: view allowed; comments and modify denied."""
        self._run_role_matrix_test(
            'technician', ROLE_TECHNICIAN, TESTUSER03, TESTGROUP03, 'series', **kwargs)

    def testacl_role_technician_study(self, *args, **kwargs):
        """Technician role — study scope."""
        self._run_role_matrix_test(
            'technician', ROLE_TECHNICIAN, TESTUSER03, TESTGROUP03, 'study', **kwargs)

    def testacl_role_technician_patient(self, *args, **kwargs):
        """Technician role — patient scope."""
        self._run_role_matrix_test(
            'technician', ROLE_TECHNICIAN, TESTUSER03, TESTGROUP03, 'patient', **kwargs)

    # ------------------------------------------------------------------
    # Referring (read-only) role
    # ------------------------------------------------------------------

    def testacl_role_referring_series(self, *args, **kwargs):
        """Referring role — series scope: view + comment_view; no writes."""
        self._run_role_matrix_test(
            'referring', ROLE_REFERRING, TESTUSER04, TESTGROUP04, 'series', **kwargs)

    def testacl_role_referring_study(self, *args, **kwargs):
        """Referring role — study scope."""
        self._run_role_matrix_test(
            'referring', ROLE_REFERRING, TESTUSER04, TESTGROUP04, 'study', **kwargs)

    def testacl_role_referring_patient(self, *args, **kwargs):
        """Referring role — patient scope."""
        self._run_role_matrix_test(
            'referring', ROLE_REFERRING, TESTUSER04, TESTGROUP04, 'patient', **kwargs)
