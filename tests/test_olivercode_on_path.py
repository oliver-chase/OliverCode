"""The olivercode command on PATH: `olivercode` runs from any new zsh or bash shell after install (#777). Every test runs in a temp HOME."""

import os
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, load_script, quiet, temp_dir

load_script("scripts/olivercode", "olivercode_launcher_path")
from lib import cmd_install, cmd_health, launcher  # noqa: E402

BASE_PATH = "/usr/bin:/bin"


class PathCase(unittest.TestCase):
    def setUp(self):
        self.home = temp_dir(self, "oc-path-home-", resolve=True)
        self.enterContext(mock.patch.object(Path, "home", staticmethod(lambda: self.home)))
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.home), "PATH": BASE_PATH,
                                                       "SHELL": "/bin/zsh"}))
        self.enterContext(mock.patch.object(cmd_install, "_unset_hooks", return_value=([], False)))  # REPO_ROOT keeps its own core.hooksPath
        self.enterContext(mock.patch.object(cmd_install, "_inherit_memory"))  # and gains no memory link
        self.link = self.home / ".local" / "bin" / "olivercode"

    def install(self):
        return quiet(cmd_install.command_install, REPO_ROOT)

    def shell_finds(self, shell, *flags):
        """Run a real new shell with a clean environment and return what `command -v olivercode` prints."""
        exe = shutil.which(shell)
        if not exe:
            self.skipTest(f"{shell} is not installed")
        env = {"HOME": str(self.home), "PATH": BASE_PATH, "ZDOTDIR": str(self.home)}
        out = subprocess.run([exe, *flags, "-c", "command -v olivercode"], env=env, capture_output=True, text=True)
        return out.stdout.strip()


class TestInstall(PathCase):
    def test_install_links_the_launcher_to_this_checkout(self):
        code, out = self.install()
        self.assertEqual(0, code, out)
        self.assertEqual(REPO_ROOT.resolve() / "scripts" / "olivercode", Path(os.readlink(self.link)))
        self.assertIn("[LINKED] ~/.local/bin/olivercode", out)
        self.assertIn("[ALREADY] ~/.local/bin/olivercode", self.install()[1])

    def test_every_new_zsh_and_bash_shell_finds_it(self):
        for name in (".bashrc", ".bash_profile"):  # bash's own files get the block when they exist
            (self.home / name).write_text("")
        self.install()
        want = str(self.link)
        for shell, flags in (("zsh", ()), ("zsh", ("-l",)), ("bash", ("-l",)), ("bash", ("-i",))):
            with self.subTest(shell=shell, flags=flags):
                self.assertEqual(want, self.shell_finds(shell, *flags))

    def test_no_profile_line_when_local_bin_is_already_on_the_path(self):
        os.environ["PATH"] = f"{self.home}/.local/bin:{BASE_PATH}"
        self.install()
        self.assertFalse(any(f.exists() for f in launcher.profile_files()))

    def test_a_zsh_only_home_gains_no_bash_file(self):
        out = self.install()[1]
        self.assertIn("(.zshenv, created)", out)
        self.assertEqual([True, False, False], [f.exists() for f in launcher.profile_files()])

    def test_a_rerun_does_not_repeat_the_profile_block(self):
        self.install()
        self.install()
        for f in filter(Path.exists, launcher.profile_files()):
            self.assertEqual(1, f.read_text().count(launcher.BLOCK_START), f)

    def test_a_moved_checkout_replaces_the_stale_link(self):
        self.link.parent.mkdir(parents=True)
        self.link.symlink_to("/old/place/OliverCode/scripts/olivercode")
        self.install()
        self.assertEqual(REPO_ROOT.resolve() / "scripts" / "olivercode", Path(os.readlink(self.link)))
        self.assertEqual([], list(self.link.parent.glob("olivercode.pre-olivercode*")))

    def test_a_foreign_file_is_backed_up(self):
        self.link.parent.mkdir(parents=True)
        self.link.write_text("mine\n")
        _, out = self.install()
        self.assertEqual("mine\n", self.link.with_name("olivercode.pre-olivercode").read_text())
        self.assertIn("[BACKED-UP]", out)

    def test_unreadable_startup_files_keep_their_bytes_and_a_plain_one_gets_the_block(self):
        files = [self.home / n for n in (".zshenv", ".bashrc", ".bash_profile")]
        raw = b"export A=1\xff\n"
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin"}):
            for f in files:
                f.write_bytes(raw)
            out = "\n".join(launcher.install_launcher(REPO_ROOT, [], cmd_install.set_aside))
            for f in files:
                self.assertEqual(raw, f.read_bytes())
                self.assertIn(f"[SKIPPED] {f.name}", out)
            for f in files:
                f.unlink()
            files[0].write_text("export A=1\n", encoding="utf-8")
            launcher.install_launcher(REPO_ROOT, [], cmd_install.set_aside)
        text = files[0].read_text(encoding="utf-8")
        self.assertTrue(text.startswith("export A=1\n") and launcher.BLOCK_START in text)


