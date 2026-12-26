"""Verify both module names access the same SDK, commands and local state."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from controlled_agent import Engine as PreviousEngine
from controlled_agent.plans import Fault as PreviousFault
from steprelay import Engine, Fault
from steprelay.__main__ import default_db


class UpgradeTests(unittest.TestCase):
    def test_shared_sdk_types(self):
        self.assertIs(PreviousEngine, Engine)
        self.assertIs(PreviousFault, Fault)

    def test_both_module_commands(self):
        def example(module):
            return subprocess.check_output(
                [sys.executable, "-m", module, "example"], timeout=10
            )
        self.assertEqual(example("controlled_agent"), example("steprelay"))

    def test_previous_state_and_explicit_database(self):
        with tempfile.TemporaryDirectory() as root, patch.object(Path, "home", return_value=Path(root)), \
                patch.dict(os.environ, {}, clear=True):
            current = Path(root) / ".local/state/steprelay/runs.sqlite3"
            previous = Path(root) / ".local/state/controlled-agent/runs.sqlite3"
            self.assertEqual(default_db(), current)
            Engine(previous)
            self.assertEqual(default_db(), previous)
            Engine(current)
            self.assertEqual(default_db(), current)
            os.environ["CA_DB"] = "custom.sqlite3"
            self.assertEqual(default_db(), "custom.sqlite3")
