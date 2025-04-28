import os, copy, logging, argparse

from sonador.apisettings import SONADOR_VERIFY_SSL
from sonador.parser import ENV_MAPPINGS as SONADOR_ENV_MAPPINGS


ENV_MAPPINGS = copy.copy(SONADOR_ENV_MAPPINGS)
ENV_MAPPINGS.update({
	'verifyssl': SONADOR_VERIFY_SSL
})


def set_testenv(args):
	'''	Update the test environment variables to match the values provided by the arguments.
	'''
	for arg, env in ENV_MAPPINGS.items():
		if getattr(args, arg, None) is not None:
			os.environ[env] = str(getattr(args, arg))
			