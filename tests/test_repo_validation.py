"""Gates and checks fit any repo (#1049): the template's validate script and the deploy rollback issue."""

import json
import shutil
import subprocess
import sys
import unittest

from _support import REPO_ROOT, scratch_repo, temp_dir


def put(repo, name, text=""):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class ValidateTemplateTests(unittest.TestCase):
    def test_a_package_json_test_script_with_no_npm_fails_instead_of_passing(self):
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


if __name__ == "__main__":
    unittest.main()
