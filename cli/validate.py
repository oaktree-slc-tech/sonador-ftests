import six, os, logging, argparse
from collections.abc import Iterable

from client.utils.urls import validate_url
from client.utils.logs import LOGGING_LEVELS

from sonador.validate import validate_sonador_connection_args, validate_sonador_connection_credentials

logger = logging.getLogger(__name__)


def validate_args(args):
	'''	Ensure user-provided arguments meet the requirements to interface with the Sonador, MinIO, and
		Kafka interfaces.

		@input args: arguments to be validated
		@returns int: exit code
	'''
	# Validate Sonador API and credentials
	exitcode = validate_sonador_connection_args(args, 0)
	exitcode = validate_sonador_connection_credentials(args, exitcode)

	return exitcode

