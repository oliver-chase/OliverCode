import json
import os
import re
import subprocess
import sys
import unittest

from _support import REPO_ROOT, load_script, temp_dir

watch_guard = load_script("scripts/hooks/watch_guard.py")
from lib import claude_settings  # noqa: E402


class TestWatchGuard(unittest.TestCase):
    """#1490: a watch that wakes a session on every drain event is refused, and a one-off read or a foreground watch passes.
    #1614: a wait loop on pgrep with no time limit or attempt count is refused with the bounded form."""

    LOG = "~/.olivercode/run-log.jsonl"
    DRAIN_LOG = "~/.olivercode/logs/drain-oc-staging.log"
    LOOP = "until ! pgrep -f scripts/validate.sh >/dev/null; do sleep 10; done"

    def decision(self, tool, command, background=False):
        payload = {"tool_name": tool, "tool_input": {"command": command, **({"run_in_background": True} if background else {})}, "cwd": "/"}
        return watch_guard.reason(payload)

    def test_a_per_event_watcher_is_refused_in_monitor_and_in_the_background(self):
        for command in (f"tail -f {self.LOG}", f"tail -F {self.LOG} | grep --line-buffered landed", f"tail -n0 -qF {self.LOG}",
                        f"tail --follow=name {self.LOG}", f"f={self.LOG}; nohup tail -f \"$f\"", f"while true; do grep landed {self.LOG}; sleep 30; done",
                        f"until grep -q run-end {self.LOG}; do sleep 5; done", f"bash -c 'tail -f {self.LOG}'", "olivercode watch oc-staging",
                        "cd /tmp && python3 /oc/scripts/olivercode watch", "while true; do olivercode watch r; done",
                        "if true; then olivercode watch r; fi", "function f { olivercode watch r; }; f", f"{{ tail -f {self.LOG}; }}",
                        f"function f {{ until grep -q run-end {self.LOG}; do sleep 5; done; }}", f"tail -f {self.DRAIN_LOG}",
                        f"while true; do grep landed {self.DRAIN_LOG}; sleep 30; done"):
            for tool, background in (("Monitor", False), ("Bash", True)):
                self.assertIn("olivercode watch REPO --until-exit", self.decision(tool, command, background), command)

    def test_one_off_reads_a_foreground_watch_and_the_quiet_watch_pass(self):
        for command in (f"cat {self.LOG}", f"grep landed {self.LOG}", f"jq . {self.LOG}", f"tail -n 5 {self.LOG}", "tail -f server.log",
                        "olivercode watch oc-staging --until-exit", "for f in a b; do echo $f; done", "git log --grep 'olivercode watch'",
                        f"tail -n 5 {self.DRAIN_LOG}", f"cat {self.DRAIN_LOG}"):
            self.assertEqual("", self.decision("Bash", command, True), command)
        for command in (f"tail -f {self.LOG}", "olivercode watch oc-staging"):
            self.assertEqual("", self.decision("Bash", command), command)

    def test_a_monitor_waiting_on_a_command_that_already_returns_is_refused(self):
        for command in ("olivercode watch oc-staging --until-exit", "python3 -m lib.cmd_headsdown follow"):
            self.assertIn("as a background Bash call", self.decision("Monitor", command), command)
            self.assertEqual("", self.decision("Bash", command, True), command)

    def test_an_unbounded_process_wait_is_refused_with_the_bounded_form(self):
        LOOP = self.LOOP
        for command in (LOOP, "while pgrep -f x; do sleep 5; done", "while true; do pgrep x || break; sleep 5; done",
                        "while :\ndo\n  if ! pgrep -qf x; then break; fi\n  sleep 5\ndone\necho done", f"cd /tmp && {LOOP}; echo finished",
                        f"bash -c '{LOOP}'", f"nohup sh -lc '{LOOP}' > /dev/null 2>&1 &", f"eval '{LOOP}'", f"bash <<'EOF'\n{LOOP}\nEOF",
                        "while [ $(pgrep -f x | wc -l) -gt 0 ]; do sleep 5; done", "while (( $(pgrep -c x) > 0 )); do sleep 5; done",
                        "n=0; while pgrep x; do sleep 5; n=$((n+1)); echo $n; done", f"timeout 5 true; {LOOP}",
                        "while timeout 5 pgrep x; do sleep 5; done", "while pgrep x | head -1; do sleep 5; done",
                        f"for f in a b; do {LOOP}; done", f"bash <<'EOF'\n{LOOP}\nEOF\ntimeout 5 true",
                        'while [ -n "$(pgrep -f x)" ]; do sleep 5; done', 'while [[ "$(sudo pgrep x | wc -l)" -ne 0 ]]; do sleep 5; done',
                        'while test -n "`pgrep x`"; do sleep 5; done', "while pgrep x > /dev/null; do sleep 5; n=$((n+1)); done",
                        "t=0; while pgrep x && [ $t -lt 600 ]; do sleep 10; t=$((t+0)); done",
                        "while pgrep -f my-app && [ 1 -eq 1 ]; do sleep 5; done",
                        f"if true; then {LOOP}; fi", f"{{ {LOOP}; }}", f"function f {{ {LOOP}; }}", f"f() {{ {LOOP}; }}"):
            for tool, background in (("Bash", True), ("Bash", False), ("Monitor", False)):
                self.assertIn("for i in $(seq 60)", self.decision(tool, command, background), command)

    def test_a_loop_with_an_attempt_count_or_a_timeout_runs(self):
        LOOP = self.LOOP
        for command in (f"timeout 600 bash -c '{LOOP}'", f"gtimeout -k 5 10m sh -c '{LOOP}'", f"nohup timeout 600 zsh -c '{LOOP}' &",
                        "for i in $(seq 60); do pgrep -f x >/dev/null || break; sleep 10; done",
                        "n=0; until ! pgrep -f x || [ $n -ge 60 ]; do sleep 10; n=$((n+1)); done",
                        "n=0; while pgrep x && [ $n -lt 60 ]; do sleep 10; ((n++)); done",
                        "i=0; while pgrep x; do sleep 5; i=$((i + 1)); [ $i -ge 60 ] && break; done",
                        "n=0; while pgrep x && (( n++ < 60 )); do sleep 5; done", "n=60; while pgrep x && ((n-- > 0)) && [ $n -gt 0 ]; do sleep 5; done",
                        "while pgrep x && [ $SECONDS -lt 600 ]; do sleep 5; done",
                        "end=$(($(date +%s)+600)); while pgrep x && [ $(date +%s) -lt $end ]; do sleep 5; done",
                        "t=0; while pgrep x && [ $t -lt 600 ]; do sleep 10; t=$((t+10)); done",
                        't=0; while pgrep x && [ $t -lt 600 ]; do sleep 2; t="$(($t+$step))"; done',
                        "t=0; while pgrep x && [ $t -lt 600 ]; do sleep 2; t=$((2+t)); done",
                        "t=0; while pgrep x && [ $t -lt 600 ]; do sleep 2; t=$(expr $t + 2); done",
                        "n=60; while pgrep x && [ $n -gt 0 ]; do sleep 5; n=$((n-2)); done",
                        "i=0; while pgrep x; do sleep 5; ((i++)); [ $i -eq 60 ] && break; done",
                        "i=0; while pgrep x && [ $i -ne 60 ]; do sleep 5; ((i++)); done",
                        "i=0; while pgrep x; do sleep 5; ((i++)); (( i > 60 )) && break; done",
                        "i=0; while pgrep x; do sleep 5; ((i++)); ((i>=max)) && break; done",
                        "i=0; while pgrep x; do sleep 5; ((i++)); [[ $i > 5 ]] && break; done",
                        "i=0; while ((i++<60)) && pgrep x; do sleep 5; done", "i=60; while ((i-->0)) && pgrep x; do sleep 5; done",
                        f"timeout 600 bash <<'EOF'\n{LOOP}\nEOF", f"cd /tmp\nnohup gtimeout 600 sh <<EOF\n{LOOP}\nEOF"):
            self.assertEqual("", self.decision("Bash", command, True), command)

    def test_other_loops_and_quoted_text_run(self):
        LOOP = self.LOOP
        for command in ("pgrep -f x", "sleep 5; pgrep x", "until curl -s localhost; do sleep 5; done", "pgrep x; until test -f y; do sleep 1; done",
                        "while read p; do pgrep \"$p\"; done < names", f"git commit -m '{LOOP}'", f"echo \"{LOOP}\"",
                        f"cat > wait.sh <<'EOF'\n{LOOP}\nEOF"):
            self.assertEqual("", self.decision("Bash", command, True), command)

    def test_the_bounded_forms_the_message_shows_run(self):
        forms = [form for form in re.findall(r"`([^`]+)`", watch_guard.ENDLESS) if " " in form]
        self.assertTrue(forms)
        for form in forms:
            self.assertEqual("", self.decision("Bash", form, True), form)

    def test_the_pretool_hook_denies_a_monitor_and_install_matches_it(self):
        payload = {"tool_name": "Monitor", "tool_input": {"command": f"tail -f {self.LOG}"}, "cwd": "/"}
        out = subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "hooks" / "pretool_guard.py")], input=json.dumps(payload),
                             capture_output=True, text=True, env={**os.environ, "OLIVERCODE_HOME": str(temp_dir(self, "olivercode-watch-"))})
        self.assertEqual("deny", json.loads(out.stdout)["hookSpecificOutput"]["permissionDecision"])
        old = {"matcher": "Bash|Edit", "hooks": [{"type": "command", "command": claude_settings._command("pretool_guard.py", claude_settings.HOOKS_DIR)}]}
        groups = claude_settings.merge({"hooks": {"PreToolUse": [old]}})["hooks"]["PreToolUse"]
        self.assertEqual(1, len(groups))
        self.assertIn("Monitor", groups[0]["matcher"].split("|"))
