import json
import os
import sys
import unittest

from _support import REPO_ROOT, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import intake, usage_sessions  # noqa: E402


class TestTranscript(unittest.TestCase):
    def test_finds_the_session_file_under_any_project_and_none_when_absent(self):
        projects = temp_dir(self)
        (projects / "p").mkdir()
        (projects / "p" / "abc.jsonl").write_text("{}\n", encoding="utf-8")
        self.assertEqual(projects / "p" / "abc.jsonl", usage_sessions.transcript("abc", projects))
        self.assertIsNone(usage_sessions.transcript("zzz", projects))


def _msg(at, mid, tokens, model="m", kind="assistant"):
    usage = {"input_tokens": tokens, "output_tokens": 1, "cache_read_input_tokens": 2, "cache_creation_input_tokens": 3}
    return json.dumps({"type": kind, "timestamp": f"2026-01-01T00:00:{at:02d}Z", "message": {"id": mid, "model": model, "usage": usage}})


class TestUsageIn(unittest.TestCase):
    def test_sums_each_window_across_files_once_per_message_id_and_skips_a_file_older_than_every_window(self):
        projects = temp_dir(self)
        (projects / "p" / "s" / "subagents").mkdir(parents=True)
        compact = json.dumps({"type": "system", "subtype": "compact_boundary", "timestamp": "2026-01-01T00:00:07Z"})
        (projects / "p" / "one.jsonl").write_text("\n".join([_msg(5, "a", 100), _msg(20, "b", 10), compact]), encoding="utf-8")
        (projects / "p" / "s" / "subagents" / "two.jsonl").write_text("\n".join([_msg(20, "b", 10), _msg(30, "c", 1), compact.replace("00:00:07", "00:00:25")]), encoding="utf-8")
        old = projects / "p" / "old.jsonl"
        old.write_text(_msg(6, "z", 5000), encoding="utf-8")
        start = 1767225600
        os.utime(old, (start - 100, start - 100))
        windows = [(start, start + 20), (start + 20, start + 40)]
        totals, chats, first, failed = usage_sessions.usage_in(windows, projects)
        self.assertEqual([100, 11], [t["input"] for t in totals])
        self.assertEqual((start - 100, 0), (first, failed))
        self.assertEqual(None, usage_sessions.usage_in([(0, 1)], projects / "none")[2])
        # #1817: the builder "s" is left out of the chat steps and summaries; "a" is the only chat reply, and it has no price
        self.assertEqual([{"steps": 1, "priced": 0, "dollars": 0.0, "summaries": 1}, {"steps": 0, "priced": 0, "dollars": 0.0, "summaries": 0}],
                         usage_sessions.usage_in(windows, projects, {"s"})[1])


def _reply(at, mid, model="claude-sonnet-5-5", cwd="/x/r", **usage):
    usage = {"input_tokens": 0, "output_tokens": 0, **usage}
    return json.dumps({"type": "assistant", "cwd": cwd, "timestamp": f"2026-01-01T00:{at:02d}:00Z", "message": {"id": mid, "model": model, "usage": usage}})


class TestPrice(unittest.TestCase):  # #1661
    def price(self, model="claude-sonnet-5-5", **usage):
        return usage_sessions.price({"model": model, "usage": usage})

    def test_input_output_cache_reads_and_each_kind_of_cache_write_are_priced_apart(self):
        million = 1_000_000
        for usage, dollars in (({"input_tokens": million}, 2), ({"output_tokens": million}, 10), ({"cache_read_input_tokens": million}, 0.1),
                               ({"cache_creation_input_tokens": million}, 2.5),
                               ({"cache_creation_input_tokens": million, "cache_creation": {"ephemeral_1h_input_tokens": million}}, 4)):
            self.assertAlmostEqual(dollars, self.price(**usage))

    def test_the_cli_reported_cost_of_a_recorded_call_is_reproduced(self):
        got = self.price(input_tokens=34, output_tokens=26096, cache_read_input_tokens=1634789, cache_creation_input_tokens=144213,
                         cache_creation={"ephemeral_1h_input_tokens": 144213})
        self.assertAlmostEqual(1.0013589, got)

    def test_a_long_prompt_takes_its_models_long_rates(self):
        self.assertAlmostEqual(0.01, self.price("claude-haiku-5-5", input_tokens=100_000))
        self.assertAlmostEqual(0.0500005, self.price("claude-haiku-5-5", input_tokens=100_001))

    def test_a_model_or_speed_with_no_rate_has_no_price(self):
        self.assertIsNone(self.price("claude-unknown-1", input_tokens=5))
        self.assertIsNone(self.price(input_tokens=5, speed="fast"))


