"""Tests for the unbounded-wait rule in scripts/hooks/watch_guard.py (#1614). The drain-watch rule is tested in test_claude_hooks.py."""

import re
import unittest

from _support import load_script

watch_guard = load_script("scripts/hooks/watch_guard.py")

LOOP = "until ! pgrep -f scripts/validate.sh >/dev/null; do sleep 10; done"


def decision(command, tool="Bash", background=True):
    tool_input = {"command": command, **({"run_in_background": True} if background else {})}
    return watch_guard.reason({"tool_name": tool, "tool_input": tool_input, "cwd": "/"})


class TestUnboundedWait(unittest.TestCase):
    def test_an_unbounded_process_wait_is_refused_with_the_bounded_form(self):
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
                        "while pgrep -f my-app && [ 1 -eq 1 ]; do sleep 5; done"):
            for tool, background in (("Bash", True), ("Bash", False), ("Monitor", False)):
                self.assertIn("for i in $(seq 60)", decision(command, tool, background), command)

    def test_a_loop_with_an_attempt_count_or_a_timeout_runs(self):
        for command in (f"timeout 600 bash -c '{LOOP}'", f"gtimeout -k 5 10m sh -c '{LOOP}'", f"nohup timeout 600 zsh -c '{LOOP}' &",
                        "for i in $(seq 60); do pgrep -f x >/dev/null || break; sleep 10; done",
                        "n=0; until ! pgrep -f x || [ $n -ge 60 ]; do sleep 10; n=$((n+1)); done",
                        "n=0; while pgrep x && [ $n -lt 60 ]; do sleep 10; ((n++)); done",
                        "i=0; while pgrep x; do sleep 5; i=$((i + 1)); [ $i -ge 60 ] && break; done",
                        "n=0; while pgrep x && (( n++ < 60 )); do sleep 5; done", "n=60; while pgrep x && ((n-- > 0)) && [ $n -gt 0 ]; do sleep 5; done",
                        "while pgrep x && [ $SECONDS -lt 600 ]; do sleep 5; done",
                        "end=$(($(date +%s)+600)); while pgrep x && [ $(date +%s) -lt $end ]; do sleep 5; done",
                        "t=0; while pgrep x && [ $t -lt 600 ]; do sleep 10; t=$((t+10)); done",
                        "t=0; while pgrep x && [ $t -lt 600 ]; do sleep 2; t=$(( t + 2 )); done",
                        't=0; while pgrep x && [ $t -lt 600 ]; do sleep 2; t="$(($t+$step))"; done',
                        "t=0; while pgrep x && [ $t -lt 600 ]; do sleep 2; t=$((2+t)); done",
                        "t=0; while pgrep x && [ $t -lt 600 ]; do sleep 2; t=$(expr $t + 2); done",
                        "n=60; while pgrep x && [ $n -gt 0 ]; do sleep 5; n=$((n-2)); done",
                        "i=0; while pgrep x; do sleep 5; ((i++)); [ $i -eq 60 ] && break; done",
                        "i=0; while pgrep x && [ $i -ne 60 ]; do sleep 5; ((i++)); done",
                        "i=0; while pgrep x; do sleep 5; ((i++)); (( i > 60 )) && break; done",
                        "i=0; while pgrep x; do sleep 5; ((i++)); ((i>=max)) && break; done",
                        "i=0; while pgrep x; do sleep 5; ((i++)); ((i==60)) && break; done",
                        "i=0; while pgrep x; do sleep 5; ((i++)); [[ $i > 5 ]] && break; done",
                        "i=0; while ((i++<60)) && pgrep x; do sleep 5; done", "i=60; while ((i-->0)) && pgrep x; do sleep 5; done",
                        f"timeout 600 bash <<'EOF'\n{LOOP}\nEOF", f"cd /tmp\nnohup gtimeout 600 sh <<EOF\n{LOOP}\nEOF"):
            self.assertEqual("", decision(command), command)

    def test_other_loops_and_quoted_text_run(self):
        for command in ("pgrep -f x", "sleep 5; pgrep x", "until curl -s localhost; do sleep 5; done", "pgrep x; until test -f y; do sleep 1; done",
                        "while read p; do pgrep \"$p\"; done < names", f"git commit -m '{LOOP}'", f"echo \"{LOOP}\"",
                        f"cat > wait.sh <<'EOF'\n{LOOP}\nEOF"):
            self.assertEqual("", decision(command), command)

    def test_the_bounded_forms_the_message_shows_run(self):
        forms = [form for form in re.findall(r"`([^`]+)`", watch_guard.ENDLESS) if " " in form]
        self.assertEqual(2, len(forms))
        for form in forms:
            self.assertEqual("", decision(form), form)


if __name__ == "__main__":
    unittest.main()
