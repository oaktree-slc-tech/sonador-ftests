# Deferred Resource Deletion: Case-to-Test Coverage

Each case of oak-tree/medical-imaging/sonador-ftests#5 (sections 3 to 5), the test that runs it, and what the
deployment needs for it. A row names a test only where that test creates the case's condition and asserts its
outcome. Cases covered elsewhere, or only on some deployments, are listed as such at the end. Modules are in `tests/`:

* `deferred` is `tests_deferred_deletion`, through the Sonador client.
* `faults` is `tests_deferred_faults`, deletion jobs and reconciliation (Part C).
* `queue` is `tests_deferred_queue_faults`, queued object removal (Part B, orthanc-s3 only).
* `load` is `tests_deferred_load`.
* `checks` is `tests_deferred_harness_checks`: the evidence the others rely on (request framing, store absence,
  load verdicts, admin-page sign-in, object naming), checked without a deployment.

The deployment needs are:

* **D**: a deployment description (`SONADOR_FTESTS_DEPLOYMENT`, see `tests/deferred_harness.py`), with its store
  (`tests/deferred_store.py`: S3 through orthanc-s3 or the Orthanc Team plugin, Azure, GCS).
* **P**: a store proxy (`tests/faultproxy.py`).
* **A**: MinIO administration (`store.admin`), for the cases that change the store's access rules.
* **B**: the test-only recorded-step barrier (`tests/barrier/sitecustomize.py`).
* **2+**, **3+**, **4**: that many instances.
* **L**: the agreed limits (`SONADOR_FTESTS_LOAD_LIMITS`).
* **DICOM**: a DICOM listener (`dicom` on the instance, or `SONADOR_FTESTS_DICOM_*` for `deferred`) and pynetdicom.
* **T**: an Orthanc Team storage plugin (root path and naming apply to it only).

A case whose needs are not described is skipped and names what is missing. A load case without limits is
reported and skipped as not judged; with limits, missing evidence makes it fail.

## Section 3: Function

| Case | Test | Needs |
| --- | --- | --- |
| Both parts disabled or absent: delete routes answer as the release before deferred deletion (status, `Preference-Applied`, body), for a single delete with and without `Prefer` and for an asynchronous bulk delete (body `Asynchronous: true`) | `deferred.DeferredDeletionFunctionTests.test_with_both_parts_disabled_the_delete_routes_answer_as_before`; the body comparison needs `SONADOR_FTESTS_BASELINE_URL`; the request forms in `deferred.EvidenceHelperTests.test_the_baseline_comparison_sends_each_request_in_its_contracted_form` | baseline instance |
| Cleanup statements proportional to the instances; every related row (tags, comments, ACL, reviewer worklist) of every level removed, a control's kept | `faults.CleanupChecks.test_cleanup_statements_are_proportional_and_related_rows_go`; `deferred.StorageDatabaseChecks.test_the_rows_of_a_removed_study_are_removed` | D, database container |
| Queued removal: the delete does not wait for storage | `queue.QueueFunctionTests.test_the_delete_request_returns_without_waiting_for_the_store` | D, P |
| Queued keys survive a restart and are removed afterwards | `queue.QueueFunctionTests.test_queued_keys_survive_a_restart_and_are_removed_afterwards`; `deferred.QueuedRemovalFunctionTests.test_the_queued_keys_of_a_deleted_study_drain` | D, P |
| A partially failed batch keeps its failed keys | `queue.QueueFunctionTests.test_a_partially_failed_batch_keeps_its_failed_keys` | D, P, A |
| 202 for both request forms, 200 without; absent from the list; a repeated request returns the job; `purged` | `deferred.DeferredDeletionFunctionTests.test_both_request_forms_answer_202_and_without_the_preference_200`, `test_a_deferred_study_leaves_the_study_list_and_is_purged`, `test_a_bulk_submission_closes_when_its_jobs_are_purged` | |
| At the admission limit: 503 with `Retry-After`, nothing removed | `deferred.DeferredDeletionFunctionTests.test_at_the_admission_limit_a_deferred_request_is_refused_and_removes_nothing` | |
| An upload refused over REST, STOW-RS and C-STORE while the job is open; after `purged` each protocol stores an instance of its own | `deferred.DeferredDeletionFunctionTests.test_an_instance_for_a_resource_with_an_open_job_is_refused_and_accepted_after_purge` (C-STORE subtests skipped, visibly, without a listener) | DICOM |
| A synchronous delete, a reconstruct and a synchronous bulk delete answer 409 | `deferred.DeferredDeletionFunctionTests.test_a_synchronous_delete_a_reconstruct_and_a_synchronous_bulk_delete_are_refused` | |
| The hold release time is read by every instance and held per server | `deferred.DeferredDeletionFunctionTests.test_the_hold_release_time_is_read_by_every_instance_and_held_per_server` | |
| Administrative routes refuse other users | `deferred.DeferredDeletionFunctionTests.test_the_administrative_routes_refuse_other_users` | |
| Reconciliation reports orphans, not indexed objects, and keeps an object uploaded after the report | `deferred.ReconciliationFunctionTests.test_reconciliation_reports_known_orphans_and_keeps_an_object_uploaded_after_the_report` | |

