"""Tests for scripts/lib/local_config.py: machine paths stay out of tracked files."""
import json
import os
import subprocess
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from _support import REPO_ROOT, started, temp_dir  # noqa: E402
from lib import cmd_install, local_config  # noqa: E402


class LocalConfig(unittest.TestCase):
    def setUp(self):
        self.file = temp_dir(self) / "olivercode.local.json"
        started(self, mock.patch.object(local_config, "LOCAL_FILE", self.file))
        started(self, mock.patch.dict(os.environ, {}, clear=False))
        for key in ("OLIVERCODE_SKILLS_ROOT", "OLIVERCODE_LOCAL_CONFIG"):
            os.environ.pop(key, None)

    def write(self, data):
        self.file.write_text(json.dumps(data))

    def test_backlog_config_reads_the_engine_branch_copy_for_a_maintainer_only(self):
        """An engineBranch names where OliverCode's settings are read; else the checkout's copy."""
        repo = temp_dir(self) / "oc"
        (repo / "docs").mkdir(parents=True)
        def git(*a):
            subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
        git("init", "-q", "-b", "staging")
        git("remote", "add", "origin", "https://github.com/me/oc.git")
        (repo / local_config.BACKLOG_CONFIG).write_text('{"errorEpic": 2561}')
        git("add", ".")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
        (repo / local_config.BACKLOG_CONFIG).write_text('{"errorEpic": 722}')
        started(self, mock.patch.object(local_config, "OC_ROOT", repo))
        for engine, want in (("staging", 2561), (None, 722)):
            with self.subTest(engine=engine):
                self.write({"engineBranch": engine})
                self.assertEqual(local_config.backlog_config(repo)["errorEpic"], want)
        other = temp_dir(self) / "other"  # a second repo with its own origin reads its own copy whatever the engine branch
        (other / "docs").mkdir(parents=True)
        subprocess.run(["git", "-C", str(other), "init", "-q"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(other), "remote", "add", "origin", "https://github.com/me/other.git"], check=True, capture_output=True)
        (other / local_config.BACKLOG_CONFIG).write_text('{"errorEpic": 9}')
        self.write({"engineBranch": "staging"})
        self.assertEqual(9, local_config.backlog_config(other)["errorEpic"])

    def test_a_maintainer_is_an_install_whose_settings_name_an_engine_branch(self):
        for saved, want in (({}, False), ({"engineBranch": None}, False), ({"engineBranch": ""}, False), ({"engineBranch": "staging"}, True)):
            with self.subTest(saved=saved):
                self.write(saved)
                self.assertIs(want, local_config.is_maintainer())

    def test_the_builder_limit_follows_cores_and_memory_unless_the_owner_sets_it(self):
        """#1055: half the cores or the memory in GB less 4, whichever is smaller, and never below 1."""
        for cores, mem_gb, want in ((8, 8, 4), (16, 32, 8), (2, 4, 1), (16, 8, 4)):
            with mock.patch.object(local_config.os, "cpu_count", return_value=cores), \
                    mock.patch.object(local_config.os, "sysconf", side_effect=lambda name: 2**30 if name == "SC_PAGE_SIZE" else mem_gb):
                self.assertEqual(want, local_config.default_builders())
        with mock.patch.object(local_config, "default_builders", return_value=4):
            self.write({"maxBuilders": 6})
            self.assertEqual(6, local_config.max_builders())
            self.write({"maxBuilders": 1})
            self.assertEqual(1, local_config.max_builders())
            for bad in (0, -2, "four", True, 2.5):
                self.write({"maxBuilders": bad})
                self.assertEqual(4, local_config.max_builders(), bad)

    def test_the_default_builder_limit_is_four_at_most(self):
        """#1672: the default is at most 4 builders, however many cores and how much memory the machine has."""
        with mock.patch.object(local_config, "default_builders", return_value=8):
            self.assertEqual(4, local_config.max_builders())

    def test_the_example_sets_no_key_that_changes_a_default_and_still_loads(self):
        """#1872, #2076, #2374: the example holds every key the code reads at its DEFAULTS value, so copied as the local file it changes no default."""
        example = json.loads((Path(__file__).resolve().parent.parent / "olivercode.local.example.json").read_text())
        self.assertEqual({k: v for k, v in example.items() if k != "_comment"}, local_config.DEFAULTS)
        self.write(example)
        self.assertEqual(local_config.load_local(), example)

    def test_the_file_supplies_paths_with_tilde_expanded(self):
        self.write({"privateRepos": {"notes": "~/v"}, "skillsRoot": "/s"})
        self.assertEqual(local_config.private_repos(), {"notes": Path.home() / "v"})
        self.assertEqual(local_config.skills_root(), Path("/s"))

    def test_the_skills_root_environment_variable_wins_over_the_file(self):
        self.write({"skillsRoot": "/from-file"})
        os.environ["OLIVERCODE_SKILLS_ROOT"] = "/from-env"
        self.assertEqual(local_config.skills_root(), Path("/from-env"))

    def test_the_config_variable_names_another_file_and_devnull_reads_nothing(self):
        self.write({"privateRepos": {"notes": "/real/notes"}})
        other = self.file.parent / "other.json"
        other.write_text(json.dumps({"skillsRoot": "/s2"}))
        os.environ["OLIVERCODE_LOCAL_CONFIG"] = str(other)
        self.assertEqual((local_config.skills_root(), local_config.private_repos()), (Path("/s2"), {}))
        os.environ["OLIVERCODE_LOCAL_CONFIG"] = os.devnull
        self.assertEqual((local_config.skills_root(), local_config.private_repos()), (None, {}))

    def test_the_owner_zone_shows_its_daylight_abbreviation(self):
        """#1386: local_time formats in the owner's timeZone, with the abbreviation that zone has at that time."""
        self.write({"timeZone": "America/Los_Angeles"})
        with mock.patch.object(local_config, "load_local", wraps=local_config.load_local) as read:
            shown = [local_config.local_time(datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)) for _ in range(3)]
        self.assertEqual(["05:00 PDT"] * 3, shown)
        self.assertEqual(1, read.call_count)  # #2076: a loop of local_time calls reads the local file once

    def test_no_time_zone_set_or_an_unknown_zone_shows_this_computers_zone(self):
        """No timeZone, and a zone the database does not hold, both fall back to this computer's zone (#1386, #1904)."""
        for saved in ({}, {"timeZone": "Mars/Olympus"}):
            self.write(saved)
            with mock.patch.dict(os.environ, {"TZ": "Asia/Tokyo"}):
                time.tzset()
                shown = local_config.local_time(datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc))
            time.tzset()
            self.assertEqual("21:00 JST", shown)


