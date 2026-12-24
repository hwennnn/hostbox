"""Disable Linux process dumps before starting the egress proxy."""

import ctypes
import sys

from .control import main

PR_SET_DUMPABLE = 4
if sys.platform == "linux" and ctypes.CDLL(None).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0):
    raise SystemExit("the proxy stayed dumpable")
sys.exit(main(sys.argv[1:]))