## Section 4: Load

| Case | Test | Needs |
| --- | --- | --- |
| Series of 1,000, 2,000 and 10,000 instances removed while foreground users browse, retrieve, upload and change; overlapping deletions | `load.LoadTests.test_large_series_are_removed_while_foreground_users_work` | D, L |
| Above the supported load (the offered rate measured above the supported rate): requests refused, browsing within limits | `load.LoadTests.test_above_the_supported_load_new_requests_are_refused_and_browsing_holds` | D, L |
| Several instances: running jobs and the storage request rate within the deployment's limits | `load.MultiInstanceLoadTests.test_running_jobs_and_the_storage_rate_stay_within_the_deployment_limits` | D, P, 2+, L |
| A pass needs every limit and observation of its case; incomplete evidence fails | `checks.LoadVerdict` | |

## Section 5: Faults, deletion jobs and reconciliation

| Case | Test | Needs |
| --- | --- | --- |
| Storage slowdown during removal | `faults.StoreAndDatabaseFaults.test_removal_finishes_through_a_storage_slowdown` | D, P |
| A provider request that hangs ends by its read timeout while the hold stands; the sending instance's views answer, probed while its request is seen held | `faults.StoreAndDatabaseFaults.test_a_hung_store_request_ends_by_its_timeout_and_the_views_answer` | D, P |
| Database interruption | `faults.StoreAndDatabaseFaults.test_removal_finishes_after_a_database_interruption` | D, database container |
| Rolling deployment | `faults.StoreAndDatabaseFaults.test_removal_finishes_through_a_rolling_restart` | D, 2+ |
| A study removed and uploaded again with the same identifiers | `faults.StoreAndDatabaseFaults.test_a_study_removed_and_uploaded_again_with_the_same_identifiers` | D |
| A cache rebuild while a job is open | `faults.StoreAndDatabaseFaults.test_a_cache_rebuild_while_a_job_is_open_does_not_bring_the_resource_back` | D, P |
| Worker crash: a killed owner leaves a hold its restart does not release | `faults.TakeoverFaults.test_a_killed_owner_leaves_a_hold_that_its_restart_does_not_release` | D, P, 2+ |
| A native call held past ownership expiry, taken over; its return writes nothing | `faults.TakeoverFaults.test_a_native_call_held_past_ownership_expiry_is_taken_over_and_its_return_writes_nothing` | D, P, 2+ |
| A worker paused with a step prepared, or before it sends a step, is taken over | `faults.TakeoverFaults.test_a_worker_paused_with_a_step_prepared_is_taken_over`; `faults.BarrierFaults.test_a_worker_paused_before_it_sends_a_step_is_taken_over` | D, P or B, 2+ |
| A former worker resumes after a release by time and a new upload: one step at most, named | `faults.BarrierFaults.test_a_former_worker_that_resumes_after_a_release_by_time_sends_one_step_at_most`; `faults.TakeoverFaults.test_a_former_worker_whose_call_was_held_and_that_resumes_after_a_release_by_time_deletes_nothing_new` | D, B or P, 2+ |
| The same when that worker dies before it reports | `faults.BarrierFaults.test_a_former_worker_that_dies_after_a_release_by_time_leaves_the_possible_step_named`; `faults.TakeoverFaults.test_a_former_worker_whose_call_was_held_and_that_dies_after_a_release_by_time_leaves_the_step_named` | D, B or P, 2+ |
| A worker killed with a step recorded and not sent; an instance stored again before the takeover | `faults.BarrierFaults.test_a_worker_killed_with_a_step_recorded_and_not_sent_deletes_nothing_stored_after_acceptance` | D, B, 2+ |
| The guard disabled with a job open: no request accepted, no job claimed, no step sent; the takeover after it releases through the route | `faults.GuardFaults.test_with_the_guard_disabled_no_request_is_accepted_no_job_claimed_and_no_step_sent` | D, P |
| A guarded write at another isolation level; a rewrite of a recorded DICOM file | `faults.GuardFaults.test_a_guarded_write_at_another_isolation_level_and_a_file_rewrite_are_refused` | D, P |
| A worker paused after its check while an operator turns the guard off | `faults.GuardFaults.test_the_guard_cannot_be_turned_off_while_a_step_is_prepared` | D, P |
| An inactive storage provider refuses deferred requests and reconciliation | `faults.ProviderFaults.test_an_inactive_provider_refuses_deferred_requests_and_reconciliation_with_the_reason` | D, P |
| One instance configured for another bucket; instances with different pacing intervals | `faults.ProviderFaults.test_an_instance_configured_for_another_bucket_makes_the_instances_disagree`, `test_instances_with_different_pacing_intervals_use_the_larger` | D, 2+ |
| The store changed with a job open: the job reports `storage-identity`, nothing is confirmed against the other store, and it continues once the configuration returns. Bucket; root path and naming on T | `faults.StoreChangeFaults.test_a_job_waits_while_the_store_differs_and_continues_when_it_returns` (one subtest per change the plugin allows) | D, P, 2+ (T for root path and naming) |
| The store changed while a run is held unfinished at its first batch: stopped for `storage-identity`, resume refused, complete after the configuration returns | `faults.StoreChangeFaults.test_a_reconciliation_run_stops_when_the_store_differs_and_resumes_after` | D, P, 2+ (T for root path and naming) |
| A takeover by an instance configured for another store does not happen | `faults.StoreChangeFaults.test_a_takeover_by_an_instance_configured_for_another_store_does_not_happen` | D, P, 2+ |
| Two reconciliation runs started at the same instant | `faults.ReconciliationFaults.test_two_runs_started_at_the_same_instant_make_one_run` | D, 2+ |
| A process killed while listing and while removing; the run continues without a request | `faults.ReconciliationFaults.test_a_process_killed_while_listing_is_continued_without_a_request`, `test_a_process_killed_while_removing_is_continued_without_a_request` | D, 2+ |
| A former owner returns after a takeover, its listing or removal request held across it: it writes nothing | `faults.ReconciliationFaults.test_a_former_owner_that_returns_while_listing_writes_nothing`, `test_a_former_owner_that_returns_while_removing_writes_nothing` | D, P, 2+ |
| Two removal requests at the same instant with different ages; an object written again after the report | `faults.ReconciliationFaults.test_two_removal_requests_at_the_same_instant_with_different_ages_record_one`, `test_an_object_written_again_after_the_report_is_skipped` | D, 2+ |
| A list read to its end, then again later (each of the three lists) | `faults.ReconciliationFaults.test_a_list_read_to_its_end_is_unchanged_when_read_again` | D |
| A removal with one failed key: finished, the failure counted under `Removal.Outcomes` | `faults.ReconciliationFaults.test_a_removal_with_one_failed_key_finishes_with_the_failure_counted` | D, A |
| Core routes against an open job: merge refused, split and modify create studies outside the scope that stay, the job purges without a conflict | `faults.ScopeFaults.test_core_routes_against_an_open_job_delete_nothing_outside_its_scope` | D, P |
| A modification in flight at acceptance (its first object held), the job kept open: its writes under the study refused, purged without a conflict | `faults.ScopeFaults.test_a_modification_in_flight_at_acceptance_is_refused_by_the_guard_and_the_job_purges` | D, P, B, 2+ |
| An upload whose transaction is open when a job is accepted is in the scope if it commits | `faults.ScopeFaults.test_an_upload_open_when_a_job_is_accepted_is_in_the_scope_if_it_commits` | D |
| An attachment added after the record | `faults.ScopeFaults.test_an_attachment_added_after_the_record_is_removed_or_reported` | D, P |
| Bulk submissions together at the limit; a repeated request at the limit; a cancelled and a superseded job | `faults.ScopeFaults.test_bulk_submissions_together_at_the_limit_admit_no_more_than_it_and_a_repeat_returns_its_job`, `test_bulk_submissions_with_a_cancelled_and_a_superseded_job_close_with_their_outcome` | D, P |
| An instance of an earlier version (absent from the registry) accepts an upload: the guard refuses it | `faults.ScopeFaults.test_an_instance_of_an_earlier_version_is_refused_by_the_database_guard` | D, P, an earlier-version instance |
| A process with a stale excluded set (paused before acceptance, reload held): its C-STORE passes its filter, is seen waiting in the guard, and is refused; a current process refuses at once | `faults.ScopeFaults.test_a_process_with_a_stale_excluded_set_passes_a_c_store_to_the_guard_which_refuses_it` | D, P, 3+, DICOM |
| Uploads for other patients while a job is accepted; the guard's cost | `faults.SenderFaults.test_uploads_for_other_patients_do_not_wait_while_a_job_is_accepted` | D |
| What a sender is told (OD-24), with the retry cost | `faults.SenderFaults.test_senders_are_refused_and_no_sender_is_told_an_unstored_instance_was_stored` | D, P |
| Step times (preparation to index removal) with the store answering normally, slowly and not at all; first step one instance; views, connections and lock waits sampled while a native removal is seen held | `faults.StepFaults.test_steps_with_the_store_answering_normally_slowly_and_not_at_all` (reports to `SONADOR_FTESTS_LOAD_REPORT`) | D, P |
| Repeated overruns at one instance stop the job with the reason | `faults.StepFaults.test_repeated_overruns_at_one_instance_stop_the_job_with_the_reason` | D, P |
| An object Orthanc fails to remove is removed through the provider: the store refuses the storage plugin's removals with 403; refusals are logged, and none is of a provider removal | `faults.StepFaults.test_an_object_orthanc_fails_to_remove_is_removed_through_the_provider`; the refusal in `checks.ProxyFraming` | D, P |
| A store that keeps removed objects: versioning (S3, GCS) or soft delete (Azure); purged, the retention reported by the job, the instances and a reconciliation run; the run removes eligible orphans, each live object gone and a copy with its data kept by the store (a delete marker is not a copy) | `faults.StepFaults.test_a_store_that_keeps_removed_objects_reaches_purged_and_reports_its_retention` | D (a store that keeps a retention setting) |
| A job that fails for good while `removing`, then retried | `faults.StorageFailureFaults.test_a_job_that_fails_for_good_while_removing_finishes_its_index_work_after_a_retry` | D, P, A |
| A core `DELETE` before the step, then a permanent storage failure: the job is held | `faults.StorageFailureFaults.test_a_core_delete_before_the_step_and_a_permanent_storage_failure_hold_the_job` | D, P, A |
| The admin page used by a staff user with neither the view nor the change permission on imaging servers: signed in, refused, no request reaching the imaging server; optionally a view-only staff user, who reads the page and whose change is refused with no write reaching the server; the control is a staff user with the change permission (changes through the API keep their own rule, a superuser attached to the server) | `faults.AdminPageFaults.test_users_who_may_not_configure_the_server_are_refused_without_a_request_to_it`; the sign-in and form evidence in `checks.AdminPageChecks` | admin-page users, a proxy log on the path to the imaging server |

