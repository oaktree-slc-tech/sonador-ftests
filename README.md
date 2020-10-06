# Sonador Functional Test Suite
Sonador is an open source cloud platform for medical imaging visualization and research. This repository contains the functional test suite with end-to-end testing of the software and its dependencies.

To utilize the test suite, you need to deploy and configure Sonador and its platform dependencies. These include: MinIO (object storage), Kafka (streaming platform), the Sonador web application, and at least one Orthanc instance (with the Sonador plugion installed and Kafka streaming enabled).


### Deployment COnsiderations
The functional test suite connects to Sonador and Kafka to monitor the state of testing data as it moves through the system. For that reason, the script needs to be able to resolve the Sonador web application, Orthanc, ETCD, and Kafka instances.


### Installation

1. Clone Git repository
2. Install Python dependencies

	```bash
	pip install -r requirements.txt
	```


### Configuration and Environment Validation

1. Create environment file with connection endpoints and credentials for MinIO, Sonador, and Kafka
	* TODO: Sonador environtment variables
	* TODO: MinIO environment variables
	* TODO: Kafka environment variables

2. Run environment validation test-cases which will connect to MinIO, Sonador, and Kafka to ensure that the environment is setup and working correctly.

