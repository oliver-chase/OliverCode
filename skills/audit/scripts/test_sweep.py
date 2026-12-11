import atexit
import shutil
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import sweep


def commit(root):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=test", "-c", "user.email=test@localhost", "commit", "-qm", "t"], check=True)


def git_repo(files):
    root = Path(tempfile.mkdtemp())
    atexit.register(shutil.rmtree, root, True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for rel, body in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(body)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    return root


ROWS_FILES = {
    "scripts/lib/gitfiles.py": "import subprocess\n\ndef run(repo, *args):\n"
                               "    return subprocess.run(['git', '-C', repo, *args])\n\n"
                               "def head(repo):\n    return subprocess.run("
                               "['git', '-C', repo, 'rev-parse', 'HEAD'])\n",
    "scripts/lib/local_config.py": "import json\n\ndef load():\n"
                                   "    return json.loads(open('olivercode.local.json').read())\n\n"
                                   "DEFAULTS = {'cap': 100, 'zone': 'local'}\n",
    "scripts/lib/work.py": (
        "import gitfiles\nimport subprocess\nimport sys\n\n"
        "def twice(repo):\n    a = gitfiles.run(repo, 'rev-parse', 'HEAD')\n"
        "    b = gitfiles.run(repo, 'rev-parse', 'HEAD')\n    return a, b\n\n"
        "def once(repo):\n    return gitfiles.run(repo, 'log', 'main')\n\n"
        "def raw():\n    return subprocess.run(['gh', 'pr', 'list'])\n\n"
        "def settings():\n    return open('olivercode.local.json').read()\n\n"
        "def stop():\n    sys.exit('Refused: no story named')\n\n"
        "def guarded():\n    sys.exit('Refused: tested text')\n"),
    "olivercode.local.example.json": '{"cap": 50, "zone": "local"}\n',
    "tests/test_work.py": "def test_it(self):\n    self.assertIn('Refused: tested text', out)\n"
                          "    self.assertNotIn('no file holds this', out)\n"
                          "    self.assertNotIn('Refused: tested text', out)\n",
}


class SweepRowsTest(unittest.TestCase):
    def test_each_kind_flags_its_shape_and_spares_the_clean_one(self):
        found = {(k, w, d) for k, w, d in sweep.sweep(git_repo(ROWS_FILES), similar=False)}
        expected = [
            ("repeat-call", "scripts/lib/work.py:7",
             "twice repeats gitfiles.run(repo, 'rev-parse', 'HEAD')"),
            ("raw-subprocess", "scripts/lib/work.py:14", "raw runs gh outside the repo's helper"),
            ("raw-subprocess", "scripts/lib/gitfiles.py:4", "run runs git with no timeout"),
            ("raw-subprocess", "scripts/lib/gitfiles.py:7",
             "head runs git outside the repo's helper"),
            ("fixed-branch", "scripts/lib/work.py:11", "main"),
            ("direct-config-read", "scripts/lib/work.py:17",
             "reads olivercode.local.json outside scripts/lib/local_config.py"),
            ("example-drift", "olivercode.local.example.json",
             "cap is 50, scripts/lib/local_config.py has 100"),
            ("absent-text", "tests/test_work.py:3", "no file holds this"),
            ("untested-refusal", "scripts/lib/work.py:20", "Refused: no story named"),
        ]
        for kind, where, detail in expected:
            with self.subTest(where):
                self.assertIn((kind, where, detail), found)
                self.assertEqual(sum(e[0] == kind for e in expected),
                                 sum(k == kind for k, _, _ in found),
                                 sorted(r for r in found if r[0] == kind))


class SweepTest(unittest.TestCase):
    def test_flags_unused_and_test_only_and_no_length_row(self):
        root = git_repo({
            "scripts/lib/a.py": "def used():\n    pass\n\ndef dead():\n    pass\n\ndef only_tested():\n    pass\n",
            "scripts/lib/b.py": "from a import used\nused()\n" + "x = 1\n" * 401,
            "tests/test_a.py": "from a import only_tested\nonly_tested()\n",
        })
        found = sweep.sweep(root)
        rows = {(k, d) for k, _, d in found}
        self.assertIn(("unused-def", "dead"), rows)
        self.assertIn(("test-only", "only_tested"), rows)
        self.assertNotIn(("unused-def", "used"), rows)
        self.assertNotIn("oversized", {k for k, _ in rows})  # length is never a row

    def test_a_def_named_only_in_prose_or_async_is_still_flagged(self):
        root = git_repo({"scripts/lib/m.py": "def helper_in_docs():\n    pass\n\nasync def run_loop():\n    pass\n",
                         "docs/notes.md": "Call helper_in_docs and run_loop.\n"})
        self.assertEqual({"helper_in_docs", "run_loop"}, {d for k, _, d in sweep.sweep(root) if k == "unused-def"})

    def test_each_single_repo_case_flags_exactly_its_expected_rows(self):
        cases = [
            ({"scripts/check.py": "x = 1\n", "scripts/run_check.py": "x = 1\n", "README.md": "Run scripts/run_check.py daily.\n"},
             ("orphan",), "", {"scripts/check.py"}),
            ({"scripts/lib/m.py": "def shared():\n    pass\n", "scripts/lib/n.py": "from m import shared\nshared()\n",
              "tests/test_m.py": "from m import shared\nshared()\n", "README.md": "See scripts/lib/n.py.\n"},
             ("orphan", "test-only", "unused-def"), "m.py", set()),
            ({"scripts/pkg/m.py": "def helper():\n    pass\n\ndef top():\n    helper()\n    return 1\n",
              "scripts/pkg/n.py": "from scripts.pkg.m import top\ntop()\n"},
             ("unused-def", "orphan"), "m.py", set()),
            ({"scripts/olivercode": "#!/usr/bin/env python3\nfrom lib.cmd_x import run\nfrom lib import cmd_y, cmd_z\n",
              "scripts/lib/cmd_x.py": "x = 1\n", "scripts/lib/cmd_y.py": "x = 1\n", "scripts/lib/cmd_z.py": "x = 1\n"},
             ("orphan",), "", set()),
            ({"scripts/word.py": "x = 1\n", "scripts/used.py": "x = 1\n", "scripts/run.sh": "python3 used.py\n",
              "README.md": "Count the word total. Start from word templates. Run scripts/run.sh.\n"},
             ("orphan",), "", {"scripts/word.py"}),
            ({"docs/repo-structure-contract.md": "# Contract\n", "scripts/docs_check.py": "x = 1\n",
              "core/hooks/gates/pii.sh": "x = 1\n", "core/hooks/gates/secrets.sh": "x = 1\n",
              "scripts/build.py": 'GATES = "gates"\nfor g in ["pii"]:\n    pass\n'},
             ("orphan",), "", {"core/hooks/gates/secrets.sh", "scripts/docs_check.py", "scripts/build.py"}),
        ]
        cases += [
            ({"scripts/lib/intake.py": "REPEAT_HOURS = 24\n\ndef stale(age):\n    return age > REPEAT_HOURS\n\ndef late(delta):\n    return delta > timedelta(hours=72)\n",
              "tests/test_intake.py": "from intake import stale\nassert stale(25)\n"},
             ("edge",), "intake.py", {"scripts/lib/intake.py:4", "scripts/lib/intake.py:7"}),
            ({"scripts/lib/intake.py": "REPEAT_HOURS = 24\n\ndef stale(age):\n    return age > REPEAT_HOURS\n\ndef late(delta):\n    return delta > timedelta(hours=72)\n",
              "tests/test_intake.py": "from intake import REPEAT_HOURS, stale\nassert stale(REPEAT_HOURS)\nassert late(72)\n"},
             ("edge",), "intake.py", set()),
            ({"scripts/lib/cli.py": 'MIN_GH_TEXT = "2.48"\n', "tests/test_health_checks.py": 'import cli\nassert cli.MIN_GH_TEXT == "2.48"\n',
              "tests/test_other.py": 'x = "2.48"\n'},
             ("pinned-literal",), "", {"tests/test_health_checks.py:2"}),
            ({"scripts/lib/m.py": "def run(a, b=1, *, c=2):\n    pass\n\ndef solo():\n    pass\n\ndef twice():\n    pass\n",
              "scripts/lib/n.py": "from m import run, solo, twice\n\ndef go():\n    run(1, c=3)\n    solo()\n    twice()\n    twice()\n"},
             ("unpassed-param",), "m.py", {"scripts/lib/m.py:1"}),
            ({"scripts/olivercode": 'if cmd == "update":\n    pass\nif cmd == "sync-hooks":\n    pass\n', "scripts/lib/run.py": "x = 1\n",
              "docs/guide.md": "Run `olivercode headsdown stop` first.\n`olivercode update` is fine.\nSee `_worktrees/foo/bar.py` and `scripts/lib/run.py`.\n"
                               "Creates: `docs/new.md`, then `docs/new.md` again.\nPlain olivercode headsdown is prose.\n"},
             ("stale-name",), "", {"docs/guide.md:1", "docs/guide.md:3"}),
            ({"scripts/olivercode": 'if cmd == "update":\n    pass\n', "scripts/lib/cmd.py": '"""Runs `olivercode headsdown stop` on each repo."""\n'},
             ("stale-name",), "", {"scripts/lib/cmd.py:1"}),
            ({"docs/a.md": "Run `olivercode headsdown`.\nSee `scripts/gone/a.md`.\n"}, ("stale-name",), "", {"docs/a.md:2"}),
            ({"scripts/lib/a.py": "def sum_sizes(items):\n    total = 0\n    for item in items:\n        total += item.size\n    if total > 9:\n        log('big')\n    return total\n",
              "tests/test_a.py": "def check_sizes(items):\n    total = 0\n    for item in items:\n        total += item.size\n    if total > 9:\n        log('big')\n    return total\n"},
             ("similar",), "", {"scripts/lib/a.py:1", "tests/test_a.py:1"}),
            ({"scripts/lib/m.py": "def run():\n    pass\n", "tests/test_m.py": "import unittest\nimport m\n\n\nclass Good(unittest.TestCase):\n"
              "    def test_a(self):\n        m.run()\n\n\nclass Bad(unittest.TestCase):\n    def test_b(self):\n        self.assertEqual(1, 1)\n"},
             ("misplaced-test",), "", {"tests/test_m.py:10"}),
            ({"tests/test_c.py": "import unittest\n\nclass C(unittest.TestCase):\n    def test_x(self):\n        run()\n\n"
              "    def test_z(self):\n        assert run()\n"},
             ("no-assert",), "", {"tests/test_c.py:4"}),
            ({f"tests/test_{n}.py": "import unittest\n\nclass T(unittest.TestCase):\n    def test_x(self):\n"
              "        first = make()\n        second = first.run()\n        self.assertEqual(second, 3)\n" for n in "ab"},
             ("duplicate-test",), "", {"tests/test_b.py:4"}),
            ({"tests/test_a.py": "import unittest\nfrom test_b import helper\n\n\nclass A(unittest.TestCase):\n    def test_a(self):\n        helper()\n",
              "tests/test_b.py": "def helper():\n    pass\n"},
             ("misplaced-test",), "", {"tests/test_a.py:2"}),
            ({"scripts/lib/u.py": "import os\nimport sys\nfrom a import b as c\nprint(sys.argv, c)\n"}, ("unused-import",), "", {"scripts/lib/u.py:1"}),
        ]
        for i, (files, kinds, only, expected) in enumerate(cases):
            with self.subTest(case=i):
                flagged = {r[1] for r in sweep.sweep(git_repo(files)) if r[0] in kinds and only in r[1]}
                self.assertEqual(expected, flagged)

    def test_a_shortcut_comment_is_debt_and_never_a_candidate(self):
        root = git_repo({"scripts/lib/a.py": "# shortcut: 500 rows, move to sqlite\ndef f():\n    pass\n",
                         "tests/test_a.py": "# shortcut: fixture only\n",
                         "docs/LIMITS.json": json.dumps(
                             {"longFunctions": {"f": {"lines": 90, "because": "one pass"}}})})
        rows = sweep.sweep(root)
        long = "long function f, about 90 lines, because one pass"
        self.assertEqual([("debt", "docs/LIMITS.json", long),
                          ("debt", "scripts/lib/a.py:1", "500 rows, move to sqlite")],
                         sorted(r for r in rows if r[0] == "debt"))
        self.assertEqual([], [r for r in rows if r[0] != "debt" and r[1] == "scripts/lib/a.py:1"])
