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

    def test_audit_reader_limit_caps_readers(self):
        import local_config
        orig = os.environ.get('AUDIT_READER_LIMIT')
        try:
            # Test: when AUDIT_READER_LIMIT is set, readers are capped at that value
            os.environ['AUDIT_READER_LIMIT'] = '2'
            # Reload to pick up new env var
            import importlib
            importlib.reload(local_config)
            result = local_config.audit_reader_limit()
            self.assertEqual(2, result)

            # Test: when AUDIT_READER_LIMIT is not set, falls back to max_helpers
            del os.environ['AUDIT_READER_LIMIT']
            importlib.reload(local_config)
            result = local_config.audit_reader_limit()
            self.assertEqual(local_config.max_helpers(), result)
        finally:
            if orig:
                os.environ['AUDIT_READER_LIMIT'] = orig
            elif 'AUDIT_READER_LIMIT' in os.environ:
                del os.environ['AUDIT_READER_LIMIT']
            import importlib
            importlib.reload(local_config)

    def test_audit_reader_limit_is_applied_in_main(self):
        from io import StringIO
        import importlib
        orig = os.environ.get('AUDIT_READER_LIMIT')
        try:
            os.environ['AUDIT_READER_LIMIT'] = '3'
            importlib.reload(load_guard)
            captured = StringIO()
            with mock.patch.object(os, 'getloadavg', return_value=(2, 2, 2)), mock.patch.object(sys, 'stdout', captured):
                result = load_guard.main()
            self.assertEqual(0, result)
            self.assertIn("readers: 3", captured.getvalue())
        finally:
            if orig:
                os.environ['AUDIT_READER_LIMIT'] = orig
            elif 'AUDIT_READER_LIMIT' in os.environ:
                del os.environ['AUDIT_READER_LIMIT']
            importlib.reload(load_guard)