## Section 5: Faults, queued object removal

| Case | Test | Needs |
| --- | --- | --- |
| A crash between the index commit and the queue insert | `queue.QueueFaults.test_a_crash_between_the_index_commit_and_the_queue_insert` | D, P, 2+ |
| A failed queue insert falls back to synchronous removal | `queue.QueueFaults.test_a_failed_queue_insert_falls_back_to_synchronous_removal` | D |
| An unavailable database | `queue.QueueFaults.test_removal_continues_after_the_database_is_unavailable` | D |
| Per-key outcomes recovered after a restart | `queue.QueueFaults.test_per_key_outcomes_are_recovered_after_a_restart` | D, A |
| Buckets with versioning enabled, suspended and not determinable are refused | `queue.QueueFaults.test_buckets_with_versioning_enabled_suspended_or_not_determinable_are_refused` | D, A |
| A bucket that cannot be reached: key state `unknown`, no attempt charged | `queue.QueueFaults.test_a_bucket_that_cannot_be_reached_charges_no_key_an_attempt` | D, P |
| Queued removal switched off while a retry is scheduled | `queue.QueueFaults.test_a_retry_scheduled_for_later_is_still_sent_after_queued_removal_is_switched_off` | D, A |
| A `failed` record whose object is gone clears (sequential) | `queue.QueueFaults.test_a_failed_record_whose_object_is_gone_clears` | D, A |
| A failed delete request is not repeated by the SDK; the next attempt takes a new grant | `queue.QueueFaults.test_a_failed_delete_request_is_not_repeated_by_the_sdk_and_the_next_attempt_takes_a_new_grant` | D, P |
| A request closed unanswered on a kept connection is not sent again within its grant | `queue.QueueFaults.test_a_request_closed_unanswered_on_a_kept_connection_is_not_sent_again` | D, P |
| A batch request answered with a redirect is not followed within its grant; it is sent again with a later grant | `queue.QueueFaults.test_a_redirected_batch_request_is_not_followed_within_its_grant` | D, P |
| Instances whose clocks differ by minutes: the bound holds and starts stay more than an interval apart | `queue.DrainerFaults.test_instances_whose_clocks_differ_by_minutes_stay_within_the_bound` | D, P, 2+ with clocks a minute apart (libfaketime, for example) |
| Two and four drainers against the bound on request starts; only the chosen drainers send | `queue.DrainerFaults.test_two_draining_instances_stay_within_the_bound`, `test_four_draining_instances_stay_within_the_bound` | D, P, 2+ (4) |
| An instance set not to drain | `queue.DrainerFaults.test_an_instance_set_not_to_drain_sends_no_delete_request` | D, P, 2+ |
| No bootstrap; bootstrap twice at the same instant (201) | `queue.DrainerFaults.test_without_a_bootstrap_nothing_drains_and_bootstrap_twice_at_once_makes_one_token` | D, P, 2+ |
| A holder killed with the token, recovered once within the bound | `queue.DrainerFaults.test_a_holder_killed_with_the_token_is_recovered_once_within_the_bound` | D, P, 2+ |
| An administrator replacement (201) | `queue.DrainerFaults.test_an_administrator_replaces_the_token_and_the_permit` | D, P |
| A second token reserved by drainers released together: dropped, the bound holds | `queue.PacingScheduleFaults.test_a_second_token_taken_by_drainers_released_together_is_dropped_and_the_bound_holds` | D, P, 2+ |
| Four drainers that find the token lost at the same instant, all four seen waiting: one recovery, one token | `queue.PacingScheduleFaults.test_four_drainers_that_find_the_token_lost_together_make_one_recovery` | D, P, 4 |
| A request ended by its timeout returns the token within H | `queue.PacingScheduleFaults.test_a_request_ended_by_its_timeout_returns_the_token_in_time` | D, P, 2+ |
| A holder stalled past H, still live: drops the token, nothing starts before the recovery | `queue.PacingScheduleFaults.test_a_holder_stalled_past_its_hold_limit_drops_the_token_and_recovery_follows` | D, P, 2+ |
| Several displaced holders released together: both paused holders identified among the displaced holders before the release; client request starts within W / I + 1 + 2E + D; late starts counted; records cleared after | `queue.PacingScheduleFaults.test_several_displaced_holders_released_together_stay_within_the_limit` | D, P, 4 |
| One instance out with the token three times for longer than R: identified among the displaced holders each time; three recoveries; starts within W / I + 1 + 2E + D (E = 3, D = 1); records cleared | `queue.PacingScheduleFaults.test_one_process_displaced_three_times_in_a_long_period` | D, P, 2+ |
| An administrator replacement while a holder is out past its send: the holder identified as displaced, the other drains on the new token, no recovery, starts within the bound (E = 1, D = 1), one canonical token left | `queue.PacingScheduleFaults.test_an_administrator_replacement_while_a_holder_is_out` | D, P, 2+, A |
| A recovering instance killed at each write of its last step: before the canonical record and before the token is queued (row locks), and before the permit is put back (a trigger on the test database); the token is left only in the last; the permit is gone, nothing recovers without it, and a replacement lets the queue drain | `queue.PacingScheduleFaults.test_a_recovering_process_killed_at_each_point_of_its_last_step` | D, P, 2+ (3), a disposable database |
| A key removed by another drainer while a stalled request holds it: no attempt, no record, absent | `queue.PacingScheduleFaults.test_a_key_another_drainer_removes_while_a_stalled_request_holds_it_ends_with_no_record` | D, P, 2+ |
| An old object queued for removal during reconciliation: a candidate, both finish without an error | `queue.QueueAndJobsFaults.test_an_object_queued_for_removal_during_reconciliation_is_a_candidate_without_errors` | D, P, both parts on one instance |

