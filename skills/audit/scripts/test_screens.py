import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))

import screens
from lib import model

FIXTURE = Path(__file__).parent / "fixtures" / "screens-app"
SERVE = ["python3", "-m", "http.server", "{port}", "--bind", "127.0.0.1", "--directory", str(FIXTURE)]

def _sealed_inside():
    """True when this run is already inside a sandbox-exec, which cannot run inside itself."""
    return os.environ.get(model.SEALED_ENV) == "1" or sys.platform == "darwin" and subprocess.run(["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "true"], capture_output=True).returncode != 0


WHY_NOT = "skipped inside a sealed run" if _sealed_inside() else "" if any(shutil.which(c) for c in screens.CHROMES) else "no Chrome"


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class OpenTests(unittest.TestCase):
    def setUp(self):
        if WHY_NOT:
            print(f"test_screens: {WHY_NOT}", file=sys.stderr)
    def test_start_refuses_outside_and_stop_leaves_nothing(self):
        if WHY_NOT:
            return
        app = screens.start_app(".", SERVE)
        pids = [p.pid for p in app.procs]
        try:
            title = app.send("Runtime.evaluate", {"expression": "document.title"})["result"]["value"]
            self.assertEqual(title, "Sample app")
            self.assertTrue(app.send("Page.navigate", {"url": "http://192.0.2.1/"}).get("errorText"))
            self.assertTrue((app.base / "profile").is_dir())
        finally:
            screens.stop_app(app)
        self.assertFalse(app.base.exists())
        self.assertFalse(any(alive(p) for p in pids))

    def test_not_opened_says_why_and_leaves_no_folder(self):
        if WHY_NOT:
            return
        with self.assertRaisesRegex(screens.AppNotOpened, "App not opened: no `screenApp`"):
            screens.start_app(".", [])
        before = set(Path(os.environ.get("TMPDIR", "/tmp")).glob("screens-*"))
        with self.assertRaisesRegex(screens.AppNotOpened, "App not opened: .*exited 3"):
            screens.start_app(".", ["sh", "-c", "exit 3"])
        self.assertEqual(set(Path(os.environ.get("TMPDIR", "/tmp")).glob("screens-*")), before)

    def test_presses_name_dead_and_error_not_clean_and_count_unpressed(self):
        bodies = ["Controls: Export button downloads a file, Save button saves the name, Cancel button closes the screen\nScreens: mockups/a.png"]
        effects = [{"screen": "/", "control": c, "effect": e} for c, e in (("Export", "change"), ("Save", "change"), ("Cancel", ""), ("Help", "dialog"))]
        wrong, bare = screens._wrong_lines(effects, screens._clauses(bodies))  # a control that differs from its line is named, one with none is listed
        self.assertEqual([(w["control"], w["what"]) for w in wrong],
                         [("Export", "line `Export button downloads a file`, effect change"), ("Cancel", "line `Cancel button closes the screen`, effect none")])
        self.assertEqual(bare, ["Help"])
        rec = {"opened": True, "gap": "", "screens": ["/"], "pressed": 1, "left": ["Later"], "wrong": [], "no_line": ["Help"], "comparison": "`cmp` exited 1:\nbox moved"}
        for part in ("Nothing wrong found.", "Left unpressed: `Later`.", "No line: `Help`.", "Drawing comparison: did not pass: `cmp` exited 1"):
            self.assertIn(part, screens.table(rec))
        self.assertIn("App not opened", screens.table(screens.audit(os.devnull)))  # a repo with no app
        if WHY_NOT:
            return
        app = screens.start_app(".", SERVE)
        try:
            found = screens.press_controls(app)
            self.assertEqual([(d["screen"], d["control"]) for d in found["dead"]], [("/", "Does nothing")])
            self.assertEqual([(d["screen"], d["control"]) for d in found["errors"]], [("/", "Export")])
            self.assertEqual((found["pressed"], found["unpressed"]), (5, 0))
            left = screens.press_controls(app, limit=2)
            self.assertEqual((left["pressed"], left["unpressed"]), (2, 3))
            self.assertEqual(screens.press_controls(app, seconds=-1)["unpressed"], 5)
        finally:
            screens.stop_app(app)


if __name__ == "__main__":
    unittest.main()
