"""`layer_check.py`: imports may only point down the layers in docs/LAYERS.json."""

import contextlib
import io
import json
import unittest

from _support import load_script, temp_dir

layer_check = load_script("scripts/lib/layer_check.py")


class LayerCheck(unittest.TestCase):
    def setUp(self):
        self.root = temp_dir(self, "olivercode-layers-")
        (self.root / "scripts" / "lib").mkdir(parents=True)
        (self.root / "docs").mkdir()
        self.module("low", "")
        self.module("high", "import low\n")

    def module(self, name, text):
        (self.root / "scripts" / "lib" / f"{name}.py").write_text(text, encoding="utf-8")

    def layers(self, baseline=(), high=("high",)):
        spec = {"layers": {"basics": ["low"], "commands": list(high)}, "baseline": list(baseline)}
        (self.root / "docs" / "LAYERS.json").write_text(json.dumps(spec), encoding="utf-8")

    def run_check(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            return layer_check.check(str(self.root)), out.getvalue()

    def test_downward_import_passes(self):
        self.layers()
        self.assertEqual(self.run_check()[0], 0)

    def test_new_upward_import_names_both_files_at_top_or_in_a_function(self):
        self.layers()
        for text in ("from lib import high\n", "def f():\n    from lib.high import x\n", "def f():\n    import high\n"):
            self.module("low", text)
            code, out = self.run_check()
            self.assertEqual(code, 1, text)
            self.assertIn("scripts/lib/low.py", out)
            self.assertIn("scripts/lib/high.py", out)

    def test_baseline_upward_import_passes(self):
        self.module("low", "from . import high\n")
        self.layers(baseline=["low -> high"])
        self.assertEqual(self.run_check()[0], 0)

    def test_baseline_entry_for_a_gone_import_fails(self):
        self.layers(baseline=["low -> high"])
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("low -> high", out)

    def test_module_in_no_layer_fails(self):
        self.layers(high=())
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("scripts/lib/high.py is in no layer", out)

    def test_repo_with_no_layer_file_is_not_checked(self):
        self.module("low", "import high\n")
        self.assertEqual(self.run_check(), (0, ""))


if __name__ == "__main__":
    unittest.main()
