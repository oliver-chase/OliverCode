import json
import sys
import unittest

from _support import REPO_ROOT, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import usage_sessions  # noqa: E402


class TestTranscript(unittest.TestCase):
    def test_finds_the_session_file_under_any_project_and_none_when_absent(self):
        projects = temp_dir(self)
        (projects / "p").mkdir()
        (projects / "p" / "abc.jsonl").write_text("{}\n", encoding="utf-8")
        self.assertEqual(projects / "p" / "abc.jsonl", usage_sessions.transcript("abc", projects))
        self.assertIsNone(usage_sessions.transcript("zzz", projects))

    def test_a_subagent_is_under_its_chats_folder_and_belongs_to_the_chat(self):
        projects = temp_dir(self)
        (projects / "p" / "abc" / "subagents").mkdir(parents=True)
        agent = projects / "p" / "abc" / "subagents" / "agent-1.jsonl"
        agent.write_text("{}\n", encoding="utf-8")
        self.assertEqual([agent], usage_sessions.subagents(projects / "p" / "abc.jsonl"))
        self.assertEqual("abc", usage_sessions.session_of(agent))
        self.assertEqual([], usage_sessions.subagents(projects / "p" / "none.jsonl"))


def _msg(at, mid, tokens, model="m", kind="assistant"):
    usage = {"input_tokens": tokens, "output_tokens": 1, "cache_read_input_tokens": 2, "cache_creation_input_tokens": 3}
    return json.dumps({"type": kind, "timestamp": f"2026-01-01T00:00:{at:02d}Z", "message": {"id": mid, "model": model, "usage": usage}})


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
        for model, dollars in (("claude-opus-5-6", 4), ("claude-sonnet-5-6", 2)):
            self.assertAlmostEqual(dollars, self.price(model, input_tokens=1_000_000))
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


REPLY = {"type": "assistant", "timestamp": "2026-01-01T00:00:05Z", "cwd": "/x/r", "message": {"id": "a", "model": "claude-sonnet-5-5", "usage": {"input_tokens": 3}}}
# One real-shaped row of each kind a reader meets. Each reader gives its answer for these in TestRowShape (#3074).
ROWS = {
    "reply": REPLY,
    "reply with no usage": {**REPLY, "message": {"id": "b", "usage": None}},
    "sidechain reply": {**REPLY, "isSidechain": True},
    "headless reply": {**REPLY, "entrypoint": "sdk-cli"},
    "typed message": {"type": "user", "timestamp": "2026-01-01T00:00:06Z", "message": {"role": "user", "content": "please build it"}},
    "message of text blocks": {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "image"}, {"type": "text", "text": "b"}]}},
    "tool result": {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}},
    "isMeta row": {"type": "user", "isMeta": True, "message": {"role": "user", "content": "skill text"}},
    "auto compaction": {"type": "system", "subtype": "compact_boundary", "uuid": "u1", "compactMetadata": {"trigger": "auto", "preTokens": 900}},
    "manual compaction": {"type": "system", "subtype": "compact_boundary", "uuid": "u2", "compactMetadata": {"trigger": "manual", "preTokens": 1200}},
}


class TestRowShape(unittest.TestCase):  # #3074: each kind of row is read in one place
    def line(self, name):
        return json.dumps(ROWS[name])

    def test_reply_in_gives_a_reply_with_usage_and_nothing_for_another_row(self):
        self.assertEqual((1767225605, REPLY["message"], "/x/r"), usage_sessions.reply_in(self.line("reply")))
        for name in ("reply with no usage", "typed message", "auto compaction"):
            self.assertIsNone(usage_sessions.reply_in(self.line(name)), name)
        self.assertIsNone(usage_sessions.reply_in(self.line("reply")[:-20]))  # a line still being written

    def test_chats_only_drops_a_sidechain_reply_and_a_headless_one(self):
        for name in ("sidechain reply", "headless reply"):
            self.assertIsNone(usage_sessions.reply_in(self.line(name), chats_only=True), name)
            self.assertIsNotNone(usage_sessions.reply_in(self.line(name)), name)

    def test_typed_gives_the_owners_text_and_nothing_from_a_tool_or_an_injected_row(self):
        self.assertEqual(["please build it"], usage_sessions.typed(ROWS["typed message"]))
        self.assertEqual(["a", "b"], usage_sessions.typed(ROWS["message of text blocks"]))
        for name in ("tool result", "isMeta row", "reply"):
            self.assertEqual([], usage_sessions.typed(ROWS[name]), name)

    def test_blocks_gives_the_content_blocks_and_none_for_text(self):
        self.assertEqual([{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}], usage_sessions.blocks(ROWS["tool result"]))
        self.assertEqual(3, len(usage_sessions.blocks(ROWS["message of text blocks"])))
        self.assertEqual([], usage_sessions.blocks(ROWS["typed message"]))

    def test_compaction_gives_trigger_size_and_uuid_of_a_boundary_only(self):
        self.assertEqual(("auto", 900, "u1"), usage_sessions.compaction(ROWS["auto compaction"]))
        self.assertEqual(("manual", 1200, "u2"), usage_sessions.compaction(ROWS["manual compaction"]))
        self.assertIsNone(usage_sessions.compaction(ROWS["reply"]))

    def test_epoch_is_the_rows_time_and_none_when_it_has_none_or_is_not_iso(self):
        self.assertEqual(1767225605, usage_sessions.epoch(ROWS["reply"]))
        self.assertIsNone(usage_sessions.epoch(ROWS["isMeta row"]))
        self.assertIsNone(usage_sessions.epoch({"timestamp": "soon"}))


if __name__ == "__main__":
    unittest.main()
