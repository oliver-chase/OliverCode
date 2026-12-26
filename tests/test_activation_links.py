"""Tests for _check_activation_links: a dangling or misdirected ~/.claude link fails health and names the fix."""

import unittest

from _support import load_script, looked, temp_dir

health_checks = load_script("scripts/lib/health_checks.py")
launchd = load_script("scripts/lib/launchd.py")


class TestActivationLinks(unittest.TestCase):
    def run_check(self, claude, oc=None, skills_root=None):
        (claude / "agents").mkdir(exist_ok=True)
        for name in launchd.AGENT_LINKS:
            (claude / name).write_text("x")
        return looked(health_checks._check_activation_links, claude, oc or claude / "no-oc", skills_root)

    def test_broken_rules_link_fails_and_prints_the_fix(self):
        claude = temp_dir(self)
        (claude / "CLAUDE.md").symlink_to(claude / "gone" / "CLAUDE.md")
        (result, text) = self.run_check(claude)
        self.assertEqual(result[1], 1)
        self.assertIn("olivercode install", text)
        self.assertIn("CLAUDE.md", text)

    def test_sound_links_report_no_problem(self):
        claude = temp_dir(self)
        target = claude / "real.md"
        target.write_text("x")
        (claude / "CLAUDE.md").symlink_to(target)
        (claude / "VOICE.md").symlink_to(target)
        (result, _) = self.run_check(claude)
        self.assertEqual(result, (1, 0, 0, 0))

    def test_broken_skill_link_fails(self):
        claude = temp_dir(self)
        target = claude / "real.md"
        target.write_text("x")
        (claude / "CLAUDE.md").symlink_to(target)
        (claude / "skills").mkdir()
        (claude / "skills" / "audit").symlink_to(claude / "nowhere")
        self.assertEqual(self.run_check(claude)[0][1], 1)
        # an unlinked skill, a real folder and a link to another checkout fail; a fresh clone warns
        root = temp_dir(self, resolve=True)
        claude, oc, vault = root / "claude", root / "oc", root / "vault"
        (claude / "skills").mkdir(parents=True)
        (claude / "CLAUDE.md").symlink_to(root)
        folders = {}
        for base, name in ((oc / "skills", "alpha"), (oc / "skills", "beta"), (vault / "family", "gamma"), (vault, "delta")):
            folders[name] = base / name
            folders[name].mkdir(parents=True)
            (base / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: x\n---\n")

        def links(**by_name):  # name -> target folder, "folder" for a real folder, None for no link
            for old in (claude / "skills").iterdir():
                old.rmdir() if old.is_dir() and not old.is_symlink() else old.unlink()
            for name, target in by_name.items():
                if target == "folder":
                    (claude / "skills" / name).mkdir()
                elif target:
                    (claude / "skills" / name).symlink_to(target)
            return self.run_check(claude, oc, vault)

        every = {name: folder for name, folder in folders.items()}
        rows = (
            ("all linked", every, (1, 0, 0, 0), "activation links resolve"),
            ("unlinked", {**every, "beta": None}, (0, 1, 0, 0), "beta: not linked"),
            ("real folder", {**every, "delta": "folder"}, (0, 1, 0, 0), "delta: a folder, not a link"),
            ("another checkout", {**every, "gamma": folders["alpha"]}, (0, 1, 0, 0), f"expected {folders['gamma']}"),
            ("fresh clone", {"gamma": folders["gamma"], "delta": folders["delta"]}, (0, 0, 0, 1), "not the machine's installed OliverCode"),
        )
        for case, wanted, counts, said in rows:
            with self.subTest(case):
                result, text = links(**wanted)
                self.assertEqual(counts, result)
                self.assertIn(said, text)

    def test_a_missing_reader_definition_fails_and_names_the_install_command(self):
        claude = temp_dir(self)
        (claude / "CLAUDE.md").symlink_to(claude)
        (claude / "agents").mkdir(exist_ok=True)
        for name in launchd.AGENT_LINKS:
            if name != "agents/audit-reader.md":
                (claude / name).write_text("x")
        (result, text) = looked(health_checks._check_activation_links, claude, claude / "no-oc")
        self.assertEqual(result[1], 1)
        self.assertIn("agents/audit-reader.md", text)
        self.assertIn("olivercode install", text)

    def test_no_install_is_a_warning_and_not_a_failure(self):
        self.assertEqual(self.run_check(temp_dir(self))[0], (0, 0, 0, 1))
