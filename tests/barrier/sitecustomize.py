'''	Test-only barrier at the recorded-step boundary of the deletion worker
	(oak-tree/medical-imaging/sonador-ftests#5, section 5). It is loaded only into the Orthanc
	containers of a disposable test deployment, by putting this directory first on their
	`PYTHONPATH` and setting `SONADOR_FTESTS_BARRIER_DIR`; the plugin's source is not changed.

	While the file `hold` exists in the barrier directory, a worker that has recorded a step (its
	instances are `executing` and committed) stops before its native delete call. It writes
	`reached-<epoch>` with the step's instance identifiers, then waits until `hold` is removed. Waiting
	releases the interpreter lock, so the instance's other Python views keep answering.

	Python imports one `sitecustomize`; the one this shadows (the distribution's) is loaded too.
'''
import importlib.abc, importlib.machinery, importlib.util, json, os, sys, time

BARRIER = os.environ.get('SONADOR_FTESTS_BARRIER_DIR')
TARGET = 'sonador_orthanc.deferred.worker'
HERE = os.path.dirname(os.path.abspath(__file__))


def gate(worker, real):
	def native_delete(publicids):
		hold = os.path.join(BARRIER, 'hold')
		if os.path.exists(hold):
			with open(os.path.join(BARRIER, 'reached-%s' % worker.epoch), 'w') as f:
				json.dump(sorted(publicids), f)
			while os.path.exists(hold):
				time.sleep(0.05)
		return real(publicids)
	return native_delete


def patch(module):
	original = module.Worker.__init__

	def __init__(self, *args, **kwargs):
		original(self, *args, **kwargs)
		self.native_delete = gate(self, self.native_delete)
	module.Worker.__init__ = __init__


class Loader(importlib.abc.Loader):
	def __init__(self, inner):
		self.inner = inner

	def create_module(self, spec):
		return self.inner.create_module(spec)

	def exec_module(self, module):
		self.inner.exec_module(module)
		patch(module)


class Finder(importlib.abc.MetaPathFinder):
	def find_spec(self, name, path, target=None):
		if name != TARGET:
			return None
		spec = importlib.machinery.PathFinder.find_spec(name, path)
		if spec is not None and spec.loader is not None:
			spec.loader = Loader(spec.loader)
		return spec


if BARRIER:
	sys.meta_path.insert(0, Finder())

# The distribution's sitecustomize, which this module shadows
_other = importlib.machinery.PathFinder.find_spec('sitecustomize', [p for p in sys.path if os.path.abspath(p or '.') != HERE])
if _other is not None and _other.loader is not None:
	_module = importlib.util.module_from_spec(_other)
	_other.loader.exec_module(_module)
