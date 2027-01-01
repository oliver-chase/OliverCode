"""The one PreToolUse hook that runs the PreToolUse guards in a single process."""

import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

from _support import REPO_ROOT, load_script, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))
sys.path.insert(0, str(REPO_ROOT / "scripts" / "hooks"))
from lib import failure_log, policy  # noqa: E402

pretool = load_script("scripts/hooks/pretool_guard.py", "pretool_guard_under_test")
SCRIPT = REPO_ROOT / "scripts" / "hooks" / "pretool_guard.py"


def run_main(payload):
    """The JSON the hook prints for this payload, or None when it prints nothing."""
    out = io.StringIO()
    with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), contextlib.redirect_stdout(out):
        pretool.main()
    return json.loads(out.getvalue())["hookSpecificOutput"] if out.getvalue() else None


def quiet_guards(**replace):
    """Every guard says nothing unless a test gives it an opinion."""
    patches = {
        "commit_guard.reason": "",
        "memory_guard.reason": "",
        "placement_guard.reason": "",
        "gh_guard.refusal": "",
        "policy_guard.decide": (None, ""),
    }
    patches.update({k.replace("__", "."): v for k, v in replace.items()})
    stack = contextlib.ExitStack()
    stack.enter_context(mock.patch.object(pretool, "helper_reason", return_value=""))  # it reads the computer's load; test_helper_guard covers it
    for target, value in patches.items():
        module, name = target.split(".")
        stack.enter_context(mock.patch.object(getattr(pretool, module), name,
                                              side_effect=value if isinstance(value, Exception) else None,
                                              return_value=None if isinstance(value, Exception) else value))
    return stack


BASH = {"tool_name": "Bash", "tool_input": {"command": "git commit -m x"}, "cwd": "/tmp"}


