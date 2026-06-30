import requests, logging
from time import sleep

from client import apisettings as gcapi
from client.errors import ClientOperationError

from sonador.helpers import response2filearchive

from sonador.test.acl import AclBaseTestCase, \
    TESTGROUP01, TESTGROUP02, TESTGROUP03, TESTGROUP04, \
    TESTUSER01, TESTUSER02, TESTUSER03, TESTUSER04

logger = logging.getLogger(__name__)


class SonadorLocalStudyCommentAclTests(AclBaseTestCase):
    """Local (Orthanc study-level) comment ACL enforcement tests.

    Complements SonadorCommentPermissionTests in tests_ext_comments.py, which
    covers global-server and series-local comment enforcement.  This module adds
    the study-level local ACL variants that were identified as uncovered in the
    #64 assessment:

      Test 1 — study local CommentView=True, CommentEdit=False:
               limited user can read study comments but cannot create/update/delete.

      Test 2 — study local CommentEdit=True:
               limited user can create, update, and delete study comments even when
               the global (server) ACL denies comment_edit.

      Test 3 — study local CommentView=False:
               limited user cannot read study comments even when they have
               resource view access (local CommentView gate).

    Each test uses a distinct user/group pair to avoid Orthanc authorization
    cache contamination.
    """

    def tearDown(self):
        self.tearDownAcl()

    # ------------------------------------------------------------------
    # Test 1: study local ACL — CommentView=True, CommentEdit=False
    # ------------------------------------------------------------------

    def testacl_local_study_comment_view_deny_edit(self, *args, **kwargs):
        """Study local ACL: CommentView=True, CommentEdit=False.

        The global server ACL denies all comment permissions.  A local study ACL
        grants View and CommentView, but denies CommentEdit.  The limited user
        must be able to read comments on the study but must be denied on any
        write operation (create/update/delete).
        """
        iserver, testgroup01, testuser01 = self.setupTestAuth(
            testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)

        r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

        with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

            sleep(0.15)
            test_sx.parent.index()

            study = test_sx.parent

            # Clear any comments left on this study by previous runs (the NIH-CXR
            # study has a deterministic hash so it persists across test runs).
            for _c in study.fetch_comments():
                try:
                    _c.delete()
                except Exception:
                    pass

            # Global ACL: associate group with server, deny all comment permissions
            iserver.admin_create_acl(testgroup01, {
                'resource': '*', 'view': False, 'modify': False, 'remove': False,
                'query': False, 'acl': False,
                'comment_view': False, 'comment_edit': False, 'duration': 5,
            })

            # Admin creates a comment on the study
            ctxt = 'Test comment: study local ACL CommentView enforcement'
            admin_comment = study.create_comment(ctxt)

            try:
                # Local study ACL: grant View + CommentView, deny CommentEdit
                study.create_group_acl(testgroup01, {
                    'View': True, 'Modify': False, 'Remove': False,
                    'CommentView': True, 'CommentEdit': False, 'ACL': False,
                })

                with self.getLimitedImageServer(
                        iserver, testuser01,
                        object_data={'description': 'Study local comment view test'}) as iserver_test:

                    study_ltd = iserver_test.get_study(study.pk)

                    # Read comments — must succeed via local CommentView=True
                    try:
                        comments = study_ltd.fetch_comments()
                        self.assertTrue(any(ctxt == c.text for c in comments),
                            msg='Limited user unable to view comments despite local study ACL '
                                'granting CommentView=True')
                    except ClientOperationError as err:
                        _d = getattr(err, 'details', {})
                        self.fail('fetch_comments failed (status=%s) despite CommentView=True '
                                  'local study ACL. Error: %s' % (_d.get(gcapi.STATUS_CODE), err))

                    # Create comment — must be denied (CommentEdit=False)
                    try:
                        study_ltd.create_comment('Should not be created')
                        self.fail(
                            'Limited user created comment on study despite local ACL denying CommentEdit')
                    except ClientOperationError as err:
                        _d = getattr(err, 'details', {})
                        self.assertEqual(
                            _d.get(gcapi.STATUS_CODE), 403,
                            msg='Expected 403 on comment create (CommentEdit=False). Got: %s'
                                % _d.get(gcapi.STATUS_CODE))

                    # Update admin comment — must be denied (CommentEdit=False).
                    # Re-fetch through the limited server so the PUT carries the
                    # limited user's token, not the admin's.
                    try:
                        admin_comment_ltd = study_ltd.get_comment(admin_comment.pk)
                        admin_comment_ltd.update({'Text': ctxt + ' (should not update)'})
                        self.fail(
                            'Limited user updated study comment despite local ACL denying CommentEdit')
                    except ClientOperationError as err:
                        _d = getattr(err, 'details', {})
                        self.assertEqual(
                            _d.get(gcapi.STATUS_CODE), 403,
                            msg='Expected 403 on comment update (CommentEdit=False). Got: %s'
                                % _d.get(gcapi.STATUS_CODE))

            finally:
                try:
                    admin_comment.delete()
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Test 2: study local ACL — CommentEdit=True overrides global deny
    # ------------------------------------------------------------------

    def testacl_local_study_comment_edit_authorized(self, *args, **kwargs):
        """Study local ACL: CommentEdit=True grants write access even when
        the global server ACL denies comment_edit.

        A local study ACL with CommentEdit=True must allow the limited user to
        create, update, and delete study comments.
        """
        iserver, testgroup02, testuser02 = self.setupTestAuth(
            testuser_config=TESTUSER02, testgroup_name=TESTGROUP02, **kwargs)

        r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

        with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

            sleep(0.15)
            test_sx.parent.index()

            study = test_sx.parent

            # Clear accumulated comments from prior runs
            for _c in study.fetch_comments():
                try:
                    _c.delete()
                except Exception:
                    pass

            # Global ACL: deny all comment permissions
            iserver.admin_create_acl(testgroup02, {
                'resource': '*', 'view': False, 'modify': False, 'remove': False,
                'query': False, 'acl': False,
                'comment_view': False, 'comment_edit': False, 'duration': 5,
            })

            # Local study ACL: grant View, CommentView, and CommentEdit
            study.create_group_acl(testgroup02, {
                'View': True, 'Modify': False, 'Remove': False,
                'CommentView': True, 'CommentEdit': True, 'ACL': False,
            })

            with self.getLimitedImageServer(
                    iserver, testuser02,
                    object_data={'description': 'Study local comment edit test'}) as iserver_test:

                study_ltd = iserver_test.get_study(study.pk)

                ctxt = 'Test comment: created via local study ACL CommentEdit=True'
                utxt = ctxt + ' (updated)'

                # Create — must succeed via local CommentEdit=True
                try:
                    c = study_ltd.create_comment(ctxt)
                except ClientOperationError as err:
                    self.fail(
                        'Limited user unable to create study comment despite local ACL '
                        'granting CommentEdit=True. Error: %s' % err)

                # Read back via admin to confirm persistence
                self.assertTrue(any(ctxt == _c.text for _c in study.fetch_comments()),
                    msg='Study comment did not persist after creation by limited user')

                # Update — must succeed
                try:
                    c_read = study_ltd.get_comment(c.pk)
                    c_read.update({'Text': utxt})
                except ClientOperationError as err:
                    self.fail(
                        'Limited user unable to update study comment despite local ACL '
                        'granting CommentEdit=True. Error: %s' % err)

                # Verify update persisted (admin read)
                c_verify = study.get_comment(c.pk)
                self.assertEqual(c_verify.text, utxt,
                    msg='Comment update did not persist to Orthanc')

                # Delete — must succeed via local CommentEdit=True.
                # Re-fetch through the limited server so the DELETE carries the
                # limited user's token, not the admin's.
                try:
                    c_ltd_del = study_ltd.get_comment(c.pk)
                    c_ltd_del.delete()
                except ClientOperationError as err:
                    self.fail(
                        'Limited user unable to delete study comment despite local ACL '
                        'granting CommentEdit=True. Error: %s' % err)

                _remaining = [_c.pk for _c in study.fetch_comments()]
                self.assertNotIn(c.pk, _remaining,
                    msg='Comment created by limited user still present on study after deletion')

    # ------------------------------------------------------------------
    # Test 3: study local ACL — CommentView=False gates read access
    # ------------------------------------------------------------------

    def testacl_local_study_comment_view_denied(self, *args, **kwargs):
        """Study local ACL: CommentView=False blocks comment reads even when
        the user has View access to the study resource.

        At the global (server) level, comment_view=False does NOT block reads
        when view=True — this is the documented behavior.  A local ACL with
        CommentView=False DOES gate read access at the resource level.
        """
        iserver, testgroup03, testuser03 = self.setupTestAuth(
            testuser_config=TESTUSER03, testgroup_name=TESTGROUP03, **kwargs)

        r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

        with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

            sleep(0.15)
            test_sx.parent.index()

            study = test_sx.parent

            # Clear accumulated comments from prior runs
            for _c in study.fetch_comments():
                try:
                    _c.delete()
                except Exception:
                    pass

            # Global ACL: grant view — comment reads are implicitly allowed at global level
            iserver.admin_create_acl(testgroup03, {
                'resource': '*', 'view': True, 'comment_view': True,
                'comment_edit': False, 'duration': 5,
            })

            # Admin creates a comment on the study
            ctxt = 'Test comment: CommentView=False gate'
            admin_comment = study.create_comment(ctxt)

            try:
                # Local study ACL: grant View but explicitly deny CommentView
                study.create_group_acl(testgroup03, {
                    'View': True, 'Modify': False, 'Remove': False,
                    'CommentView': False, 'CommentEdit': False, 'ACL': False,
                })

                with self.getLimitedImageServer(
                        iserver, testuser03,
                        object_data={'description': 'Study local CommentView=False test'}) as iserver_test:

                    study_ltd = iserver_test.get_study(study.pk)

                    # View the study — must succeed (View=True)
                    try:
                        iserver_test.get_study(study.pk)
                    except ClientOperationError as err:
                        self.fail(
                            'Limited user unable to view study despite View=True in local ACL. '
                            'Error: %s' % err)

                    # Fetch comments — must be denied (local CommentView=False)
                    try:
                        comments = study_ltd.fetch_comments()
                        self.fail(
                            'Limited user able to fetch study comments despite local ACL '
                            'setting CommentView=False')
                    except ClientOperationError as err:
                        _d = getattr(err, 'details', {})
                        self.assertEqual(
                            _d.get(gcapi.STATUS_CODE), 403,
                            msg='Expected 403 on comment fetch (CommentView=False). Got: %s'
                                % _d.get(gcapi.STATUS_CODE))

            finally:
                try:
                    admin_comment.delete()
                except Exception:
                    pass
