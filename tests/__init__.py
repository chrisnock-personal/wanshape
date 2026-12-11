"""Unit tests never touch the user's systemd or state: the timer calls are
stubbed, and XDG_STATE_HOME points at a throw-away directory.

The real functions stay available in REAL_TIMER for tests/test_timer.py.
"""

import atexit
import os
import shutil
import tempfile
from unittest import mock

from wanshape import timer as _timer

REAL_TIMER = {name: getattr(_timer, name) for name in ("cancel", "schedule", "check_available")}
for _name in REAL_TIMER:
    mock.patch.object(_timer, _name, lambda *a, **k: None).start()

_STATE = tempfile.mkdtemp(prefix="wanshape-tests-")
os.environ["XDG_STATE_HOME"] = _STATE
atexit.register(shutil.rmtree, _STATE, ignore_errors=True)
