import os, imp, glob


mpath, mfilename = os.path.split(__file__)
MODULE_FILES = [os.path.split(p)[1] for p in glob.glob(os.path.join(mpath, '*.py'))]

# Remove current file if located in list
if mfilename in MODULE_FILES:
	MODULE_FILES.remove(mfilename)

from .tests_sonadoracl_global import *
from .tests_sonadoracl_local_view import *
from .tests_sonadoracl_modify_remove import *
from .tests_sonadoracl_local_comments import *
from .tests_sonadoracl_query import *
from .tests_sonadoracl_worklist_security import *
from .tests_sonadoracl_roles import *
from .tests_sonadoracl_manage import *
from .tests_ext_ordering import *
from .tests_ext_worklist_procedures import *
from .tests_ext_userpref import *
from .tests_deferred_deletion import *
