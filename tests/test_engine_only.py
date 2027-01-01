"""An OliverCode clone is engine only: personal files are refused at commit (#819). The Engine-only check section of docs/GATES.md describes it."""

import json
import subprocess
import sys
import unittest

from _support import REPO_ROOT, git, scratch_repo, temp_dir

FLEET_NAME = "alpha-repo"
CHECKOUT_NAME = "ledger"  # an ordinary word, named as a checkout under repoRoot


def make_repo(case, files):
    """A scratch engine checkout with FILES staged. Its machine config names one private repo, FLEET_NAME, and a checkout named CHECKOUT_NAME under repoRoot."""
    base = temp_dir(case)
    repo = scratch_repo(base / "repo")
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    (base / CHECKOUT_NAME / ".git").mkdir(parents=True)
    config = base / "local.json"
    config.write_text(json.dumps({"repoRoot": str(base), "privateRepos": {FLEET_NAME: str(base / FLEET_NAME)}}))
    case.config = config
    return repo


def gate(repo, config):
    """Run the gate on the staged files, as the commit hook passes them."""
    paths = git(repo, "diff", "--cached", "--name-only").stdout.split()
    return subprocess.run([sys.executable, "-m", "lib.engine_only", *paths], cwd=repo, capture_output=True, text=True,
                          env={"PYTHONPATH": str(REPO_ROOT / "scripts"), "OLIVERCODE_LOCAL_CONFIG": str(config),
                               "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"})


class StagedGate(unittest.TestCase):
    def test_a_staged_personal_story_is_refused_with_a_pointer_to_the_fleet_repo(self):
        repo = make_repo(self, {"docs/stories/one.md": "A story.\n", "docs/note.md": f"Work on owner/{FLEET_NAME} next.\n",
                                "docs/ledger.md": f"See owner/{CHECKOUT_NAME}.\n"})
        done = gate(repo, self.config)
        self.assertEqual(done.returncode, 1)
        self.assertIn("docs/stories/one.md", done.stdout)
        self.assertIn("docs/note.md names a fleet repo", done.stdout)
        self.assertIn("docs/ledger.md names a fleet repo", done.stdout)
        self.assertIn("private repo of your own", done.stdout)

    def test_a_staged_config_is_refused(self):
        for path, why in (("olivercode.local.json", "olivercode.local.json"), (".secrets/key", "is a secret")):
            with self.subTest(path):
                done = gate(make_repo(self, {path: "{}\n"}), self.config)
                self.assertEqual(done.returncode, 1)
                self.assertIn(why, done.stdout)

    def test_generic_files_pass(self):
        repo = make_repo(self, {"scripts/tool.py": "print(1)\n", "docs/guide.md": f"The {CHECKOUT_NAME} holds the totals.\n",
                                "olivercode.local.example.json": "{}\n", ".secrets/README.md": "Keys stay here.\n"})
        done = gate(repo, self.config)
        self.assertEqual((done.returncode, done.stdout), (0, ""))

    def test_with_no_paths_the_whole_checkout_is_checked(self):
        repo = make_repo(self, {"docs/stories/one.md": "A story.\n"})
        git(repo, "commit", "-q", "--no-verify", "-m", "in with the hook off")
        done = gate(repo, self.config)
        self.assertEqual(done.returncode, 1)
        self.assertIn("docs/stories/one.md", done.stdout)

    def test_the_commit_gate_lists_the_check(self):
        checks = json.loads((REPO_ROOT / "docs" / "SUITE-CHECKS.json").read_text())["checks"]
        self.assertIn("lib.engine_only", " ".join(c["command"] for c in checks if "*" in c["files"]))
