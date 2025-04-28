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
