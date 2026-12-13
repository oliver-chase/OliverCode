"""Gates and checks fit any repo (#1049): the repo's own hooks path, the hook check health runs, the template's validate script and the deploy rollback issue."""

import json
import shutil
import subprocess
import sys
import unittest

from _support import REPO_ROOT, git, load_script, scratch_repo, temp_dir

load_script("scripts/olivercode", "olivercode_launcher")
from lib import cmd_fleet, health_standards, repo_gates  # noqa: E402  (load_script put scripts/ on the path)


def put(repo, name, text=""):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class HooksPathTests(unittest.TestCase):
    def test_a_repo_with_its_own_husky_hooks_keeps_core_hooks_path_and_has_no_stopped_hook(self):
        repo = scratch_repo(temp_dir(self))
        put(repo, ".husky/pre-commit", "true\n")
        git(repo, "config", "core.hooksPath", ".husky")
        self.assertEqual(repo_gates.own_hooks_path(repo), ".husky")
        cmd_fleet.repo_gates.set_hooks_path(repo)
        self.assertEqual(git(repo, "config", "core.hooksPath").stdout.strip(), ".husky")
        self.assertEqual(health_standards.stopped_hook(repo, REPO_ROOT), "")

    def test_a_hooks_path_folder_with_no_hook_file_is_not_the_repos_own_hooks_and_health_reports_it_stopped(self):
        repo = scratch_repo(temp_dir(self))
        put(repo, "scripts/build.sh", "true\n")
        git(repo, "config", "core.hooksPath", "scripts")
        self.assertEqual(repo_gates.own_hooks_path(repo), "")
        self.assertTrue(health_standards.stopped_hook(repo, REPO_ROOT))

    def test_a_repo_with_no_hooks_path_gets_githooks(self):
        repo = scratch_repo(temp_dir(self))
        cmd_fleet.repo_gates.set_hooks_path(repo)
        self.assertEqual(git(repo, "config", "core.hooksPath").stdout.strip(), ".githooks")


class ValidateTemplateTests(unittest.TestCase):
    def test_a_package_json_test_script_with_no_npm_fails_saying_npm_is_missing_instead_of_passing(self):
        repo = scratch_repo(temp_dir(self))
        put(repo, "package.json", json.dumps({"scripts": {"test": "echo RAN-TEST"}}))
        put(repo, "scripts/validate.sh", (REPO_ROOT / "core/templates/project/scripts/validate.sh").read_text())
        bin_dir = temp_dir(self) / "bin"  # only the tools the template needs, so npm is absent
        bin_dir.mkdir()
        for tool in ("bash", "dirname", "grep"):
            (bin_dir / tool).symlink_to(shutil.which(tool))
        (bin_dir / "python3").symlink_to(sys.executable)
        result = subprocess.run(["bash", str(repo / "scripts/validate.sh")], cwd=repo, env={"PATH": str(bin_dir)}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("npm is not installed", result.stdout)
        self.assertNotIn("=== validate: passed ===", result.stdout)

    def test_the_deploy_issue_says_rollback_failed_when_the_rollback_fails(self):
        text = (REPO_ROOT / "core/templates/deploy/deploy.yml.tmpl").read_text()
        self.assertIn("id: rollback", text)
        self.assertIn("steps.rollback.outcome == 'success' && 'rolled back' || 'ROLLBACK FAILED'", text)
        self.assertIn("failure() && (steps.deploy.outcome == 'failure' || steps.live.outcome == 'failure')", text)


if __name__ == "__main__":
    unittest.main()
