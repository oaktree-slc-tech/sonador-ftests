# Sonador Functional Test Suite
Sonador is an open source cloud platform for medical imaging visualization and research. This repository contains the functional test suite with end-to-end testing of the software and its dependencies. **The test suite may be used with [development instances](https://www.oak-tree.tech/blog/sonador-quickstart) or to verify production deployments of Sonador.**

To utilize the test suite, you need to deploy and configure Sonador and its platform dependencies. These include the Sonador web application and at least one Orthanc instance (with the Sonador plugion installed and Kafka streaming enabled). The test client reads its configuration from one of two sources:

* Configuration values passed via the command line arguments of the test client `ftests.py`. Refer to `python ftests.py --help` for options and variables.
* An "environment configuration" which provides the variables and connection values required to execute the testing client. _The names and parameters of environment variables, and to which testing arguments they correspond can be obtained by running `python ftests.py --help`._

**IMPORTANT:** an environment configuration provided via a source file (which is then "sourced") is the approach most often used for executing the test client.


### Deployment Considerations
The functional test suite connects to Sonador and Kafka to monitor the state of testing data as it moves through the system. For that reason, the script needs to be able to resolve the Sonador web application and Orthanc instances that will be used to execute the tests.


### Installation

1. Clone Git repository
2. Install Python dependencies

	```bash
	pip install -r requirements.txt
	```


### Configuration and Environment Validation

* Create environment file with connection endpoints and credentials for Sonador. An environment file is a key/value mapping that exports the variables required for Sonador to connect to Sonador and execute the tests. _Refer to the listing below for a sample file._ Environment variables:
	- `SONADOR_URL`: full connection URL for the Sonador instance to be tested including connection scheme and ports (if different than the default ports). Example: `http://example.com:8070`.
	- Sonador credentials (provide one of the following):
	  + Access ID and secret key pair
	    - `SONADOR_ACCESS_ID`: access ID for the "test user"
    	- `SONADOR_SECRET_KEY`: secret key for the access ID
	  + API token
	    - `SONAODR_APITOKEN`: permanent (standing) API token to be used by the functional test client
	- `SONADOR_IMAGING_SERVER`: ID of the imaging server (Orthanc) instance to be used for executing the tests	
* To verify the environment, there is a set of "environment tests" which can be executed that will verify credentials, connection URLs, and network connectivity without requiring a run of the full suite. These can be executed via `python ftests.py -T env`.

Sample environment file `env.sh`:

```bash
# Sonador connection URL: configured for the development environment
# Refer to https://www.oak-tree.tech/blog/sonador-quickstart for additional information.
export SONADOR_URL=http://sonador.local:8070

# Only one credential type is needed: either an access ID or secret
export SONADOR_ACCESS_ID={sonador-access-id}
export SONADOR_SECRET_KEY={sonador-secret-key}

# Or an API token. If present, the API token will be used preferentially
export SONADOR_APITOKEN={sonador-api-token}

# Sonador development server ID. Replace with server ID for production deployments.
export SONADOR_IMAGING_SERVER=dev01
```

An environment file can be activated by "sourcing" the file:

```bash
source env.sh
```


### Running Subsets of the Test Suite
If no arguments are passed to the test runner `ftests.py`, it will execute the entire suite by default. It is possible to run a subset of the test suite by using the `--test` option (a shorthand is also available, `-T`) and passing the "module paths" of the desired test modules, classes, or methods.

The command in the listing below shows how to run _only_ the worklist tests:

```bash
python ftests.py -T sonador.ftests.sonador_ext_worklists.SonadorStudyReviewerWorklistTests
```

Notes:
* Module paths follow Python dot `.` notation.
* The main body of Sonador's primary test suite are foundin the the `sonador.ftests` module, with 

**It is possible to execute a subset of tests (referred to as the "environment tests" and accessible using an `env` shortcode) which are able to verify environment connectivity and credentials.**

```bash
python3 ftests.py -T env
```


### Test User
The functional test client is designed to run under a "test user" that has administrative access to the instance. The test user is used to orchestrate tests, upload data, and verify responses and must be able to access all of the API endpoints of the platform.

**IMPORTANT**: When providing [connection credentials](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/dev.credentials-management), it is possible to specify an "access ID and secret" pair or an "API token" (or both). If a "permanent" token is present, that will be used preferentially. If an access ID and secret are present, then the test client will retrieve a "session" token for Orthanc API calls. **The most common configuration is to provide a permanent token via the `SONADOR_APITOKEN` variable.**


### Deferred Resource Deletion
`tests/tests_deferred_deletion.py` holds the functional tests of deferred resource deletion
(oak-tree/medical-imaging/sonador-ftests#5, section 3). They stage their own synthetic studies, need the test user to
be an administrator attached to the imaging server, and find out from the imaging server what it offers: a server
without deferred deletion runs the cases for that configuration, and one with it runs the others. Optional variables
enable the cases that need them:

* `SONADOR_FTESTS_DEFERRED=disabled`: the routes exist but `Sonador.DeferredDelete.Enable` is false.
* `SONADOR_FTESTS_MAX_OPEN_JOBS`: the deployment's `MaxOpenJobs`, for the admission limit.
* `SONADOR_FTESTS_NONADMIN_APITOKEN`: a user who is not an administrator, for the refusal of the administrative routes.
* `SONADOR_FTESTS_INSTANCE_URLS`: the Orthanc URLs of every instance, comma separated, to read the server configuration from each.
* `SONADOR_FTESTS_SECOND_IMAGING_SERVER`: a second imaging server, for values held per server.
* `SONADOR_FTESTS_DICOM_HOST`, `SONADOR_FTESTS_DICOM_PORT`, `SONADOR_FTESTS_DICOM_AET`: the DICOM listener, for C-STORE (needs `pynetdicom`).
* `SONADOR_FTESTS_PLUGIN_DATABASE_URL`: the plugin's database, to confirm the rows of a removed study are gone.
* `SONADOR_FTESTS_RECONCILE_DISPOSABLE` (the imaging server id) with `SONADOR_FTESTS_RECONCILE_S3_ENDPOINT`, `_ACCESS_KEY`,
  `_SECRET_KEY` and `_BUCKET`. **IMPORTANT:** reconciliation removes every candidate of the store, not only what the
  test wrote, so it runs only on a store named as disposable. The orphans the test writes have the bare-UUID names of
  `orthanc-s3`, and are candidates only where the server's `ReconcileMinimumAgeSeconds` is 0.

The hold-release case changes `DeferredDelete.TakeoverHoldReleaseSeconds` on the imaging server (and on the second
imaging server, when given) for the duration of the test, and restores each server's earlier value, or its unset
state, afterwards, also when the test fails.

The tests need a Sonador client with the deferred deletion methods (oak-tree/medical-imaging/sonador-client#53).

#### Load and fault tests

The load tests (`tests/tests_deferred_load.py`, section 4) and the fault tests (`tests/tests_deferred_faults.py`
for deletion jobs, `tests/tests_deferred_queue_faults.py` for queued object removal, section 5) change the deployment
they run against. They stop, pause and kill instances, slow or stop the store, pause the database, rewrite
configurations, and change the store's access rules. **IMPORTANT:** run them only against a disposable deployment.

* `SONADOR_FTESTS_DEPLOYMENT` names a JSON description of the deployment: its instances (container, URL, configuration
  file, parts, DICOM listener), the plugin's database, the store (S3 through orthanc-s3 or an Orthanc Team plugin,
  Azure or GCS; `tests/deferred_store.py`), and optionally a store proxy, MinIO administration and the recorded-step
  barrier. `tests/deferred_harness.py` documents the format. Only the containers, files, database and store it names
  are touched.
* What a case restores: the instances' configuration files (and their restart), running and unpaused containers, the
  proxy's mode, the barrier, and the server configuration values it set. What it does not undo: objects, buckets and
  containers it created in the store (orphans, `-other`, `-retained`, `ftq-` buckets), deletion jobs and reconciliation
  runs it finished, rows it added to the database, and the MinIO users and policies of `store.admin`.
* `store.admin` names a MinIO administration identity used only for these tests: the cases create a user and replace
  its policies, and switch the instances to it. Use a dedicated disposable identity and store, never a shared one.
* The test process needs access to the Docker daemon (for example `/var/run/docker.sock` and the `docker` client).
* `tests/faultproxy.py` runs between the instances and the store. It frames each HTTP request, and its mode file slows,
  holds, resets, refuses or answers requests with an error status, including one object's request from one client or
  one instance. It logs every request with its client, a held request that its client gave up, when a held request
  reached the store, and each request it answered itself.
* `tests/barrier/sitecustomize.py` is a test-only barrier that stops a deletion worker after it records a step and
  before its native call. It is loaded only into a test deployment's Orthanc containers (their `PYTHONPATH` and
  `SONADOR_FTESTS_BARRIER_DIR`). The plugin is not changed.
* The load tests take the agreed limits of oak-tree/medical-imaging/imaging-development-env#107 in
  `SONADOR_FTESTS_LOAD_LIMITS` and append their reports to `SONADOR_FTESTS_LOAD_REPORT`. Without limits they run,
  report, and are skipped as not judged: they never pass. With limits, a case needs every limit and observation it is
  judged by; missing evidence makes it fail. `SONADOR_FTESTS_LOAD_SERIES` sets the series sizes.
* `tests/tests_deferred_harness_checks.py` checks that evidence without a deployment: request framing, store absence,
  load verdicts, the admin page's sign-in, and object naming.

[deferred-deletion-coverage.md](deferred-deletion-coverage.md) maps each case of oak-tree/medical-imaging/sonador-ftests#5
to its test and to what the deployment needs for it. A case whose needs are not described is skipped and names what
is missing.
