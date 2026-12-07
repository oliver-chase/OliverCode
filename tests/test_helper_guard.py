"""A chat is held to one fresh helper at a time (#1751)."""

import json
import os
import re
import sys
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

from _support import REPO_ROOT, load_script, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import claude_settings, policy  # noqa: E402

pretool = load_script("scripts/hooks/pretool_guard.py", "pretool_guard_helpers")


def launched(call, agent, name):
    """The transcript row for a background helper that started."""
    return {"type": "user", "timestamp": datetime.now(timezone.utc).isoformat(), "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call}]},
            "toolUseResult": {"status": "async_launched", "agentId": agent, "description": name}}


def ended(agent):
    return {"type": "queue-operation", "content": f"<task-notification>\n<task-id>{agent}</task-id>\n<status>completed</status>"}


def answered(call):
    """The transcript row for a helper that ran in the foreground, or a call that was refused."""
    return {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call}]}}


class TestHelperGuard(unittest.TestCase):
    def setUp(self):
        self.root = temp_dir(self, "olivercode-helpers-")
        self.config = self.root / "local.json"
        self.config.write_text("{}")
        self.transcript = self.root / "chat.jsonl"
        self.transcript.write_text("")
        self.load = 1.0
        env = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.root / "home"), "OLIVERCODE_LOCAL_CONFIG": str(self.config)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("OLIVERCODE_HEADLESS", None)
        for name, fake in (("getloadavg", lambda: (self.load, 0.0, 0.0)), ("cpu_count", lambda: 8)):
            patch = mock.patch.object(os, name, fake)
            patch.start()
            self.addCleanup(patch.stop)

    def data(self, call, name="read the diff", chat="chat", **tool_input):
        return {"tool_name": "Agent", "tool_input": {"description": name, "prompt": "read", **tool_input}, "cwd": "/tmp",
                "session_id": chat, "tool_use_id": call, "transcript_path": str(self.root / f"{chat}.jsonl")}

    def start(self, call, **kw):
        """The refusal the whole hook gives this helper start, or an empty string."""
        return " ".join(why for kind, why in pretool.verdicts(self.data(call, **kw)) if kind == "deny")

    def write(self, *rows, path=None):
        with (path or self.transcript).open("a") as fh:
            fh.writelines(json.dumps(row) + "\n" for row in rows)

    def test_a_second_helper_is_refused_and_the_running_one_is_named_until_it_ends(self):
        self.assertEqual("", self.start("t1"))
        why = self.start("t2", name="second")  # made together with the first, before the transcript shows either
        self.assertIn('"read the diff"', why)
        self.write(launched("t1", "ag1", "read the diff"))
        self.assertIn('"read the diff" (agent ag1)', self.start("t3"))
        self.write(ended("ag1"))
        self.assertEqual("", self.start("t4"))

    def test_a_finished_foreground_or_stopped_helper_frees_the_chat_and_a_resumed_one_counts(self):
        self.assertEqual("", self.start("t1"))
        self.write(answered("t1"))
        self.assertEqual("", self.start("t2"))
        self.write(launched("t2", "ag2", "second"), {"type": "user", "toolUseResult": {"task_id": "ag2"}})
        self.assertEqual("", self.start("t3"))
        self.write(answered("t3"), {"type": "user", "toolUseResult": {"success": True, "resumedAgentId": "ag2"},
                                    "timestamp": datetime.now(timezone.utc).isoformat()})
        self.assertIn('"second" (agent ag2)', self.start("t4"))

    def test_a_helper_silent_past_the_quiet_time_no_longer_counts(self):
        self.write({**launched("t1", "ag1", "long"), "timestamp": "2020-01-01T00:00:00Z"})
        own = self.root / "chat" / "subagents" / "agent-ag1.jsonl"
        own.parent.mkdir(parents=True)
        own.write_text("")
        self.assertIn("long", self.start("t2"))  # launched long ago and still writing
        old = time.time() - pretool.HELPER_QUIET - 1
        os.utime(own, (old, old))
        self.assertEqual("", self.start("t3"))
        with mock.patch.object(pretool.time, "time", return_value=time.time() + pretool.HELPER_QUIET + 1):
            self.assertEqual("", self.start("t4"))  # a start that never got a result

    def test_a_forked_helper_is_refused_whatever_is_running(self):
        why = self.start("t1", subagent_type="fork")
        self.assertIn("brief and never the history", why)
        self.assertEqual("", self.start("t2"))  # the refused fork counts as no helper

    def test_a_busy_computer_refuses_with_the_load_figure(self):
        self.load = 8.0
        self.assertEqual("", self.start("t1"))
        self.write(answered("t1"))
        self.load = 12.5
        self.assertIn("12.50 on 8 cores", self.start("t2"))

    def test_the_users_own_limit_applies(self):
        self.config.write_text('{"maxHelpers": 2}')
        self.assertEqual("", self.start("t1"))
        self.assertEqual("", self.start("t2", name="second"))
        why = self.start("t3")
        self.assertIn("2 helpers", why)
        self.assertIn('"read the diff", "second"', why)

    def test_a_helpers_own_helper_counts_toward_the_chats_limit(self):
        self.config.write_text('{"maxHelpers": 2}')
        self.write(launched("t1", "ag1", "outer"))
        own = self.root / "chat" / "subagents" / "agent-ag1.jsonl"
        own.parent.mkdir(parents=True)
        self.write(launched("t2", "ag2", "inner"), path=own)
        self.assertIn("inner", self.start("t3"))
        self.write(ended("ag2"))
        self.assertEqual("", self.start("t4"))

    def test_each_chat_keeps_its_own_count(self):
        self.assertEqual("", self.start("t1"))
        self.assertEqual("", self.start("t2", chat="other"))

    def test_a_call_another_guard_refused_is_not_counted(self):
        self.assertIn("Sonnet", self.start("t1", model="opus"))
        self.assertEqual("", self.start("t2"))

    def test_a_runners_build_and_review_are_unchanged(self):
        self.load = 40.0
        with mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "1"}):
            for call, extra in (("t1", {}), ("t2", {}), ("t3", {"subagent_type": "fork"})):
                self.assertEqual("", self.start(call, **extra))

    def test_install_matches_the_agent_tool_and_the_refusal_is_no_commit_gate(self):
        groups = claude_settings.merge({})["hooks"]["PreToolUse"]
        self.assertTrue(any("Agent" in g["matcher"].split("|") and "pretool_guard.py" in g["hooks"][0]["command"] for g in groups))
        guard = (REPO_ROOT / "scripts" / "hooks" / "pretool_guard.py").read_text(encoding="utf-8")
        self.assertLessEqual(set(re.findall(r'_(?:deny|found)\(found, "(\w+)"', guard)), policy.NON_COMMIT_GATES)


if __name__ == "__main__":
    unittest.main()