class ConvergeLocalConfig(unittest.TestCase):
    """#1295: install leaves the local file with the keys this version reads, each repo once, and repo paths that exist."""

    def setUp(self):
        self.root = temp_dir(self)
        self.file = self.root / "olivercode.local.json"
        self.fleet = self.root / "repos"
        self.fleet.mkdir()
        self.home = self.root / "home"
        started(self, mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(self.file), "OLIVERCODE_HOME": str(self.home)}))

    def write(self, data):
        self.file.write_text(json.dumps(data))

    def read(self):
        return json.loads(self.file.read_text())

    def checkout(self, name, origin):
        path = self.fleet / name
        path.mkdir()
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", f"https://github.com/me/{origin}.git"], check=True)
        return path

    def test_a_key_the_version_no_longer_reads_is_removed_once_backed_up_and_named(self):
        self.write({"retiredKey": ["old"], "maxBuilders": 3, "repoRoot": str(self.fleet)})
        lines = cmd_install._converge_local_config()
        self.assertEqual(self.read(), {"maxBuilders": 3, "repoRoot": str(self.fleet)})
        self.assertTrue(any(line.startswith("[REMOVED] retiredKey") for line in lines), lines)
        backups = list((self.home / "backups").iterdir())
        self.assertEqual(len(backups), 1)
        self.assertEqual(json.loads(backups[0].read_text())["retiredKey"], ["old"])

    def test_a_value_the_user_chose_is_kept(self):
        """A pinned validationTurns is a listed key, so install keeps it."""
        saved = {"maxBuilders": 3, "repoRoot": str(self.fleet), "validationTurns": 2, "rescuedDays": 60, "organizationNames": ["Acme"]}
        self.write(saved)
        self.assertEqual(cmd_install._converge_local_config(), [])
        self.assertEqual(self.read(), saved)

    def test_a_repo_that_moved_points_at_its_checkout_and_one_with_no_checkout_is_kept_and_named_missing(self):
        """#1873: a folder on an unmounted drive is not forgotten; one warning line names it and the file keeps it."""
        moved = self.checkout("alpha", "alpha")
        self.write({"repoRoot": str(self.fleet), "repoPaths": {"alpha": str(self.root / "gone-alpha"), "beta": str(self.root / "gone-beta")}})
        lines = cmd_install._converge_local_config()
        self.assertEqual(self.read()["repoPaths"], {"alpha": str(moved), "beta": str(self.root / "gone-beta")})
        self.assertTrue(any(line.startswith("[MOVED] repoPaths.alpha") for line in lines), lines)
        self.assertEqual(sum("repoPaths.beta" in line for line in lines), 1, lines)
        self.assertTrue(any(line.startswith("[MISSING] repoPaths.beta") for line in lines), lines)
        self.assertEqual(cmd_install._converge_local_config(), [f"[MISSING] repoPaths.beta: no folder at {self.root / 'gone-beta'} and no checkout of beta under {self.fleet}, so it is kept"])

    def test_a_list_names_each_repo_once(self):
        self.write({"repoRoot": str(self.fleet), "otherDeviceRepos": ["my-repo", "other", "My-repo"]})
        lines = cmd_install._converge_local_config()
        self.assertEqual(self.read()["otherDeviceRepos"], ["my-repo", "other"])
        self.assertTrue(any(line.startswith("[DEDUPED] otherDeviceRepos") for line in lines), lines)

    def test_a_second_run_changes_nothing_and_writes_no_backup(self):
        self.write({"retiredKey": [], "repoRoot": str(self.fleet)})
        cmd_install._converge_local_config()
        self.assertEqual(cmd_install._converge_local_config(), [])
        self.assertEqual(len(list((self.home / "backups").iterdir())), 1)


class VoiceFile(unittest.TestCase):
    def setUp(self):
        self.home = temp_dir(self)
        started(self, mock.patch.object(local_config, "LOCAL_FILE", self.home / "olivercode.local.json"))

    def test_default_is_the_shipped_voice_and_an_owner_file_wins(self):
        with mock.patch.dict(os.environ, {"OLIVERCODE_VOICE_FILE": ""}):
            self.assertEqual(local_config.voice_file(), REPO_ROOT / "docs" / "VOICE.md")
        mine = self.home / "mine.md"
        mine.write_text("my voice")
        with mock.patch.dict(os.environ, {"OLIVERCODE_VOICE_FILE": str(mine)}):
            self.assertEqual(local_config.voice_file(), mine)

    def test_a_missing_owner_file_falls_back_to_the_shipped_voice(self):
        with mock.patch.dict(os.environ, {"OLIVERCODE_VOICE_FILE": str(self.home / "none.md")}):
            self.assertEqual(local_config.voice_file(), REPO_ROOT / "docs" / "VOICE.md")
