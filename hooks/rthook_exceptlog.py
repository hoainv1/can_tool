"""
Runtime hook: redirect stdout/stderr to a log file so Python-level
import errors are visible even in windowed mode.
"""
import sys
import os
import traceback

_log = os.path.join(os.path.expanduser("~"), "can_tool_crash.log")

def _excepthook(exc_type, exc_value, exc_tb):
    with open(_log, "w") as f:
        traceback.print_exception(exc_type, exc_value, exc_tb, file=f)

sys.excepthook = _excepthook

# Redirect stderr so C-extension import errors are captured
try:
    sys.stderr = open(_log + ".stderr", "w")
except Exception:
    pass
