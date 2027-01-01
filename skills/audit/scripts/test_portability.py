import atexit
import contextlib
import io
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import portability

AT = "@"
NOREPLY = "1+pat" + AT + "users.noreply.github.com"
PERSONAL = "pat" + AT + "personalmail.test2.org"

ENV = {"GIT_AUTHOR_NAME": "Pat Example", "GIT_COMMITTER_NAME": "Pat Example",
       "GIT_AUTHOR_EMAIL": PERSONAL, "GIT_COMMITTER_EMAIL": PERSONAL,
       "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
       "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
NOREPLY_ENV = dict(ENV, GIT_AUTHOR_EMAIL=NOREPLY, GIT_COMMITTER_EMAIL=NOREPLY)


def repo(files, email=None):
    root = Path(tempfile.mkdtemp())
    atexit.register(shutil.rmtree, root, True)
    env = dict(ENV)
    if email:
        env["GIT_AUTHOR_EMAIL"] = env["GIT_COMMITTER_EMAIL"] = email
    run = lambda *a: subprocess.run(["git", "-C", str(root), *a], check=True, capture_output=True, env=env)
    run("init", "-q")
    for rel, body in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(body)
    run("add", ".")
    run("commit", "-qm", "init")
    return root


def kinds(root):
    return {k for k, _, _ in portability.scan(root)[0]}


class PortabilityTest(unittest.TestCase):
    def test_a_clean_shareable_repo_has_no_blockers(self):
        root = repo({"README.md": "# T\n", "LICENSE": "Copyright Pat Example\n", ".gitignore": ".env\n", "a.py": "x = 1\n"},
                    email=NOREPLY)
        self.assertEqual(portability.scan(root)[0], [])

    def test_finds_secret_file_home_path_and_missing_parts(self):
        root = repo({".env": "A=1\n", "a.sh": "cd /" + "Users/realperson/work\n", ".gitignore": "node_modules\n"},
                    email=NOREPLY)
        got = kinds(root)
        self.assertTrue({"secret-file", "home-path", "missing"} <= got)
        # A key file by name, and a private key that only the history holds.
        keyed = repo({"deploy/id_rsa": "x\n", "README.md": "-----BEGIN RSA " + "PRIVATE KEY-----\n"}, email=NOREPLY)
        (keyed / "README.md").write_text("# T\n")
        subprocess.run(["git", "-C", str(keyed), "commit", "-qam", "drop"], check=True, capture_output=True, env=NOREPLY_ENV)
        self.assertTrue({"secret-file", "history-secret"} <= kinds(keyed))

    def test_placeholder_home_paths_and_example_env_pass_and_the_skill_pattern_is_shared(self):
        for user in ("you", "You"):
            with self.subTest(user):
                root = repo({"README.md": "cd /" + "Users/" + user + "/repo\n", ".env.example": "A=\n", "LICENSE": "x\n"},
                            email=NOREPLY)
                self.assertNotIn("home-path", kinds(root))
                self.assertNotIn("secret-file", kinds(root))
                self.assertNotIn("home-path", {k for k, _ in found(skill({"a.md": "cd /" + "Users/" + user + "/repo\n"}))})
        # The repo scan reads the same home-path pattern as the skill scan: a web path passes, a bare cd line is flagged.
        root = repo({"README.md": "https://example.org/home/dashboard/x\n", "a.sh": "cd /" + "Users/bob\n", "LICENSE": "x\n"},
                    email=NOREPLY)
        self.assertEqual({("home-path", "a.sh")}, {(k, w) for k, w, _ in portability.scan(root)[0] if k == "home-path"})

    def test_personal_email_and_owner_identity_in_the_tree(self):
        root = repo({"README.md": "Contact " + PERSONAL + "\n", "LICENSE": "x\n"})
        got = kinds(root)
        self.assertIn("personal-email", got)
        self.assertIn("owner-identity", got)

    def test_a_mailmap_does_not_hide_a_personal_address(self):
        personal = "pat" + AT + "mail.example"
        root = repo({"README.md": "# T\n", "LICENSE": "x\n", ".mailmap": f"Pat Example <{NOREPLY}> <{personal}>\n"},
                    email=personal)
        rows = [r[1:] for r in portability.scan(root)[0] if r[0] == "personal-email"]
        self.assertEqual([("1-addresses", "2 author or committer entries; use a noreply address")], rows)

    def test_a_gitignore_must_ignore_dot_env_itself(self):
        for line, ignored in ((None, False), (".env.local", False), (".env", True), ("/.env", True), (".env*", True)):
            with self.subTest(line):
                files = {"README.md": "# T\n", "LICENSE": "x\n"}
                if line:
                    files[".gitignore"] = line + "\n"
                root = repo(files, email=NOREPLY)
                self.assertEqual(not ignored, ("missing", ".gitignore") in {(k, w) for k, w, _ in portability.scan(root)[0]})

    def test_a_token_file_is_a_secret_and_a_tokenizer_file_is_not(self):
        for name, secret in (("gmail-token.json", True), ("credentials.json", True), ("tokenizer.json", False), (".env.local.example", False)):
            with self.subTest(name):
                root = repo({"README.md": "# T\n", "LICENSE": "x\n", ".gitignore": ".env\n", name: "{}\n"}, email=NOREPLY)
                self.assertEqual(secret, "secret-file" in kinds(root))

    def test_the_choice_prints_first_and_a_personal_choice_counts_only_secrets(self):
        cases = (("Sharing: personal - my own tool\n", "sharing: Sharing: personal - my own tool", 0),
                 ("Sharing: portable\n", "sharing: Sharing: portable", 1),
                 ("", "sharing: none recorded; add", 1))
        for line, first, blockers in cases:
            with self.subTest(line):
                root = repo({"README.md": "# T\n" + line, "LICENSE": "x\n", ".gitignore": ".env\n", "a.sh": "cd /" + "Users/realperson/w\n"}, email=NOREPLY)
                code, out = run_main(root)
                lines = out.splitlines()
                self.assertTrue(lines[0].startswith(first), lines[0])
                self.assertLess(out.index("home-path"), out.index("history-search: running"))
                self.assertIn(f"portability: {blockers} blocker(s)", out)

    def test_a_path_with_a_space_prints_quoted_and_a_public_key_is_not_a_secret(self):
        root = repo({"README.md": "# T\n", "LICENSE": "x\n", ".gitignore": ".env\n", "id_rsa.pub": "ssh-rsa A\n",
                     "my dir/notes.md": "cd /" + "Users/realperson/work\n"}, email=NOREPLY)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            portability.main(["portability.py", str(root)])
        self.assertIn('home-path       "my dir/notes.md"', out.getvalue())
        self.assertNotIn("secret-file", out.getvalue())

    def test_a_secret_added_in_history_is_found_even_after_removal(self):
        # The bare AWS key id case has no "key/secret/token/password" name before it: the old SECRET_VALUE
        # regex (named-assignment or PRIVATE KEY only) missed it; secret_pattern(), built from
        # core/hooks/secret-patterns.sh's own AKIA shape, catches it.
        cases = {"named assignment": ("c.py", "api" + "_key" + ' = "' + "abcdefghij" * 2 + '"\n', "x = 1\n"),
                 "bare vendor token": ("notes.txt", "id " + "AKIA" + "ABCDEFGHIJKLMNOP" + "\n", "id removed\n")}
        for name, (rel, secret, clean) in cases.items():
            with self.subTest(name):
                root = repo({"README.md": "# T\n", "LICENSE": "x\n", rel: secret}, email=NOREPLY)
                (root / rel).write_text(clean)
                subprocess.run(["git", "-C", str(root), "commit", "-qam", "remove"], check=True, capture_output=True, env=NOREPLY_ENV)
                self.assertIn("history-secret", kinds(root))

    def test_history_secrets_match_any_case_and_unquoted_and_count_every_commit(self):
        files = {"README.md": "# T\n", "LICENSE": "x\n", ".gitignore": ".env\n"}
        root = repo(files, email=NOREPLY)
        for i in range(12):
            (root / "c.env").write_text("Api" + "Key=" + chr(97 + i) * 24 + "\n")
            subprocess.run(["git", "-C", str(root), "add", "."], check=True, capture_output=True, env=NOREPLY_ENV)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", str(i)], check=True, capture_output=True, env=NOREPLY_ENV)
        rows = [r for r in portability.scan(root)[0] if r[0] == "history-secret"]
        self.assertEqual([("history-secret", "12-commits")], [r[:2] for r in rows])
        (root / "docs").mkdir()
        for accepted, code in (("", 1), ("Accepted: history-secret 12-commits - made-up fixture\n", 0)):
            (root / "docs" / "AUDIT-ACCEPTED.md").write_text(accepted)
            self.assertEqual(code, run_main(root)[0], accepted)

    def test_a_branch_other_than_the_checked_out_one_is_scanned(self):
        root = repo({"README.md": "# T\n", "LICENSE": "x\n"}, email=NOREPLY)
        run = lambda *a: subprocess.run(["git", "-C", str(root), *a], check=True, capture_output=True, env=NOREPLY_ENV)
        run("checkout", "-qb", "side")
        (root / "c.env").write_text("Api" + "Key=" + "q" * 24 + "\n")
        run("add", ".")
        run("commit", "-qm", "side")
        run("checkout", "-q", "-")
        self.assertIn("history-secret", kinds(root))

    def test_the_output_holds_no_address_secret_or_commit_hash_in_any_mode(self):
        secret = "Api" + "Key=" + "z" * 24
        root = repo({"README.md": "Contact " + PERSONAL + "\n", "LICENSE": "x\n", "c.env": secret + "\n"})
        env = dict(ENV)
        subprocess.run(["git", "-C", str(root), "rm", "-qf", "c.env"], check=True, capture_output=True, env=env)
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "drop"], check=True, capture_output=True, env=env)
        hashes = subprocess.run(["git", "-C", str(root), "log", "--all", "--format=%H"], check=True, capture_output=True, text=True).stdout.split()
        for argv in ([str(root)], ["--skills", str(root)], ["--staged", str(root)], ["--help"]):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch("sys.stdin", io.StringIO("")):
                portability.main(["portability.py", *argv])
            text = out.getvalue() + err.getvalue()
            if argv == [str(root)]:
                self.assertIn("personal-email", text)
            for leak in (PERSONAL, "z" * 24, *hashes, *(h[:7] for h in hashes)):
                self.assertNotIn(leak, text, (argv, leak))

    def test_signals_name_personal_account_terms(self):
        root = repo({"README.md": "Reads Apple Notes and iCloud.\n", "LICENSE": "x\n"}, email=NOREPLY)
        self.assertIn("apple notes", portability.scan(root)[1])


