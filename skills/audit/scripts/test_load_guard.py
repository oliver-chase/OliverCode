import io
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', '..', 'scripts', 'lib'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', '..', 'tests'))

import _support  # noqa: F401  isolates the local config

import load_guard


class LoadGuardTest(unittest.TestCase):
    def test_readers_and_mutations_step_down_as_load_passes_the_core_count_and_twice_it(self):
        for load, expected in ((2, (12, True)), (8, (12, True)), (10, (6, False)), (16, (6, False)), (17, (0, False)), (350, (0, False))):
            self.assertEqual(expected, load_guard.advice(load, 8), load)

    def test_the_reader_limit_is_the_env_cap_else_one_helper_and_main_applies_it(self):
        import local_config
        for env, expected in (({"AUDIT_READER_LIMIT": "2"}, 2), ({"AUDIT_READER_LIMIT": "0"}, 1), ({}, 1)):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                if not env:
                    os.environ.pop("AUDIT_READER_LIMIT", None)
                self.assertEqual(expected, local_config.audit_reader_limit())
        captured = io.StringIO()
        with mock.patch.dict(os.environ, {"AUDIT_READER_LIMIT": "3"}), mock.patch.object(os, "getloadavg", return_value=(2, 2, 2)), \
                mock.patch.object(sys, "stdout", captured):
            self.assertEqual(0, load_guard.main())
        self.assertIn("readers: 3", captured.getvalue())