class TestSplitIn(unittest.TestCase):  # #1661
    START = 1767225600  # 2026-01-01T00:00:00Z

    def test_chats_count_by_repo_with_their_subagents_and_a_logged_session_gives_only_its_seconds(self):
        projects = temp_dir(self)
        (projects / "p" / "chat" / "subagents").mkdir(parents=True)
        (projects / "p" / "built" / "subagents").mkdir(parents=True)
        lines = {"chat.jsonl": [_reply(1, "a", input_tokens=10), _reply(3, "a", input_tokens=10), _reply(30, "b", input_tokens=1),
                                _reply(31, "copy", input_tokens=500), _reply(32, "e", cwd="/x/other", input_tokens=900), _reply(33, "s", "<synthetic>")],
                 "chat/subagents/agent.jsonl": [_reply(2, "c", "mystery", input_tokens=100)],
                 "built.jsonl": [_reply(4, "d", input_tokens=7000), _reply(6, "copy", input_tokens=500)],
                 "built/subagents/agent.jsonl": [_reply(7, "f", input_tokens=1), _reply(8, "g", input_tokens=1)]}
        for name, text in lines.items():
            (projects / "p" / name).write_text("\n".join(text), encoding="utf-8")
        (found,), sessions, first, failed = usage_sessions.split_in([(self.START, self.START + 3600)], {"built"}, {"/x/r": "o/r"}.get, projects)
        chats = found["chats"]["o/r"]
        self.assertEqual(["o/r"], list(found["chats"]))
        self.assertEqual(111, sum(chats["tokens"]))  # the builder's copy, the other folder and the CLI's own reply are left out
        self.assertEqual(1, chats["dollars"].count(None))
        self.assertEqual(120, sum(chats["time"]))  # the 27 minute gap is waiting
        self.assertEqual({"built": 180}, found["seconds"])
        self.assertEqual(({"chat", "built"}, self.START + 60, 0), (sessions, first, failed))


class TestUsageBetween(unittest.TestCase):
    def test_sums_the_window_once_per_message_id(self):
        path = temp_dir(self) / "t.jsonl"
        path.write_text("\n".join([_msg(5, "a", 100), _msg(20, "b", 10, "x"), _msg(20, "b", 10, "x"), _msg(21, "c", 1, kind="user"), "junk", _msg(50, "d", 1000)]), encoding="utf-8")
        start = 1767225600  # 2026-01-01T00:00:00Z
        got = usage_sessions.usage_between(path, start + 10, start + 30)
        self.assertEqual({"input": 10, "output": 1, "cache_read": 2, "cache_write": 3, "model": "x"}, got)
        self.assertEqual("", usage_sessions.usage_between(path, start + 60, start + 70)["model"])
        self.assertEqual(0, usage_sessions.usage_between(path / "none", 0, 1e12)["input"])
        self.assertEqual(1100, usage_sessions.usage_between(path, start, start + 60, counted=(start + 20, start + 30))["input"])


class TestRunner(unittest.TestCase):
    def test_a_row_with_no_runner_reads_as_drain(self):
        self.assertEqual("drain", intake.runner({"story": "story-1"}))
        self.assertEqual("thread", intake.runner({"runner": "thread"}))


if __name__ == "__main__":
    unittest.main()
