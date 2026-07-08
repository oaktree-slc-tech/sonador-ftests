import requests, logging
from time import sleep

from client import apisettings as gcapi
from client.errors import ClientOperationError

from sonador.helpers import response2filearchive
from sonador.apisettings.worklists import SONADOR_WORKLIST_STATUS_SCHEDULED

from sonador.test.acl import AclBaseTestCase, \
    TESTGROUP01, TESTGROUP02, \
    TESTUSER01, TESTUSER02

logger = logging.getLogger(__name__)


class SonadorWorklistSecurityTests(AclBaseTestCase):
    """Security integration tests for worklist reassignment.

    Open checkbox in Secure Resource Sharing & Worklists milestone (SN MS2):

      'Demonstrate that a user no longer assigned a study receives an
       access denied message if attempting to access the resource after
       it has been reassigned.'

    Test scenario:
      1. Admin assigns study to user A (testgroup01 / testuser01) via reviewer
         worklist + local study ACL granting View (Modify is intentionally NOT
         granted -- see note below).
      2. User A can retrieve the study (view access confirmed).
      3. Admin reassigns the study to user B (testgroup02 / testuser02):
         - Deletes user A's local study ACL.
         - Creates a new reviewer worklist entry for user B.
         - Creates a local study ACL for testgroup02 with View.
      4. User A attempts to access the study after reassignment → must receive 403.
      5. User B can now access the study.

    Note: the worklist permission gates worklist *creation*; actual resource access
    is gated by the local resource ACL.  Removing the local ACL is therefore the
    correct mechanism for revoking access after reassignment.

    Note: local `Modify` is deliberately NOT granted here. The patient-ancestor
    authorization check for a worklist request resolves via a view-only branch
    (action="worklist"), so `View` alone (plus the server/group-level `worklist`
    permission) is sufficient for worklist creation and resource access -- `Modify`
    grants the unrelated, more powerful ability to edit DICOM resource data directly
    and is not a prerequisite for worklist read/write. See
    tests_ext_worklist_procedures.py::test_history_acl_parity for the focused
    regression test of this behavior.
    """

    def tearDown(self):
        self.tearDownAcl()

    def testacl_worklist_reassignment_access_denied(self, *args, **kwargs):
        """After worklist reassignment, user A (original assignee) must receive 403
        when attempting to access the study; user B (new assignee) must have access.
        """
        iserver, testgroup01, testuser01 = self.setupTestAuth(
            testuser_config=TESTUSER01, testgroup_name=TESTGROUP01, **kwargs)
        iserver, testgroup02, testuser02 = self.setupTestAuth(
            testuser_config=TESTUSER02, testgroup_name=TESTGROUP02, **kwargs)

        # Both groups need server-level worklist permission
        server_acl01 = iserver.admin_create_acl(testgroup01, {
            'resource': '*', 'worklist': True, 'view': False, 'duration': 5,
        })
        server_acl02 = iserver.admin_create_acl(testgroup02, {
            'resource': '*', 'worklist': True, 'view': False, 'duration': 5,
        })

        r_cx = self.fetchTestResource(self.nih_cxr_testdcm)

        with self.stageImageArchiveSeries(iserver, response2filearchive(r_cx)) as (test_sx, _):

            sleep(0.15)
            test_sx.parent.index()
            test_sx.index()

            study = iserver.get_study(test_sx.parent.pk)

            # -------------------------------------------------------
            # Step 1: Assign study to user A
            # -------------------------------------------------------

            # Create reviewer worklist entry for user A
            worklist_a = study.create_reviewer_worklist_item(
                testgroup01, testuser01, SONADOR_WORKLIST_STATUS_SCHEDULED)

            # Grant user A's group local study access. View is sufficient for
            # worklist read/write; Modify is not required (see class docstring).
            local_acl_a = study.create_group_acl(testgroup01, {
                'View': True, 'Modify': False, 'Remove': False,
                'CommentEdit': False, 'CommentView': False, 'ACL': False,
            })
            sleep(0.5)

            # -------------------------------------------------------
            # Step 2: Verify user A can access the study
            # -------------------------------------------------------

            with self.getLimitedImageServer(
                    iserver, testuser01,
                    object_data={'description': 'Worklist reassignment — user A before'}) as iserver_a:

                try:
                    iserver_a.get_study(study.pk)
                except ClientOperationError as err:
                    self.fail(
                        'User A unable to access study before reassignment. Error: %s' % err)

            # -------------------------------------------------------
            # Step 3: Reassign study — revoke A's ACL, grant B's ACL
            # -------------------------------------------------------

            # Remove user A's local study ACL
            local_acl_a.delete()
            sleep(0.5)

            # Delete user A's worklist entry
            worklist_a.delete()

            # Create reviewer worklist entry for user B
            worklist_b = study.create_reviewer_worklist_item(
                testgroup02, testuser02, SONADOR_WORKLIST_STATUS_SCHEDULED)

            # Grant user B's group local study access (View only; see class docstring)
            local_acl_b = study.create_group_acl(testgroup02, {
                'View': True, 'Modify': False, 'Remove': False,
                'CommentEdit': False, 'CommentView': False, 'ACL': False,
            })
            sleep(0.5)

            # -------------------------------------------------------
            # Step 4: User A must be denied after reassignment
            # -------------------------------------------------------

            with self.getLimitedImageServer(
                    iserver, testuser01,
                    object_data={'description': 'Worklist reassignment — user A after'}) as iserver_a:

                try:
                    iserver_a.get_study(study.pk)
                    self.fail(
                        'User A (original assignee) still able to access study after worklist '
                        'reassignment to user B. Local ACL should have been revoked.')
                except ClientOperationError as err:
                    _d = getattr(err, 'details', {})
                    self.assertEqual(
                        _d.get(gcapi.STATUS_CODE), 403,
                        msg='Expected 403 for user A after reassignment. Got: %s'
                            % _d.get(gcapi.STATUS_CODE))

            # -------------------------------------------------------
            # Step 5: User B must be able to access the study
            # -------------------------------------------------------

            with self.getLimitedImageServer(
                    iserver, testuser02,
                    object_data={'description': 'Worklist reassignment — user B'}) as iserver_b:

                try:
                    iserver_b.get_study(study.pk)
                except ClientOperationError as err:
                    self.fail(
                        'User B (new assignee) unable to access study after worklist '
                        'reassignment. Error: %s' % err)

            # Cleanup worklist B
            worklist_b.delete()
