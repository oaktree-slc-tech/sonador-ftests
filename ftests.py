# Functional tests for PACS/Segaway
import argparse, logging, os, sys, unittest, traceback
from six.moves.urllib import parse as urlparse

from client.utils.urls import validate_url
from client.utils.logs import LOGGING_LEVELS

from sonador.apisettings import TESTING_VERBOSITY
from sonador.parser import add_arguments_for_api_connection, add_arguments_for_verify_ssl, \
	add_arguments_for_logging_options
from sonador.test import load_testcases, load_testmodule

from cli.apisettings import SONADOR_FTESTS_GROUP_ENV, \
	SONADOR_FTESTS_GROUP_SONADOR, SONADOR_FTESTS_GROUP_AUTH, SONADOR_FTESTS_ACL
from cli.validate import validate_args
from cli.parser import set_testenv


PROJECT_ROOT = os.path.abspath(os.path.dirname(__file__))


# Options for test runner
parser = argparse.ArgumentParser(description='Functional test runner for Sonador')

# Connection: Sonador API
add_arguments_for_api_connection(parser)
add_arguments_for_verify_ssl(parser)

# Logging options
add_arguments_for_logging_options(parser, loglevel_default='warning')

# Specify which tests should be run
parser.add_argument('--tests', '-T', default=None, nargs='+', type=str,
	help='Modules to include as part of the run. Default=all.')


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
	

	# Create testing suite
	testloader = unittest.TestLoader()
	sonador_ftests = unittest.TestSuite()
	runner = unittest.TextTestRunner(verbosity=TESTING_VERBOSITY.get(args.loglevel))

	# No tests specified, auto-discover all Sonador tests
	if args.tests is None:
		args.tests = [SONADOR_FTESTS_GROUP_SONADOR]

	for tpattern in args.tests:

		# Load environment tests
		if tpattern == SONADOR_FTESTS_GROUP_ENV:
			logger.info('Load environment tests')

			from sonador.ftests import tests_sonadorenv
			sonador_ftests.addTests(testloader.loadTestsFromModule(tests_sonadorenv))

		# Load auth tests
		elif tpattern == SONADOR_FTESTS_GROUP_AUTH:
			logger.info('Load auth tests')

			from sonador.ftests import tests_sonadorauth
			sonador_ftests.addTests(testloader.loadTestsFromModule(tests_sonadorauth))

		# Load Sonador tests from ftests module through autodiscover
		elif tpattern == SONADOR_FTESTS_GROUP_SONADOR:
			logger.info('Load Sonador functional tests')

			from sonador import ftests as sonador_functional_tests
			sonador_ftests.addTests(testloader.loadTestsFromModule(sonador_functional_tests))

			import tests
			sonador_ftests.addTests(testloader.loadTestsFromModule(tests))

		# Load Sonador ACL Tests
		elif tpattern == SONADOR_FTESTS_ACL:
			logger.info('Load ACL tests')

			import tests
			sonador_ftests.addTests(testloader.loadTestsFromModule(tests))

		# Load a test by module name
		elif '.' in tpattern:
			logger.info('Load test module "%s"' % tpattern)
			sonador_ftests.addTests(testloader.loadTestsFromName(tpattern))

		# Unsupported pattern
		else:
			raise ValueError('Unsupported test pattern: "%s"' % tpattern)

	# Run test suite
	set_testenv(args)
	result = runner.run(sonador_ftests)
	sys.exit(not result.wasSuccessful())
