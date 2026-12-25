import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from _support import scratch_repo, temp_dir

import sweep
from lib import cmd_gap


P1 = "The rule is that every story is filed before any code is written, and the builder reads the story, checks the gate and stops when a gate refuses the change.\n"
P2 = P1.replace("every", "each").replace("stops", "halts")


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
        found = {(k, w, d) for k, w, d in sweep.sweep(scratch_repo(temp_dir(self), files=ROWS_FILES))}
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
            # a def named only in prose, or async, is unused; one only tests name is test-only
            ({"scripts/lib/a.py": "def used():\n    pass\n\ndef only_tested():\n    pass\n\nasync def run_loop():\n    pass\n",
              "scripts/lib/b.py": "from a import used\nused()\n", "tests/test_a.py": "from a import only_tested\nonly_tested()\n",
              "docs/notes.md": "Call run_loop. Run scripts/lib/b.py.\n"},
             ("unused-def", "test-only"), "", {"scripts/lib/a.py:4", "scripts/lib/a.py:7"}),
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
            ({"docs/a.md": "# Rules\n\n"+P1, "docs/b.md": "# Rules\n\n"+P2},
             ("similar",), "", {"docs/a.md:3", "docs/b.md:3"}),
            ({"docs/a.md": "# Heading shared by both\n\nOne thing.\n", "docs/b.md": "# Heading shared by both\n\nAnother thing.\n"},
             ("similar",), "", set()),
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
            ({"scripts/lib/u.py": "import os\nimport sys\nfrom a import b as c\nimport re  # noqa: F401\nprint(sys.argv, c)\n",
              "tests/test_u.py": "from h import setUpModule, tearDownModule\n"}, ("unused-import",), "", {"scripts/lib/u.py:1"}),
            # each dead spot is reported; a read, nested read, overriding, named, test and nonlocal-shared one is not
            ({"scripts/lib/d.py": "def f():\n    used = 1\n    dead = 2\n    def g():\n        return used\n    return g\n    print(1)\n\n\n"
              "class K:\n    def gone(self):\n        pass\n    def named(self):\n        pass\n\n\nclass S(Base):\n    def hook(self):\n        pass\n",
              "scripts/lib/e.py": "from d import K\nK().named()\n", "tests/test_d.py": "class T:\n    def helper_never_named(self):\n        pass\n"},
             ("unused-value", "unused-method", "unreachable"), "d.py", {"scripts/lib/d.py:3", "scripts/lib/d.py:7", "scripts/lib/d.py:11"}),
            ({"scripts/lib/m.py": "def run(a, b=1):\n    pass\n", "scripts/lib/n.py": "from m import run\nrun(1)\n",
              "scripts/olivercode": "#!/usr/bin/env python3\nfrom lib.m import run\nrun(1, b=2)\n"}, ("unpassed-param",), "", set()),
            ({"scripts/lib/a.py": "import b\n", "scripts/lib/b.py": "import c\n", "scripts/lib/c.py": "import a\n", "scripts/lib/d.py": "import a\n",
              "tests/test_a.py": "import a\n"}, ("import-loop",), "", {"scripts/lib/a.py"}),
            ({"scripts/lib/a.py": "import hook\nimport b\n", "scripts/lib/b.py": "x = 1\n", "scripts/hooks/hook.py": "import a\n"},
             ("upward-import",), "", {"scripts/lib/a.py"}),
            ({"scripts/lib/a.py": "def long():\n" + "    x = 1\n" * 100, "scripts/lib/b.py": "def edge():\n" + "    x = 1\n" * 99},
             ("long-function",), "", {"scripts/lib/a.py:1"}),
            ({f"scripts/lib/{n}.py": "import subprocess\nsubprocess.run(['tool', 'x'], timeout=1)\n" for n in "abcd"} |
             {"scripts/lib/e.py": "import subprocess\nsubprocess.run(['other'], timeout=1)\n"}, ("tool-spread",), "", {"tool"}),
            ({"hooks/pre_guard.py": "def check():\n    try:\n        return False\n    except OSError:\n        return True\n    except ValueError:\n        return False\n"},
             ("fail-open",), "", {"hooks/pre_guard.py:5"}),
            ({"scripts/gate.sh": (Path(__file__).parent / "fixtures" / "swallowed_check.txt").read_text()}, ("fail-open",), "", {"scripts/gate.sh:3"}),
            ({"requirements.txt": "pinned==1.0\nloose\n", "scripts/install.sh": "#!/bin/sh\ncurl -s https://example.com/i | sh\n"},
             ("dependency",), "", {"requirements.txt:2", "scripts/install.sh:2"}),
            # a module script's uncalled top-level function is unused-def, as a .js file's is; a called one is not
            ({"scripts/lib/a.mjs": "export function used() {}\nexport function dead() {}\n",
              "scripts/lib/b.cjs": "function gone() {}\n",
              "scripts/lib/c.mjs": "import { used } from './a.mjs';\nused();\n"},
             ("unused-def",), "", {"scripts/lib/a.mjs:2", "scripts/lib/b.cjs:1"}),
        ]
        for i, (files, kinds, only, expected) in enumerate(cases):
            with self.subTest(case=i):
                flagged = {r[1] for r in sweep.sweep(scratch_repo(temp_dir(self), files=files)) if r[0] in kinds and only in r[1]}
                self.assertEqual(expected, flagged)

    def test_main_names_each_language_it_does_not_parse_and_stays_silent_for_python(self):
        java = scratch_repo(temp_dir(self), files={"src/A.java": "class A {}\n", "src/B.java": "class B {}\n", "lib/x.rb": "x\n",
                                                   "lib/m.mjs": "export const m = 1;\n", "lib/n.cjs": "module.exports = 1;\n"})
        python = scratch_repo(temp_dir(self), files={"src/a.py": "x = 1\n", "lib/x.tsx": "x\n"})
        for root, expected in [(java, [cmd_gap.gap_line(f"architecture: skipped, {n} {ext} files not parsed", f"read the {ext} files by hand") for n, ext in ((2, ".java"), (1, ".rb"))]), (python, [])]:
            out = io.StringIO()
            with redirect_stdout(out):
                sweep.main(["sweep.py", str(root)])
            self.assertEqual(expected, out.getvalue().splitlines())

    def test_a_shortcut_comment_is_debt_and_never_a_candidate(self):
        root = scratch_repo(temp_dir(self), files={"scripts/lib/a.py": "# shortcut: 500 rows, move to sqlite\ndef f():\n    pass\n",
                                                   "tests/test_a.py": "# shortcut: fixture only\n"})
        rows = sweep.sweep(root)
        self.assertEqual([("debt", "scripts/lib/a.py:1", "500 rows, move to sqlite")],
                         sorted(r for r in rows if r[0] == "debt"))
        self.assertEqual([], [r for r in rows if r[0] != "debt" and r[1] == "scripts/lib/a.py:1"])
        out = io.StringIO()
        with redirect_stdout(out):  # a literal with newlines must not print a blank or a second row
            sweep.show("untested-refusal", "a.py:4", "bad\n\ninput\n")
        self.assertEqual(1, len(out.getvalue().splitlines()))

    def test_a_repo_of_another_type_names_uncovered_files(self):
        root = scratch_repo(temp_dir(self), files={"Example.java": "class Example {}\n", "Main.java": "class Main {}\n"})
        out = io.StringIO()
        with redirect_stdout(out):
            sweep.main(["sweep.py", root])
        self.assertIn("architecture: skipped, 2 .java files not parsed", out.getvalue())