## Covered elsewhere, or only where a deployment provides it

* **Pacing boundaries a deployment cannot isolate.** The maintainer approved component tests as the first-release
  evidence for these (oak-tree/medical-imaging/imaging-development-env#106, note 52254). They are in orthanc-s3's
  `tests/DeferredDeleteTests.cpp`, driven with a fake clock and a hook at each named step:
  * `Stopped.BeforeTheFinalCheckSendsNothingWhenItResumes` and `Stopped.PastTheFinalCheckSendsLateAndIsCountedAndListed`:
    a holder stopped between its canonical read and its final check, and between the final check and the send.
  * `Recovery.ARecoveringProcessKilledAtEachPointOfItsLastStep`, for the read-only steps of a recovery: the observation
    of the queue and the grant record, and the checks that end at `recovery-checked`.
  * `Drain.OneDrainerRemovesAKeyWhileAnotherRecordsAnErrorForIt`: the handling of a stale error record left for an
    object that is already absent. The test injects that record; it is not a two-drainer race run on a deployment.

  Their limit is that they exercise the pacer and the drainer against an in-memory store, not the Orthanc database or
  S3. On a deployment, the controls are database locks, the proxy and pausing a container. A table lock in ACCESS
  EXCLUSIVE mode does block plain reads, but every drainer reads the same rows. So it stops all of them at their next
  read of that table, not one holder at one read between two named steps. Pausing a container stops a process at
  whatever point it has reached, not at a chosen read. The steps that are writes, or a request on the wire, are run on
  a deployment (above).
* **The CLI's exit status after a removal with failed keys**: oak-tree/medical-imaging/sonador-cli#11.
* **Root path and naming changes** run only on an Orthanc Team plugin deployment (T); orthanc-s3 has neither option.
* **Soft delete** needs an Azure store that keeps the blobs it removes, not only the policy; an emulator that does not makes the
  retention case skip with that reason. **Versioning on GCS** likewise needs a GCS store that keeps it.
