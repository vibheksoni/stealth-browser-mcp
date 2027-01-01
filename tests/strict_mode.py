"""Shared module setup for tests of the rules on exposed servers."""

import os
import unittest
from unittest import mock


def setUpModule():
    """Turn on strict mode for the importing test module."""
    environment = mock.patch.dict(os.environ, {"STEALTH_STRICT": "1"})
    environment.start()
    unittest.addModuleCleanup(environment.stop)
