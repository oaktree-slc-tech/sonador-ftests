# Functional tests for PACS/Segaway
import argparse, logging, os, sys, unittest, traceback
from six.moves.urllib import parse as urlparse

from client.utils.urls import validate_url
from client.utils.logs import LOGGING_LEVELS

from sonador.apisettings import TESTING_VERBOSITY
from sonador.parser import add_arguments_for_api_connection, add_arguments_for_verify_ssl, \
	add_arguments_for_logging_options
from sonador.test import load_testcases, load_testmodule

from cli.validate import validate_args


PROJECT_ROOT = os.path.abspath(os.path.dirname(__file__))


# Options for test runner
parser = argparse.ArgumentParser(description='Functional test runner for Sonador')

# Connection: Sonador API
add_arguments_for_api_connection(parser)
add_arguments_for_verify_ssl(parser)

# Logging options
add_arguments_for_logging_options(parser, loglevel_default='warning')


# Parse options
args = parser.parse_args()


if args:

	# Configure logging for the script
	logger = logging.getLogger(__name__)
	logging.basicConfig(level=LOGGING_LEVELS.get(args.loglevel), format=args.logformat)

	# Validate arguments
	try:
		exitcode = validate_args(args)

	except Exception as err:

		# Log any exceptions to output
		logger.error('Unable to run Segaway function test suite due to an error. Error: %s' % err)
		if args.error_traceback:
			logger.error('Traceback: %s\n\n%s' % (err, traceback.format_exc()))

		exitcode = 1

	finally: 

		# Exit if an error was found during init
		if exitcode: exit(exitcode)


# Execute functional test suite
if __name__ == '__main__':
	# Import Sonador and S3 unit tests
	from sonador.ftests import tests_sonadorenv, tests_sonadorauth

	# Create testing suite
	testloader = unittest.TestLoader()
	sonador_ftests = unittest.TestSuite()

	sonador_ftests = unittest.addTests(testloader.loadTestsFromModule(tests_sonadorenv))
	sonador_ftests.addTests(testloader.loadTestsFromModule(tests_sonadorauth))
	# Functional tests
	load_testcases([PROJECT_ROOT], testloader, sonador_ftests)

	# Run test suite
	result = unittest.TextTestRunner(verbosity=TESTING_VERBOSITY.get(args.loglevel)).run(sonador_ftests)
	sys.exit(not result.wasSuccessful())