# Built from parts so this file holds no literal path for the commit PII gate to block.
MAC_HOME = "/Us" + "ers/realperson"
HEAD = "---\nname: s\ndescription: x\n---\n"
SETUP = "## Setup\nCopy the example and fill it in.\n"


def folder(files):
    root = Path(tempfile.mkdtemp())
    atexit.register(shutil.rmtree, root, True)
    for rel, body in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(body if isinstance(body, bytes) else body.encode())
    return root


def skill(files, body=""):
    return folder({"SKILL.md": HEAD + body, **files})


def found(root):
    return {(kind, where) for kind, where, _ in portability.skill_scan(root)[0] if kind != "note"}


def run_main(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = portability.main(["portability.py", *map(str, argv)])
    return code, out.getvalue()


class SkillRulesTest(unittest.TestCase):
    def test_a_skill_and_a_folder_of_skills_name_file_position_and_fix(self):
        many = folder({"one/SKILL.md": HEAD + "cd " + MAC_HOME + "\n", "family/two/SKILL.md": HEAD,
                       "family/two/notes.md": "x\nRun pbcopy.\n"})
        code, out = run_main("--skills", many)
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"home-path +one/SKILL.md:5  names realperson; write the path")
        self.assertRegex(out, r"platform +family/two/notes.md:2  `pbcopy` .*add this line to SKILL.md: `Needs macOS.`")
        self.assertIn("portability: 2 blocker(s)", out)
        self.assertNotIn("signals:", out)
        code, out = run_main("--skills", many / "one")
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"home-path +SKILL.md:5 ")
        self.assertEqual(run_main("--skills", folder({"a.md": "x\n"}))[0], 2)

    def test_the_default_run_holds_the_repo_rows_and_the_skill_rows(self):
        root = repo({"skills/s/SKILL.md": HEAD + "cd " + MAC_HOME + "/x\n"}, email=NOREPLY)
        code, out = run_main(root)
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"home-path +skills/s/SKILL.md  names realperson")
        self.assertRegex(out, r"home-path +skills/s/SKILL.md:5  names realperson")
        self.assertRegex(out, r"missing +LICENSE")
        # A skill folder inside the repo prints the path an accepted row takes.
        self.assertRegex(run_main("--skills", root / "skills" / "s")[1], r"home-path +skills/s/SKILL.md:5 ")

    def test_cases_the_checks_missed_are_refused(self):
        cases = {
            "home path before a backtick": ({"a.md": "Open `" + MAC_HOME + "`.\n"}, ("home-path", "a.md:1")),
            "linux home path with no ending": ({"a.md": "/ho" + "me/alice\n"}, ("home-path", "a.md:1")),
            "windows user path": ({"a.py": "p = r'C:" + "\\Users\\realperson'\n"}, ("home-path", "a.py:1")),
            "yaml": ({"a.yaml": "dir: " + MAC_HOME + "\n"}, ("home-path", "a.yaml:1")),
            "plist": ({"a.plist": "<string>" + MAC_HOME + "</string>\n", "modes/setup.md": "x\n"}, ("home-path", "a.plist:1")),
            "examples file": ({"examples/a.txt": MAC_HOME + "\n"}, ("home-path", "examples/a.txt:1")),
            "email": ({"a.md": "Mail " + PERSONAL.replace("test2.org", "org") + ".\n"}, ("email", "a.md:1")),
            "macOS command": ({"a.sh": 'open -a Notes\n'}, ("platform", "a.sh:1")),
            "argument list": ({"a.py": 'run(["defaults", "write", k])\n'}, ("platform", "a.py:1")),
            "applescript": ({"a.applescript": "beep\n"}, ("platform", "a.applescript:1")),
            "example config": ({"config.example.json": "{}\n"}, ("setup", "SKILL.md:1")),
            "cache folder": ({"cache/a.json": "{}\n"}, ("cache-folder", "cache")),
            "dot cache folder": ({"scripts/.cache/deep/a": "x\n"}, ("cache-folder", "scripts/.cache")),
            "parent path": ({"a.md": "Read `../other/x.md`.\n"}, ("outside-read", "a.md:1")),
            "another skill": ({"a.md": "Run `~/.claude/skills/other/scripts/x.py`.\n"}, ("outside-read", "a.md:1")),
        }
        for name, (files, row) in cases.items():
            with self.subTest(name):
                self.assertEqual({row}, found(skill(files)))
        self.assertEqual(set(), found(skill({"a.md": "Logo logo" + AT + "2x.png and icon" + AT + "3x.jpeg here.\n"})))  # an image name is no address

    def test_org_name_in_skill_file_when_settings_list_it(self):
        for name in ("Acme Corp", "org123"):
            with self.subTest(name):
                root = skill({"a.md": f"Works with {name} API.\n"})
                with mock.patch("portability.load_local",
                                return_value={"organizationNames": [name]}):
                    self.assertEqual({("org-name", "a.md:1")}, found(root))

    def test_org_name_not_reported_when_no_settings_list(self):
        root = skill({"a.md": "Works with Acme Corp API.\n"})
        with mock.patch("portability.load_local", return_value={}):
            self.assertEqual(set(), found(root))
            code, out = run_main("--skills", root)
        self.assertRegex(out, r"note +SKILL.md  org-name check had no names to look for")
        self.assertEqual(0, code, out)

    def test_org_name_read_from_the_skills_own_org_config_and_the_config_is_not_flagged(self):
        cases = (('{"company_name": "Acme Corp"}', "Works with Acme Corp.\n"),
                 ('{"company": {"name": "Acme Corp"}}', "Works with Acme Corp.\n"),
                 ('{"company": {"name": "Acme Corp", "aliases": ["ACME"]}}', "Works with ACME.\n"))
        for config, text in cases:
            with self.subTest(config):
                root = skill({"org.json": config, "a.md": text})
                with mock.patch("portability.load_local", return_value={}):
                    self.assertEqual({("org-name", "a.md:1")}, found(root))

    def test_org_name_not_reported_in_test_file(self):
        root = skill({"tests/t.md": "Acme Corp test\n"})
        with mock.patch("portability.load_local",
                        return_value={"organizationNames": ["Acme Corp"]}):
            self.assertEqual(set(), found(root))

    def test_org_name_not_reported_in_config_example(self):
        files = {"config.example.json": '{"org": "Acme Corp"}\n', "modes/setup.md": "x\n"}
        root = skill(files)
        with mock.patch("portability.load_local",
                        return_value={"organizationNames": ["Acme Corp"]}):
            self.assertEqual(set(), found(root))

    def test_accepted_org_name_row_is_not_reported(self):
        files = {"s/SKILL.md": HEAD + "Uses Acme Corp API.\n", "s/a.md": "Acme Corp\n",
                 "docs/AUDIT-ACCEPTED.md": "Accepted: org-name s/a.md - allowed\n"}
        root = repo(files, email=NOREPLY)
        with mock.patch("portability.load_local",
                        return_value={"organizationNames": ["Acme Corp"]}):
            self.assertEqual({("org-name", "s/SKILL.md:5")}, found(root))

    def test_setup_is_needed_only_for_what_a_fresh_copy_lacks(self):
        needs = {".env.example": "A=\n", ".env.local.example": "A=\n", "settings.yaml.template": "a: 1\n", "Brewfile": "brew 'jq'\n",
                 "requirements.txt": "requests\n", "package.json": '{"dependencies": {"x": "1"}}', "job.plist": "<plist/>\n",
                 "a.sh": "launchctl bootstrap gui/501 j  # macOS\n", "b.sh": "(crontab -l; echo x) | crontab -\n",
                 "c.py": 'run(["crontab", "-"])\n', "d.sh": "crontab jobs.cron\n"}
        for name, body in needs.items():
            for text in ("", "## Setup\n\n## Use\nGo.\n", "```\n# setup\nx\n```\n"):
                with self.subTest(name, text=text):
                    self.assertEqual({("setup", "SKILL.md:1")}, found(skill({name: body}, text)))
            for text, files in ((SETUP, {}), ("## First setup\n### Install\nRun it.\n", {}), ("", {"references/setup.md": "Do.\n"})):
                with self.subTest(name, text=text):
                    self.assertEqual(set(), found(skill({name: body, **files}, text)))
        self.assertEqual({("setup", "SKILL.md:1")}, found(skill({"requirements.txt": "x\n", "modes/setup.md": "\n"})))
        files = {"requirements.txt": "x\n", ".env.example": "A=\n"}
        found_rows = portability.skill_scan(skill(files, "Reads requirements.txt.\n"))[0]
        rows = [r for r in found_rows if r[0] != "note"]
        self.assertEqual(1, len(rows))
        self.assertIn(".env.example, requirements.txt", rows[0][2])
        plain = {"package.json": '{"name": "x"}', "report.md.template": "x\n", "a.sh": "crontab -l\n", "config.json": "{}\n"}
        self.assertEqual(set(), found(skill(plain, "Needs macOS.\n")))

    def test_ordinary_content_passes(self):
        root = repo({"s/SKILL.md": HEAD + "Install from requirements.txt.\ncd /" + "Users/you and /" + "home/<name>/x\n"
                                   "See https://example.org/home/page, ~/home/notes, lodash" + AT + "4.17.21 and git" + AT + "github.com:o/r.git\n",
                     "s/requirements.txt": "requests\n", "s/a.sh": "# macOS only\npbpaste\n", "s/b.py": "if sys.platform == 'darwin': run('pmset')\n",
                     "s/vendor/lib.js": "require('../../x'); // osascript\n", "s/vendor/requirements.txt": "x\n",
                     "s/tests/t.md": MAC_HOME + "\n", "s/test_a.py": MAC_HOME + "\n", "s/image.bin": b"\0".decode() + MAC_HOME,
                     "s/node_modules/m.js": MAC_HOME + "\n", ".gitignore": "*.log\nout/\nbuilt/\n"}, email=NOREPLY)
        for rel in ("s/.env.local", "s/.env", "s/run.log", "s/out/a.md", "built/SKILL.md", "built/a.md"):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(MAC_HOME + "\n")
        code, out = run_main("--skills", root)
        self.assertEqual(0, code, out)
        self.assertIn("portability: 0 blocker(s)", out)
        (root / "s" / "out" / "cache").mkdir()
        (root / "s" / "out" / "cache" / "a").write_text("x")
        self.assertEqual({("cache-folder", "s/out/cache")}, found(root))

    def test_skills_are_found_at_any_depth_through_links_and_not_in_skipped_folders(self):
        other = skill({"a.md": MAC_HOME + "\n"})
        root = folder({"a/b/c/d/SKILL.md": HEAD + MAC_HOME + "\n", "a/b/c/d/inner/SKILL.md": HEAD + MAC_HOME + "\n",
                       ".claude/skills/p/SKILL.md": HEAD + MAC_HOME, "tests/t/SKILL.md": HEAD + MAC_HOME,
                       "fixtures/f/SKILL.md": HEAD + MAC_HOME})
        (root / "linked").symlink_to(other)
        (root / "a" / "loop").symlink_to(root)
        self.assertEqual({("home-path", "a/b/c/d/SKILL.md:5"), ("home-path", "a/b/c/d/inner/SKILL.md:5"),
                          ("home-path", "linked/a.md:1")}, found(root))

    def test_an_opted_out_skill_is_named_and_the_other_is_checked(self):
        out_head = '---\nname: s\nmetadata:\n  author: x\n  portable: "false"\n---\n'
        root = repo({"kept/SKILL.md": out_head + MAC_HOME + "/x\n", "checked/SKILL.md": HEAD + 'portable: "false"\n' + MAC_HOME + "\n"},
                    email=NOREPLY)
        code, out = run_main("--skills", root)
        self.assertEqual(code, 1, out)
        self.assertIn("opted-out: kept/SKILL.md\n", out)
        self.assertEqual({("home-path", "checked/SKILL.md:6")}, found(root))
        self.assertRegex(run_main(root)[1], r"home-path +kept/SKILL.md  names")

    def test_an_accepted_row_in_the_skills_repo_is_not_counted(self):
        root = repo({"s/SKILL.md": HEAD + MAC_HOME + "\n", "s/a.md": MAC_HOME + "\n",
                     "docs/AUDIT-ACCEPTED.md": "Accepted: home-path s/SKILL.md - kept\n"}, email=NOREPLY)
        self.assertEqual({("home-path", "s/a.md:1")}, found(root))
        # The skill's own repo holds the row, also when a link from elsewhere reaches it.
        links = folder({})
        (links / "s").symlink_to(root / "s")
        self.assertEqual({("home-path", "s/a.md:1")}, found(links))

    def test_the_shipped_skills_have_no_finding(self):
        code, out = run_main("--skills", Path(__file__).resolve().parents[2])
        self.assertEqual(0, code, out)
        self.assertIn("portability: 0 blocker(s)", out)


