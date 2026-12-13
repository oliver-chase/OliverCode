"""Tests for skill_weight.py and the weight table of check_skill_structure.py: the route rows and the weight row (SKILL-WEIGHT-1).

Run from this scripts/ folder: python3 -m unittest test_skill_weight
The fixture holds one referenced file, one unreferenced reference, one called script, and one uncalled script.
"""

import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_skill_structure as C  # noqa: E402
import skill_weight  # noqa: E402


def make_skill(root, *, extra=None):
    skill = Path(root) / "fixture-skill"
    (skill / "references").mkdir(parents=True)
    (skill / "scripts").mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: fixture-skill\ndescription: >\n  Builds a fixture. Two words more.\n---\n\n"
        "Load `references/used.md`. Run `scripts/used.py`.\n", encoding="utf-8")
    (skill / "references" / "used.md").write_text("Used by a step.\n", encoding="utf-8")
    (skill / "scripts" / "used.py").write_text("print('used')\n", encoding="utf-8")
    if extra is None or "orphan" in extra:
        (skill / "references" / "orphan.md").write_text("No step loads this.\n", encoding="utf-8")
    if extra is None or "uncalled" in extra:
        (skill / "scripts" / "uncalled.py").write_text("print('nothing runs this')\n", encoding="utf-8")
    return skill


class RouteRows(unittest.TestCase):
    def test_a_row_adds_up_the_files_it_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill = make_skill(tmp, extra=())
            (skill / "references" / "big.md").write_text("word " * 30, encoding="utf-8")
            (skill / "SKILL.md").write_text("---\nname: fixture-skill\n---\n| Task | Load |\n|---|---|\n"
                                           "| Build it | `references/used.md`, `references/big.md` |\n", encoding="utf-8")
            rows = skill_weight.route_rows(skill)
        self.assertEqual(rows, [(34, ["references/used.md", "references/big.md"], "Build it")])
        with tempfile.TemporaryDirectory() as tmp:
            skill = make_skill(tmp, extra=())
            (skill / "SKILL.md").write_text("---\nname: fixture-skill\n---\n- Build it: `references/used.md`\n", encoding="utf-8")
            self.assertEqual(skill_weight.route_rows(skill)[0][1:], (["references/used.md"], "Build it"))


class WeightRow(unittest.TestCase):
    def test_bad_fixture_flags_the_orphan_and_the_uncalled_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            row = skill_weight.weight_row(make_skill(tmp))
        self.assertEqual(sorted(row["unref"]), ["references/orphan.md", "scripts/uncalled.py"])
        self.assertEqual(row["uncalled"], ["scripts/uncalled.py"])
        self.assertEqual(row["unloaded"], ["references/orphan.md"])

    def test_a_script_named_only_by_an_import_is_untested(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill = make_skill(tmp, extra=())
            tests = skill.parent / "tests" / skill.name
            tests.mkdir(parents=True)
            (tests / "test_smoke.py").write_text("import used\n", encoding="utf-8")
            self.assertEqual(skill_weight.weight_row(skill)["untested"], ["scripts/used.py"])
            (tests / "test_smoke.py").write_text("import used\nassert used.run() == 1\n", encoding="utf-8")
            self.assertEqual(skill_weight.weight_row(skill)["untested"], [])
            # A module imported under another name is exercised through that name.
            (tests / "test_smoke.py").write_text("import used as U\nassert U.run() == 1\n", encoding="utf-8")
            self.assertEqual(skill_weight.weight_row(skill)["untested"], [])
            (tests / "test_smoke.py").write_text("import used as U\n", encoding="utf-8")
            self.assertEqual(skill_weight.weight_row(skill)["untested"], ["scripts/used.py"])
            # A name inside a longer word is not a test of the script.
            (tests / "test_smoke.py").write_text("reused = 1\nunused_value = 2\n", encoding="utf-8")
            self.assertEqual(skill_weight.weight_row(skill)["untested"], ["scripts/used.py"])

    def test_counts_and_description(self):
        with tempfile.TemporaryDirectory() as tmp:
            row = skill_weight.weight_row(make_skill(tmp, extra=()))
        self.assertEqual(row["files"], 3)
        self.assertEqual(row["desc_words"], 6)
        self.assertGreater(row["skill_lines"], 3)

    def test_each_weight_case_writes_its_files_and_reads_one_row_value(self):
        cases = (
            # A module imported by its stem is called.
            ({"scripts/helper.py": "X = 1\n", "scripts/used.py": "import helper\n"}, "uncalled", []),
            # The router loads `modes/<mode>.md` by pattern.
            ({"modes/extract.md": "Mode.\n", "SKILL.md": "---\nname: fixture-skill\ndescription: Builds a fixture.\n---\n\n"
              "Load `references/used.md`, `modes/<mode>.md`. Run `scripts/used.py`.\n"}, "unref", []),
            # A component named without its extension is named.
            ({"Tile.jsx": "export default 1;\n", "references/used.md": "Use the Tile component.\n"}, "unref", []),
            # The dist folder is not counted.
            ({"dist/build.zip": "zip"}, "files", 3),
            # Exempt names never count.
            ({"README.md": "x\n", "DECISIONS.md": "x\n", "test_used.py": "x\n"}, "unref", []),
            # A stem inside a longer word, or named only by its own test, is not a reference
            # (F208).
            ({"references/used.md": "the unwidgeted plan\n",
              "scripts/widget.py": "print('widget')\n", "test_widget.py": "widget.run()\n"},
             "unref", ["scripts/widget.py"]),
        )
        for extra, key, expected in cases:
            with self.subTest(key=key, extra=sorted(extra)), tempfile.TemporaryDirectory() as tmp:
                skill = make_skill(tmp, extra=())
                for rel, text in extra.items():
                    (skill / rel).parent.mkdir(parents=True, exist_ok=True)
                    (skill / rel).write_text(text, encoding="utf-8")
                self.assertEqual(skill_weight.weight_row(skill)[key], expected)


class WeightTable(unittest.TestCase):
    def test_most_unreferenced_ranks_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            heavy = make_skill(Path(tmp) / "a")
            clean = make_skill(Path(tmp) / "b", extra=())
            with mock.patch.object(C, "SKILLS_ROOT", Path(tmp)):
                rows = C.weight_table([clean, heavy])
        self.assertEqual([len(r["unref"]) for r in rows], [2, 0])


if __name__ == "__main__":
    unittest.main()