class TestDispatch(unittest.TestCase):
    def test_each_guard_opinion_is_printed_as_its_one_decision(self):
        ask = policy.Decision("ask", "push", "A push needs the owner.")
        memory = {**BASH, "tool_input": {"command": "bash scripts/validate.sh"}}
        rows = (  # (guard opinions, payload, printed decision, printed reason or None when not asserted)
            ({"placement_guard__reason": "Repos live under /x."}, BASH, "deny", "Repos live under /x."),
            ({"memory_guard__reason": "Rules belong in a skill."}, memory, "deny", "Rules belong in a skill."),
            ({"policy_guard__decide": (ask, "repo"), "commit_guard__reason": "Commit without --no-verify."}, BASH, "deny", None),
            ({"policy_guard__decide": (ask, "repo")}, BASH, "ask", "A push needs the owner."),
            ({"reset_guard__reason": "Refused: reset."}, {**BASH, "tool_input": {"command": "git reset --hard"}}, "deny", "Refused: reset."),
        )
        self.enterContext(mock.patch.dict(os.environ, {failure_log.HEADLESS_ENV: ""}))  # a headless builder sets it, and the suite refusal would answer first
        for i, (opinions, payload, decision, reason) in enumerate(rows):
            with self.subTest(row=i), quiet_guards(**opinions), mock.patch.object(pretool.policy, "log_block"):
                out = run_main(payload)
                self.assertEqual(decision, out["permissionDecision"])
                if reason is not None:
                    self.assertEqual(reason, out["permissionDecisionReason"])

    def test_a_broken_guard_is_logged_as_a_hook_crash_and_does_not_hide_the_others_or_block(self):
        home = temp_dir(self)
        log = str(home / "failures.log")
        env = {"OLIVERCODE_HOME": str(home), "OLIVERCODE_FAILURE_LOG": log}
        self.enterContext(mock.patch.dict(os.environ, env))
        with quiet_guards(commit_guard__reason=RuntimeError("bug"), placement_guard__reason="Repos live under /x."):
            self.assertEqual("deny", run_main(BASH)["permissionDecision"])
        self.assertIn("hook-crash", [entry[2] for entry in failure_log.entries()])
        with quiet_guards(commit_guard__reason=RuntimeError("bug"), gh_guard__refusal=RuntimeError("bug"),
                          policy_guard__decide=RuntimeError("bug"), placement_guard__reason=RuntimeError("bug")):
            self.assertIsNone(run_main(BASH))

    def test_a_refusal_by_an_earlier_guard_skips_the_github_write_and_archived_lookups(self):
        rows = (({"placement_guard__reason": "Repos live under /x."}, pretool.gh_guard, "refusal"),
                ({"commit_guard__reason": "Commit without --no-verify."}, pretool.archived_guard, "reason"))
        for i, (opinions, later, name) in enumerate(rows):
            with self.subTest(row=i), quiet_guards(**opinions), \
                    mock.patch.object(later, name) as skipped, mock.patch.object(pretool.policy, "log_block"):
                run_main(BASH)
                skipped.assert_not_called()

    def test_an_edit_skips_the_command_guards_and_still_reaches_the_policy(self):
        deny = policy.Decision("deny", "paths", "That path is denied.")
        payload = {"tool_name": "Edit", "tool_input": {"file_path": "/tmp/x.txt"}, "cwd": "/tmp"}
        with quiet_guards(policy_guard__decide=(deny, "repo"), commit_guard__reason="never"), \
                mock.patch.object(pretool.policy, "log_block"):
            out = run_main(payload)
        self.assertEqual("That path is denied.", out["permissionDecisionReason"])

    def test_a_scratch_file_the_latest_owner_message_names_is_allowed_and_one_with_no_readable_transcript_is_refused(self):  # #2361, #2377
        folder = temp_dir(self)
        user = lambda content, **meta: json.dumps({"type": "user", "message": {"role": "user", "content": content}, **meta})  # noqa: E731
        notice = user("<task-notification>agent done</task-notification>", isMeta=True)
        rows = (("a string", user("old") + "\n" + user("save it as out-1.txt"), True),
                ("text blocks", user("old") + "\n" + user([{"type": "text", "text": "save it as out-1.txt"}]), True),
                ("a later notification", user("save it as out-1.txt") + "\n" + notice, True),
                ("another name", user("save it as report.md"), False), ("garbage", "not json", False))
        real = pretool.placement_guard.reason
        for label, body, allowed in rows + (("no transcript", None, False),):
            with self.subTest(label), quiet_guards(), mock.patch.object(pretool.placement_guard, "reason", real):
                if body is not None:
                    (folder / "t.jsonl").write_text(body)
                payload = {"tool_name": "Bash", "tool_input": {"command": "echo x > out-1.txt"}, "cwd": str(folder),
                           "transcript_path": str(folder / ("t.jsonl" if body is not None else "missing.jsonl"))}
                self.assertEqual(allowed, not pretool.verdicts(payload), pretool.verdicts(payload))

    def test_a_plain_command_prints_nothing_and_garbage_input_exits_zero(self):
        log = temp_dir(self) / "failures.log"
        keys = ("OLIVERCODE_HOME", "OLIVERCODE_FAILURE_LOG")
        env = {**os.environ, **dict(zip(keys, (str(log.parent), str(log))))}
        plain = '{"tool_input": {"command": "ls"}, "cwd": "/tmp"}'
        crash = '{"tool_input": "x"}'  # crashes past every guard (F14)
        for stdin in (plain, "not json", "[]", "", crash):
            ran = subprocess.run([sys.executable, str(SCRIPT)], input=stdin, env=env,
                                 capture_output=True, text=True)
            self.assertEqual((0, ""), (ran.returncode, ran.stdout), stdin)
        self.assertIn("pretool_guard failed open", ran.stderr)
        self.assertIn("hook-crash", log.read_text())
        code = "import sys, runpy; sys.path[:0] = sys.argv[1:3]; runpy.run_path(sys.argv[3], run_name='x'); print('session_check' in sys.modules)"  # a call loads only its checks
        loaded = subprocess.run([sys.executable, "-c", code, str(REPO_ROOT / "scripts"), str(REPO_ROOT / "scripts" / "hooks"), str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual("False", loaded.stdout.strip(), loaded.stderr)


AGENT = {"tool_name": "Agent", "tool_input": {"prompt": "read", "subagent_type": "general-purpose"}, "cwd": "/tmp"}


class TestAgentDefaultModel(unittest.TestCase):
    def test_an_agent_call_with_no_model_is_allowed_on_sonnet(self):
        opus = {**AGENT, "tool_input": {**AGENT["tool_input"], "model": "opus"}}
        with quiet_guards(), mock.patch.object(pretool.local_config, "setting", return_value=False):
            self.assertIsNone(run_main(AGENT))
            self.assertEqual([], pretool.verdicts(opus))
        with quiet_guards(), mock.patch.object(pretool.local_config, "setting", return_value=True):
            self.assertEqual("deny", pretool.verdicts(opus)[0][0])
            out = run_main(AGENT)
        self.assertEqual({"hookEventName": "PreToolUse", "permissionDecision": "allow",
                          "updatedInput": {**AGENT["tool_input"], "model": "sonnet"}}, out)
        # a read-roles start is recorded by title, one brief covers several, and it is never refused
        start = {"tool_name": "Agent", "tool_input": {"subagent_type": "read-roles", "prompt": "Read the ask for Add a flag and Fix the drain."}}
        other = {"tool_name": "Agent", "tool_input": {"subagent_type": "Explore", "prompt": "Review Other story."}}
        with quiet_guards():
            self.assertEqual([], pretool.verdicts(start))
            pretool.verdicts(other)
        refused = {**start, "tool_input": {**start["tool_input"], "prompt": "Read the ask for Refused one."}}
        with quiet_guards(), mock.patch.object(pretool, "helper_reason", return_value="Helper limit"):
            self.assertEqual("deny", pretool.verdicts(refused)[0][0])
        self.assertFalse(pretool.read_names("Refused one"))
        self.assertTrue(pretool.read_names("Add a flag") and pretool.read_names("fix the drain"))
        self.assertFalse(pretool.read_names("Other story") or pretool.read_names("Never read"))

    def test_another_guards_deny_or_ask_wins_and_no_allow_is_printed(self):
        for kind in ("deny", "ask"):
            decision = policy.Decision(kind, "paths", "Held.")
            with self.subTest(kind=kind), quiet_guards(policy_guard__decide=(decision, "repo")), \
                    mock.patch.object(pretool.policy, "log_block"):
                out = run_main(AGENT)
                self.assertEqual((kind, "Held."), (out["permissionDecision"], out["permissionDecisionReason"]))
                self.assertNotIn("updatedInput", out)

    def test_a_builder_full_suite_run_is_refused_and_a_few_test_files_pass(self):
        smoke = "python3 scripts/lib/smoke_runner.py . "
        many = smoke + " ".join(f"tests/test_{n}.py" for n in range(13))
        few = smoke + "tests/test_drain.py tests/test_land.py"
        cases = [("bash scripts/validate.sh", True), ("bash -x scripts/validate.sh", True), ("./scripts/validate.sh", True),
                 ("cd x && scripts/validate.sh", True), ("A=1 scripts/validate.sh", True),
                 ("if true; then scripts/validate.sh; fi", True), ("function f { ./scripts/validate.sh; }", True),
                 ("git add scripts/validate.sh", False), ("grep -n q scripts/validate.sh", False),
                 (many, True), (few, False), ("git status", False), ("pytest", False)]
        headless = {failure_log.HEADLESS_ENV: "1"}
        for command, refused in cases:
            with self.subTest(command=command[:40]), mock.patch.dict(os.environ, headless):
                self.assertEqual(refused, bool(pretool.suite_reason(command)))
        # another repo's own validation command is refused by its words, and its other test commands are left to their tool
        with mock.patch.dict(os.environ, headless), mock.patch.object(pretool.policy, "validation_command", return_value=["npm", "run", "check"]):
            self.assertTrue(pretool.suite_reason("npm run check"))
            self.assertFalse(pretool.suite_reason("npm run lint"))
        # each entry point refuses itself, whatever starts it, and starts no test
        for script in (["bash", "scripts/validate.sh"], ["bash", "scripts/run-tests.sh"], [sys.executable, "scripts/lib/smoke_runner.py", "."]):
            with self.subTest(script=script[-1]):
                done = subprocess.run(script, cwd=REPO_ROOT, env={**os.environ, **headless}, capture_output=True, text=True)
                self.assertEqual(1, done.returncode)
                self.assertIn("The landing runs the full suite once.", done.stdout + done.stderr)
        # the owner's own session runs anything
        with mock.patch.dict(os.environ, {failure_log.HEADLESS_ENV: ""}):
            self.assertEqual("", pretool.suite_reason("bash scripts/validate.sh"))
        # its refusals are logged as a guard, never as a commit gate
        self.assertIn("suite_guard", pretool.policy.NON_COMMIT_GATES)