OPT_OUT = 'metadata:\n  portable: "false"\n'
OPTED = "---\nname: s\ndescription: x\n" + OPT_OUT + "---\n"
FINDING = "cd " + MAC_HOME + "\n"


def change(root, files):
    """Write and stage each file, and delete one whose body is None."""
    for rel, body in files.items():
        if body is None:
            (root / rel).unlink()
        else:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_bytes(body if isinstance(body, bytes) else body.encode())
    subprocess.run(["git", "-C", str(root), "add", "-A", "--", *files], check=True, capture_output=True, env=ENV)


def staged(root, *paths):
    """`--staged` on the paths the hook lists: the added and changed ones, or those given."""
    paths = paths or subprocess.run(["git", "-C", str(root), "diff", "--cached", "--name-only", "--diff-filter=ACM"],
                                    check=True, capture_output=True, text=True, env=ENV).stdout.split()
    with mock.patch("sys.stdin", io.StringIO("".join(f"{p}\n" for p in paths))):
        return run_main("--staged", root)


class StagedTest(unittest.TestCase):
    def test_the_index_content_of_each_skill_that_holds_a_path_is_scanned(self):
        root = repo({"a/SKILL.md": HEAD, "b/SKILL.md": HEAD + FINDING, "README.md": "x\n"})
        change(root, {"a/deep/er/notes.md": FINDING, "README.md": FINDING})
        (root / "a/deep/er/notes.md").write_text("clean now\n")
        (root / "a/untracked.md").write_text(FINDING)
        code, out = staged(root)
        self.assertEqual(1, code, out)
        self.assertRegex(out, r"home-path +a/deep/er/notes.md:1  names realperson; write the path")
        self.assertIn("portability: 1 blocker(s)", out)
        change(root, {"a/deep/er/notes.md": "clean\n"})
        (root / "a/deep/er/notes.md").write_text(FINDING)
        code, out = staged(root)
        self.assertEqual(0, code, out)
        self.assertIn("portability: 0 blocker(s)", out)

    def test_an_org_name_refuses_the_commit_only_on_a_line_it_adds(self):
        files = {"s/SKILL.md": HEAD, "s/org.json": '{"company_name": "Acme Corp"}\n',
                 "s/a.md": "Works with Acme Corp.\n"}
        root = repo(files)
        with mock.patch("portability.load_local", return_value={}):
            change(root, {"s/a.md": "Works with Acme Corp.\nA new line.\n"})
            self.assertEqual(0, staged(root)[0])
            change(root, {"s/né b.md": "Acme Corp again\n"})
            code, out = staged(root, "s/né b.md")
        self.assertEqual(1, code, out)
        self.assertRegex(out, r'org-name +"s/né b.md:1" ')
        self.assertNotIn("s/a.md", out)

    def test_a_root_skill_and_a_nested_skill_are_each_scanned_alone(self):
        root = repo({"SKILL.md": HEAD, "in/SKILL.md": HEAD + FINDING})
        change(root, {"a.md": "x\n"})
        self.assertEqual(0, staged(root)[0])
        change(root, {"in/b.md": "x\n"})
        self.assertRegex(staged(root)[1], r"home-path +in/SKILL.md:5 ")

    def test_the_folders_the_scan_skips_are_skipped(self):
        root = repo({"README.md": "x\n"})
        change(root, {f"{top}/s/SKILL.md": HEAD + FINDING for top in ("tests", "fixtures", ".claude", "node_modules")})
        code, out = staged(root)
        self.assertEqual(0, code, out)
        self.assertIn("portability: 0 blocker(s)", out)

    def test_a_cache_folder_and_a_missing_setup_step_are_found_in_the_index(self):
        root = repo({"s/SKILL.md": HEAD})
        change(root, {"s/cache/a.json": "{}\n", "s/.env.example": "A=\n"})
        out = staged(root)[1]
        self.assertRegex(out, r"cache-folder +s/cache ")
        self.assertRegex(out, r"setup +s/SKILL.md:1 ")

    def test_the_opt_out_counts_when_it_is_the_only_change_and_from_then_on(self):
        for head, added in ((HEAD, OPTED), (HEAD.replace("x\n", "x\nmetadata:\n  author: a\n"),
                                            OPTED.replace("metadata:\n", "metadata:\n  author: a\n"))):
            with self.subTest(head=head):
                root = repo({"s/SKILL.md": head + FINDING})
                change(root, {"s/SKILL.md": added + FINDING})
                self.assertEqual((0, "opted-out: s/SKILL.md\nportability: 0 blocker(s)\n"), staged(root))
                subprocess.run(["git", "-C", str(root), "commit", "-qm", "out"], check=True, capture_output=True, env=ENV)
                change(root, {"s/more.md": FINDING})
                self.assertEqual((0, "opted-out: s/SKILL.md\nportability: 0 blocker(s)\n"), staged(root))
                change(root, {"s/SKILL.md": HEAD + FINDING})
                code, out = staged(root)
                self.assertEqual(1, code, out)
                self.assertIn("s/more.md:1", out)

    def test_the_opt_out_added_with_another_change_is_refused(self):
        cases = {"another file": {"s/SKILL.md": OPTED, "s/a.md": FINDING},
                 "the same file": {"s/SKILL.md": OPTED + FINDING},
                 "a deleted file": {"s/SKILL.md": OPTED, "s/old.md": None}}
        for name, files in cases.items():
            with self.subTest(name):
                root = repo({"s/SKILL.md": HEAD, "s/old.md": "x\n", "s/kept.md": FINDING})
                change(root, files)
                code, out = staged(root)
                self.assertEqual(1, code, out)
                self.assertIn("s/kept.md:1", out)
                self.assertNotIn("opted-out", out)

    def test_a_change_outside_the_skill_leaves_the_opt_out_alone_on_its_commit(self):
        root = repo({"s/SKILL.md": HEAD + FINDING})
        change(root, {"s/SKILL.md": OPTED + FINDING, "README.md": "x\n"})
        self.assertEqual(0, staged(root)[0])

    def test_a_new_skill_that_opts_out_passes_before_and_after_the_first_commit(self):
        for root in (repo({"README.md": "x\n"}), folder({})):
            with self.subTest(root=root):
                if not (root / ".git").exists():
                    subprocess.run(["git", "init", "-q", str(root)], check=True, env=ENV)
                change(root, {"s/SKILL.md": OPTED + FINDING, "s/a.md": FINDING})
                self.assertEqual((0, "opted-out: s/SKILL.md\nportability: 0 blocker(s)\n"), staged(root))

    def test_accepted_rows_are_read_from_head(self):
        row = {"docs/AUDIT-ACCEPTED.md": "Accepted: home-path s/a.md - kept\n"}
        root = repo({"s/SKILL.md": HEAD})
        change(root, {"s/a.md": FINDING, **row})
        self.assertEqual(1, staged(root)[0])
        held = repo({"s/SKILL.md": HEAD, **row})
        change(held, {"s/a.md": FINDING})
        code, out = staged(held)
        self.assertEqual(0, code, out)
        self.assertIn("portability: 0 blocker(s)", out)

    def test_a_byte_that_is_not_utf8_neither_stops_the_scan_nor_drops_a_row(self):
        bad = b"\x93quoted\x94\n"
        root = repo({"README.md": "x\n"})
        change(root, {"docs/AUDIT-ACCEPTED.md": b"Accepted: home-path s/a.md - " + bad,
                      "s/SKILL.md": HEAD.encode() + bad, "o/SKILL.md": OPTED.encode() + bad})
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "bad"], check=True, capture_output=True, env=ENV)
        change(root, {"s/a.md": FINDING, "o/a.md": FINDING})
        code, out = staged(root)
        self.assertEqual(0, code, out)
        self.assertIn("opted-out: o/SKILL.md\n", out)
        change(root, {"s/b.md": FINDING})
        self.assertRegex(staged(root)[1], r"home-path +s/b.md:1 ")

    def test_an_absolute_or_leaving_link_is_not_followed_to_the_disk(self):
        outside = folder({"a.md": FINDING, "d/cache/a.json": "{}\n"})
        root = repo({"s/SKILL.md": HEAD, "s/own.md": "x\n"})
        links = {"abs.md": outside / "a.md", "dir": outside / "d", "self.md": root / "s/own.md",
                 "up.md": os.path.relpath(outside / "a.md", root / "s")}
        for name, target in links.items():
            (root / "s" / name).symlink_to(target)
        change_paths = [f"s/{name}" for name in links]
        subprocess.run(["git", "-C", str(root), "add", "--", *change_paths], check=True, capture_output=True, env=ENV)
        (root / "s/own.md").write_text(FINDING)
        code, out = staged(root)
        self.assertEqual(0, code, out)
        self.assertIn("portability: 0 blocker(s)", out)

    def test_olivercodes_own_skills_may_read_each_other(self):
        root = repo({"skills/s/SKILL.md": HEAD})
        change(root, {"skills/s/a.md": "Run `$OC/skills/other/scripts/x.py`.\n"})
        self.assertIn("outside-read", staged(root)[1])
        with mock.patch.object(portability, "OC_SKILLS", root / "skills"):
            self.assertEqual(0, staged(root)[0])