class TestUninstall(PathCase):
    def test_a_new_shell_finds_nothing_after_uninstall(self):
        self.install()
        self.assertTrue(self.shell_finds("zsh"))
        quiet(cmd_install.command_uninstall, REPO_ROOT)
        self.assertFalse(self.link.is_symlink())
        for shell, flags in (("zsh", ()), ("bash", ("-l",))):
            self.assertEqual("", self.shell_finds(shell, *flags))

    def test_uninstall_keeps_text_the_person_wrote_in_their_profile(self):
        zshenv = self.home / ".zshenv"
        zshenv.write_text("export KEEP=1\n")
        self.install()
        quiet(cmd_install.command_uninstall, REPO_ROOT)
        self.assertEqual("export KEEP=1\n", zshenv.read_text())

    def test_uninstall_keeps_a_file_that_is_not_an_olivercode_link(self):
        self.link.parent.mkdir(parents=True)
        self.link.write_text("mine\n")
        _, out = quiet(cmd_install.command_uninstall, REPO_ROOT)
        self.assertEqual("mine\n", self.link.read_text())
        self.assertIn("[KEPT] ~/.local/bin/olivercode", out)


class TestHealth(PathCase):
    def health(self):
        still = ("_check_remotes_resolve", "_check_long_claude", "_check_pressure", "_check_temp_folder", "_check_sleep", "_check_gh_version")  # live machine readings, not the launcher lines
        with mock.patch.object(cmd_health, "_claude_dir", lambda: self.home / ".claude"), \
                mock.patch.multiple(cmd_health, **{name: mock.Mock(return_value=[]) for name in still}):
            return quiet(cmd_health.command_health)[1]

    def lines(self, out):
        return [l for l in out.splitlines() if "`olivercode`" in l]

    def test_a_missing_link_fails_and_names_install(self):
        self.install()
        self.link.unlink()
        line = self.lines(self.health())[0]
        self.assertTrue(line.lstrip().startswith("[FAIL]") and "olivercode install" in line, line)

    def test_the_persons_own_path_line_passes_from_the_daily_job(self):
        own = (
            (".zshrc", 'export PATH="$HOME/.local/bin:$PATH"'),
            (".zprofile", "PATH=$PATH:~/.local/bin"),
            (".zshenv", "path+=(${HOME}/.local/bin)"),
            (".profile", f'[ -d "$HOME/.local/bin" ] && PATH="{self.home}/.local/bin/:$PATH"'),
        )
        with mock.patch.dict(os.environ, {"PATH": f"{self.link.parent}:{BASE_PATH}"}):
            self.install()  # from a shell that finds the folder, so install writes no block
        for name, line in own:
            with self.subTest(name=name, line=line):
                startup = self.home / name
                startup.write_text(line + "\n")
                out = self.lines(self.health())[0]
                startup.unlink()
                self.assertTrue(out.lstrip().startswith("[OK]"), out)

    def test_a_line_that_does_not_add_the_folder_fails(self):
        self.install()
        for f in launcher.profile_files():
            f.unlink(missing_ok=True)
        for line in ("", '# export PATH="$HOME/.local/bin:$PATH"', 'export MANPATH="$HOME/.local/bin:$MANPATH"',
                     'export PATH="$HOME/.local/bin-old:$PATH"', "ls ~/.local/bin"):
            with self.subTest(line=line):
                (self.home / ".zshenv").write_text(line + "\n")
                out = self.lines(self.health())[0]
                self.assertTrue(out.lstrip().startswith("[FAIL]") and "not on the PATH" in out and "olivercode install" in out, out)
        (self.home / ".zshenv").write_text(launcher.BLOCK)
        self.assertTrue(self.lines(self.health())[0].lstrip().startswith("[OK]"))  # zsh login
        os.environ["SHELL"] = "/bin/bash"  # a bash login shell does not read the zsh file's block
        self.assertIn("not on the PATH", self.lines(self.health())[0])

    def test_a_path_on_another_checkout_than_the_link_fails(self):
        main, staging = self.home / "main", self.home / "staging"
        for checkout in (main, staging):
            (checkout / "scripts").mkdir(parents=True)
            (checkout / "scripts" / "olivercode").write_text("#!/usr/bin/env python3\n")
            (checkout / "scripts" / "olivercode").chmod(0o755)
        (staging / "CLAUDE.md").write_text("rules\n")
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / "CLAUDE.md").symlink_to(staging / "CLAUDE.md")
        self.enterContext(mock.patch.dict(os.environ, {"PATH": f"{main / 'scripts'}:{BASE_PATH}"}))
        self.assertIn(f"[FAIL] `olivercode` on PATH runs {main}, but ~/.claude/CLAUDE.md links to {staging}", self.health())


if __name__ == "__main__":
    unittest.main()
