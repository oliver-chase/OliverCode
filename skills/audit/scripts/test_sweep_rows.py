import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import sweep

FILES = {
    "scripts/lib/gitfiles.py": "import subprocess\n\ndef run(repo, *args):\n"
                               "    return subprocess.run(['git', '-C', repo, *args])\n\n"
                               "def head(repo):\n    return subprocess.run(['git', '-C', repo, 'rev-parse', 'HEAD'])\n",
    "scripts/lib/local_config.py": "import json\n\ndef load():\n    return json.loads(open('olivercode.local.json').read())\n\nDEFAULTS = {'cap': 100, 'zone': 'local'}\n",
    "scripts/lib/work.py": (
        "import gitfiles\nimport subprocess\nimport sys\n\n"
        "def twice(repo):\n    a = gitfiles.run(repo, 'rev-parse', 'HEAD')\n    b = gitfiles.run(repo, 'rev-parse', 'HEAD')\n    return a, b\n\n"
        "def once(repo):\n    return gitfiles.run(repo, 'log', 'main')\n\n"
        "def raw():\n    return subprocess.run(['gh', 'pr', 'list'])\n\n"
        "def settings():\n    return open('olivercode.local.json').read()\n\n"
        "def stop():\n    sys.exit('Refused: no story named')\n\n"
        "def guarded():\n    sys.exit('Refused: tested text')\n"),
    "olivercode.local.example.json": '{"cap": 50, "zone": "local"}\n',
    "tests/test_work.py": "def test_it(self):\n    self.assertIn('Refused: tested text', out)\n"
                          "    self.assertNotIn('no file holds this', out)\n    self.assertNotIn('Refused: tested text', out)\n",
}


class SweepRowsTest(unittest.TestCase):
    def test_each_kind_flags_its_shape_and_spares_the_clean_one(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        for rel, body in FILES.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(body)
        subprocess.run(["git", "-C", str(root), "add", "."], check=True)
        found = {(k, w, d) for k, w, d in sweep.sweep(root, similar=False)}
        expected = [
            ("repeat-call", "scripts/lib/work.py:7", "twice repeats gitfiles.run(repo, 'rev-parse', 'HEAD')"),
            ("raw-subprocess", "scripts/lib/work.py:14", "raw runs gh outside the repo's helper"),
            ("raw-subprocess", "scripts/lib/gitfiles.py:4", "run runs git with no timeout"),
            ("raw-subprocess", "scripts/lib/gitfiles.py:7", "head runs git outside the repo's helper"),
            ("fixed-branch", "scripts/lib/work.py:11", "main"),
            ("direct-config-read", "scripts/lib/work.py:17", "reads olivercode.local.json outside scripts/lib/local_config.py"),
            ("example-drift", "olivercode.local.example.json", "cap is 50, scripts/lib/local_config.py has 100"),
            ("absent-text", "tests/test_work.py:3", "no file holds this"),
            ("untested-refusal", "scripts/lib/work.py:20", "Refused: no story named"),
        ]
        for kind, where, detail in expected:
            with self.subTest(where):
                self.assertIn((kind, where, detail), found)
                self.assertEqual(sum(e[0] == kind for e in expected), sum(k == kind for k, _, _ in found),
                                 sorted(r for r in found if r[0] == kind))


if __name__ == "__main__":
    unittest.main()