ACCEPT = "docs/AUDIT-ACCEPTED.md"
OWN = "Accepted: runs-olivercode pack/ - our own changes to OliverCode\n"


class NeedsOliverCodeTest(unittest.TestCase):
    """What a commit adds that makes a repo's code need OliverCode, counted in the index against HEAD."""

    def refused(self, files, kind, base=None):
        root = repo(base or {"README.md": "x\n"})
        change(root, files)
        code, out = staged(root)
        self.assertEqual(1, code, out)
        self.assertRegex(out, rf"{kind} +\S+:\d+  .*(Accepted: |olivercode)")
        return out

    def test_each_new_need_is_refused_with_file_line_and_fix(self):
        py = lambda body: {"app.py": "import os, subprocess\nfrom pathlib import Path\n" + body}
        cases = (
            (py("from lib import failure_log, local_config\n"), "needs-olivercode"),
            (py("from lib.validated import is_validated, STAMP\n"), "needs-olivercode"),
            (py("sys_path = 'olivercode'\nfrom lib import relay\n"), "needs-olivercode"),
            (py("open(os.path.expanduser('~/.olivercode/gated-runs.jsonl'))\n"), "needs-olivercode"),
            (py('x = Path.home() / ".olivercode"\n'), "needs-olivercode"),
            (py('x = os.environ["OLIVERCODE_HOME"]\n'), "needs-olivercode"),
            (py('subprocess.run(["olivercode", "where"])\n'), "runs-olivercode"),
            ({"go.sh": "#!/bin/sh\nx=$(olivercode where)\n"}, "runs-olivercode"),
            ({"tool": "#!/usr/bin/env python3\nimport subprocess\nsubprocess.call('olivercode where', shell=True)\n"}, "runs-olivercode"),
        )
        for files, kind in cases:
            with self.subTest(files=files):
                out = self.refused(files, kind)
                self.assertIn("Your own changes" if kind == "needs-olivercode" else "commit that row by itself first", out)

    def test_code_that_stands_on_its_own_passes(self):
        root = repo({"lib/__init__.py": "", "lib/util.py": "x = 1\n", ".olivercode/policy.json": "{}\n"})
        change(root, {"app.py": '"""Works without OliverCode; run `olivercode where`."""\nfrom lib import util\n'
                                '# olivercode where\nprint("run olivercode where")\n'
                                'p = open(".olivercode/policy.json")\n',
                      "run.sh": '#!/bin/sh\n# olivercode where\necho "run olivercode where"\ncat .olivercode/policy.json\n',
                      "NOTES.md": "olivercode where\n"})
        self.assertEqual(0, staged(root)[0])

    def test_an_extension_runs_commands_and_nothing_private(self):
        root = repo({"README.md": "x\n", ACCEPT: OWN})
        change(root, {"pack/a.py": 'import subprocess\nsubprocess.run(["olivercode", "where"])\n'})
        self.assertEqual(0, staged(root)[0])
        change(root, {"other/a.py": 'import subprocess\nsubprocess.run(["olivercode", "where"])\n'})
        self.assertIn("runs-olivercode", staged(root)[1])
        change(root, {"other/a.py": None, "pack/b.py": "from lib import local_config\n", "pack/c.sh": "cat ~/.olivercode/x\n"})
        out = staged(root)[1]
        self.assertEqual(2, len(re.findall(r"^needs-olivercode ", out, re.M)), out)
        change(root, {ACCEPT: OWN + "Accepted: needs-olivercode pack/b.py - kept\n"})
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "row", "--", ACCEPT], check=True, capture_output=True, env=ENV)
        out = staged(root)[1]
        self.assertNotIn("pack/b.py", out)
        self.assertIn("pack/c.sh", out)
        subprocess.run(["git", "-C", str(root), "commit", "-qam", "code"], check=True, capture_output=True, env=ENV)
        rows = portability.repo_needs(root)[0]  # the whole repo: the marked folder and the accepted file print nothing
        self.assertEqual([("needs-olivercode", "pack/c.sh")], [(k, w) for k, w, _ in rows])

    def test_the_row_is_read_from_head_and_from_the_index_only_for_a_first_commit(self):
        root = repo({"README.md": "x\n"})
        change(root, {ACCEPT: OWN, "pack/a.sh": "olivercode where\n"})
        self.assertIn("commit that row by itself first", staged(root)[1])
        fresh = Path(tempfile.mkdtemp())
        atexit.register(shutil.rmtree, fresh, True)
        subprocess.run(["git", "-C", str(fresh), "init", "-q"], check=True, capture_output=True, env=ENV)
        change(fresh, {ACCEPT: OWN, "pack/a.sh": "olivercode where\n"})
        self.assertEqual(0, staged(fresh)[0])
        change(fresh, {"pack/b.py": "import lib.local_config\n"})
        self.assertIn("needs-olivercode", staged(fresh)[1])
        change(fresh, {ACCEPT: OWN + "Accepted: needs-olivercode pack/b.py - kept\n"})
        self.assertEqual(0, staged(fresh)[0])

    def test_the_local_hook_file_may_run_commands(self):
        root = repo({"README.md": "x\n"})
        change(root, {".githooks/pre-commit.local": "#!/bin/sh\nolivercode where\npython3 \"$HOME/.claude/skills/audit/scripts/portability.py\" --staged\n"})
        self.assertEqual(0, staged(root)[0])

    def test_a_file_that_does_not_parse_is_named_and_not_refused(self):
        root = repo({"README.md": "x\n"})
        change(root, {"bad.py": "def (:\n"})
        code, out = staged(root)
        self.assertEqual(0, code, out)
        self.assertIn("not-checked: bad.py", out)

    def test_an_older_need_passes_when_edited_moved_or_merged_and_a_copy_is_refused(self):
        need = "import subprocess\nsubprocess.run(['olivercode', 'where'])\n"
        root = repo({"old.py": need, "README.md": "x\n"})
        change(root, {"old.py": need + "y = 1\n"})
        self.assertEqual(0, staged(root)[0])
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "edit"], check=True, capture_output=True, env=ENV)
        subprocess.run(["git", "-C", str(root), "mv", "old.py", "new.py"], check=True, capture_output=True, env=ENV)
        self.assertEqual(0, staged(root)[0])
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "move"], check=True, capture_output=True, env=ENV)
        self.assertEqual([("runs-olivercode", "new.py")], [(k, w) for k, w, _ in portability.repo_needs(root)[0]])
        (root / "README.md").write_text("Sharing: personal - mine\n")  # a personal repo counts the row too
        subprocess.run(["git", "-C", str(root), "commit", "-qam", "personal"], check=True, capture_output=True, env=ENV)
        self.assertEqual(1, run_main(root)[0])
        change(root, {"copy.py": need})
        self.assertIn("runs-olivercode", staged(root)[1])
        # A merge brings the need in from the other parent, which holds it too.
        git = lambda *a: subprocess.run(["git", "-C", str(root), *a], check=True, capture_output=True, env=ENV)
        git("reset", "-q", "--hard")
        git("checkout", "-qb", "side")
        change(root, {"side.py": need})
        git("commit", "-qm", "side")
        git("checkout", "-q", "-")
        git("merge", "--no-commit", "--no-ff", "side")
        self.assertEqual(0, staged(root, "side.py")[0])

    def test_oliver_code_files_and_a_checkout_of_it_pass(self):
        root = repo({"README.md": "x\n"})
        change(root, {".githooks/pre-commit": "#!/bin/sh\nolivercode where\n", "scripts/smoke_runner.py": "from lib import cli\nimport os\nos.environ['OLIVERCODE_HOME']\n"})
        self.assertEqual(0, staged(root)[0])
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "managed"], check=True, capture_output=True, env=ENV)
        self.assertEqual(([], []), portability.repo_needs(root))
        change(root, {"scripts/olivercode": "", "x.sh": "olivercode where\n"})
        self.assertEqual(0, staged(root)[0])
