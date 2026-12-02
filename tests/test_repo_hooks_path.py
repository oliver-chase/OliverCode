"""Gates and checks fit any repo (#1049): the repo's own hooks path and the hook check health runs."""

import unittest

from _support import REPO_ROOT, git, load_script, scratch_repo, temp_dir

load_script("scripts/olivercode", "olivercode_launcher")
from lib import cmd_fleet, health_checks, repo_profiles  # noqa: E402  (load_script put scripts/ on the path)


def put(repo, name, text=""):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class HooksPathTests(unittest.TestCase):
    def test_a_repo_with_its_own_husky_hooks_keeps_core_hooks_path(self):
        repo = scratch_repo(temp_dir(self))
        put(repo, ".husky/pre-commit", "true\n")
        git(repo, "config", "core.hooksPath", ".husky")
        self.assertEqual(repo_profiles.own_hooks_path(repo), ".husky")
        cmd_fleet._set_hooks_path(repo)
        self.assertEqual(git(repo, "config", "core.hooksPath").stdout.strip(), ".husky")
        self.assertEqual(health_checks.stopped_hook(repo, REPO_ROOT), "")

    def test_a_hooks_path_folder_with_no_hook_file_is_not_the_repos_own_hooks(self):
        repo = scratch_repo(temp_dir(self))
        put(repo, "scripts/build.sh", "true\n")
        git(repo, "config", "core.hooksPath", "scripts")
        self.assertEqual(repo_profiles.own_hooks_path(repo), "")
        self.assertEqual(bool(health_checks.stopped_hook(repo, REPO_ROOT)), True)

    def test_a_repo_with_no_hooks_path_gets_githooks(self):
        repo = scratch_repo(temp_dir(self))
        cmd_fleet._set_hooks_path(repo)
        self.assertEqual(git(repo, "config", "core.hooksPath").stdout.strip(), ".githooks")


if __name__ == "__main__":
    unittest.main()
