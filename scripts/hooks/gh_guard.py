#!/usr/bin/env python3
"""Claude Code PreToolUse hook helper (Bash): refuses a `gh` command while the shared GitHub limit holds.

Any agent that hit the limit was recorded by gh_watch.py, so the others stop before they spend more of
the account's budget. `gh api rate_limit` is free and always allowed. Each write a command holds is counted against
the hourly cap, and a command whose number of writes cannot be read is refused. Fails open on anything it cannot parse.
"""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path

from lib import failure_log, gh_budget, gh_cost, gitfiles, policy


# OliverCode scripts that call gh themselves, which the hook cannot see inside.
GH_SCRIPTS = ("complete_story", "log_action", "check_board_hygiene", "check_kanban_baseline", "backlog-setup")


LEADERS = ("env", "time", "timeout", "nice", "nohup", "sudo", "command", "exec")
# The xargs options whose value is the next word, which would otherwise read as the command it runs.
XARGS_VALUE_FLAGS = {"-a", "-d", "-E", "-I", "-J", "-L", "-n", "-P", "-R", "-s"}
# A substitution inside double quotes, which the lexer keeps within its word although the shell runs it.
SUBSTITUTION = re.compile(r"(?<!\\)\$\(([^)`\"]*)|(?<!\\)`([^`\"\\]*)`")
# Group 1 is quoted or escaped text, which stays, and group 2 the inside of a backtick substitution outside it.
BACKTICKS = re.compile(r"""('[^']*'|"(?:\\[\s\S]|[^"\\])*"|\\.)|`([^`]*)`""")
# Follows a double-quoted text holding substitutions, so each stays with the word it came from.
MARK = re.compile("\x01(\\d+)\x01")


def strip_heredocs(command: str) -> str:
    """The command without heredoc bodies. A body is text for a program, such as a script a command writes or runs,
    and none of its lines is a command the shell runs, so a line that starts with `gh` there is not a gh call."""
    return policy.HEREDOC.sub(lambda m: m.group(0)[:m.group(0).index("\n")], command)


def _shell_options(args: list[str]) -> tuple[list[str], list[str]]:
    """(a shell's own options, the words from the first one that is none), so a script's arguments are never read as options."""
    options = []
    while args and (args[0].startswith(("-", "+")) or args[0] == "<"):
        options.append(args[0])
        args = args[2 if re.fullmatch(r"[-+][A-Za-z]*[oO]|--rcfile|--init-file", args[0]) else 1:]
    return options, args


def _lex_parts(command: str) -> tuple[list[list[str]], list[list[str]], list[str]]:
    """(the words of each command the shell would run, the substitutions a double-quoted word
    marked for later, heredoc bodies a shell reads as a script) for one command line. Falls back
    to a split on `;`, `|`, `&&` and the like when the lexer cannot read it."""
    # a heredoc a shell reads is a script of commands
    bodies = list(policy.shell_heredoc_bodies(command))
    command = policy.COMMENT.sub(lambda m: m.group(1) or "", strip_heredocs(command)).replace("\\\n", "")
    # Backticks are read as $(...), so a step either form cuts ends in `$`.
    command = BACKTICKS.sub(lambda m: m.group(1) or f"$({m.group(2)})", command)
    quoted: list[list[str]] = []

    def mark(m: re.Match) -> str:
        text = m.group(1) or ""
        bodies = [b for pair in SUBSTITUTION.findall(text) for b in pair if b.strip()] if text.startswith('"') else []
        if not bodies:
            return m.group(0)
        quoted.append(bodies)
        return f"{text}\x01{len(quoted) - 1}\x01"

    try:
        parts = list(policy.lex(policy.FD_FILE.sub(r"\1", policy.FD_COPY.sub("", policy.COMMENT.sub(mark, command)))))
    except ValueError:  # one unreadable line must not hide the others
        parts = []
        for part in re.split(r"&&|\|\||[;|\n`()]", command):
            try:
                parts.append(shlex.split(part))
            except ValueError:
                continue
    return parts, quoted, bodies


def _unwrap_step(words: list[str]) -> tuple[list[str], bool, bool]:
    """Strip leaders, shell keywords and variable assignments from one step's words down to the
    real command, and (it opens a while/until loop, it is piped through xargs)."""
    opens = piped = False
    while words:
        base = words[0]
        if os.path.basename(base) == "xargs":
            piped, words = True, words[1:]
            while words and words[0].startswith("-"):
                words = words[2 if words[0] in XARGS_VALUE_FLAGS else 1:]
        elif (os.path.basename(base) in LEADERS or base in policy.KEYWORDS
              or re.fullmatch(r"[A-Za-z_]\w*=.*", base) or re.fullmatch(r"-\S+|\d+[smh]?", base)):
            opens = opens or base in ("while", "until")
            words = words[1:]
        else:
            break
    return words, opens, piped


def _unwrapped_interpreter(words: list[str]) -> tuple[list[str], str | None]:
    """When words is `python ...` or a shell: (its args past the interpreter and its flags, the
    string to read as a command line of its own, from `-c "..."` or a single word holding
    spaces); else words unchanged and None."""
    base = os.path.basename(words[0]) if words else ""
    if not (base.startswith("python") or base in policy.SHELLS):
        return words, None
    # `bash -c "gh pr merge 1"`: the command string is a command line of its own.
    options, args = _shell_options(words[1:])
    shell_c = any(re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", o) for o in options)
    if base in policy.SHELLS and args and shell_c:
        return words, args[0]
    rest = [w for w in words[1:] if not w.startswith("-")] or words
    return rest, rest[0] if len(rest) == 1 and " " in rest[0] else None


def _steps(command: str, repeated: bool = False):
    """(words, words past an interpreter, repeated) for each command the shell would run, with
    leading shell words, wrappers and variable assignments removed. `repeated` marks a command in
    a loop or run by xargs."""
    parts, quoted, bodies = _lex_parts(command)
    loops = 0
    for words in parts:
        inside = [body for w in words for i in MARK.findall(w) for body in quoted[int(i)]]
        words = [MARK.sub("", w) for w in words]
        words, opens, piped = _unwrap_step(words)
        loops += opens or words[:1] in (["for"], ["select"])
        again = repeated or piped or loops > 0
        if words and re.match(r"done(?![\w.-])", words[0]):  # also `done<list`, which the lexer keeps as one word
            loops = max(0, loops - 1)
        raw = words
        words, nested = _unwrapped_interpreter(words)
        if nested is not None:
            yield from _steps(nested, again)
            continue
        if words:
            yield raw, words, again
        for body in inside:
            yield from _steps(body, again)
    for body in bodies:
        yield from _steps(body, repeated)


def segments(command: str) -> list[list[str]]:
    """The words of each command the shell would run, with leading shell words, wrappers, variable assignments and an
    interpreter removed, so the first word is the program or script that runs."""
    return [words for _, words, _ in _steps(command)]


def _launcher_backlog_setup(words: list[str]) -> bool:
    """`olivercode backlog-setup`, which calls gh from inside the launcher."""
    return os.path.basename(words[0]) == "olivercode" and words[1:2] == ["backlog-setup"]


def _uses(steps) -> set[str]:
    """What the steps of one command spend: "rest" for `gh api` on a REST path, which costs the core budget and no
    GraphQL points, "points" for any other gh call or a script that makes one, both or neither."""
    found = set()
    for _, words, _ in steps:
        head = os.path.basename(words[0])
        if head == "gh" and words[1:3] != ["api", "rate_limit"]:
            found.add("rest" if words[1:2] == ["api"] and "graphql" not in words else "points")
        elif head.startswith(GH_SCRIPTS) or _launcher_backlog_setup(words):
            found.add("points")
    return found


def uses_gh(command: str) -> bool:
    """A command that runs gh or a script that calls gh. Naming one, as `sed` or `grep` on its file does, is not running it."""
    return bool(_uses(_steps(command)))


def spends_points(command: str) -> bool:
    """A command that spends GraphQL points: a gh call that is not a REST `gh api`, or a script that calls gh."""
    return "points" in _uses(_steps(command))


WRITE_WORDS = {("issue", "create"), ("issue", "close"), ("issue", "edit"), ("issue", "comment"), ("issue", "reopen"),
               ("pr", "create"), ("pr", "merge"), ("pr", "comment"), ("pr", "close"), ("pr", "edit"),
               ("project", "item-add"), ("project", "item-edit"), ("project", "item-create"), ("project", "item-delete"),
               ("project", "create"), ("project", "edit"), ("project", "item-archive"), ("project", "link"), ("project", "field-create"),
               ("pr", "review"), ("pr", "ready"), ("pr", "reopen"), ("issue", "delete"), ("issue", "lock"), ("issue", "transfer"),
               ("release", "create"), ("release", "edit"), ("release", "delete"),
               ("repo", "create"), ("repo", "delete"), ("repo", "edit"), ("repo", "archive"), ("repo", "rename"),
               ("workflow", "run"), ("workflow", "enable"), ("workflow", "disable"), ("run", "rerun"), ("run", "cancel"),
               ("label", "create"), ("label", "edit"), ("label", "delete"), ("secret", "set"), ("secret", "delete"),
               ("variable", "set"), ("variable", "delete"),
               ("project", "delete"), ("project", "close"), ("project", "field-delete"), ("project", "copy"), ("issue", "pin"),
               ("issue", "unpin"), ("issue", "unlock"), ("issue", "develop"), ("pr", "lock"), ("pr", "update-branch"),
               ("repo", "fork"), ("repo", "sync"), ("run", "delete")}
WRITE_SCRIPTS = ("complete_story", "log_action", "backlog-setup")


# gh's global flags whose value is the next word, which would otherwise read as the subcommand.
GH_VALUE_FLAGS = {"-R", "--repo", "--hostname"}


def _step_writes(words: list[str], command: str) -> bool:
    """One command that changes GitHub: a gh write subcommand, a gh api call that is not a GET, or a script that writes."""
    if _launcher_backlog_setup(words):
        return "--apply" in words
    head = os.path.basename(words[0])
    if head != "gh":
        return head.startswith(WRITE_SCRIPTS)
    rest, skip = [], False
    for x in words[1:8]:
        if skip:
            skip = False
        elif x in GH_VALUE_FLAGS:
            skip = True
        elif not x.startswith("-"):
            rest.append(x)
    if tuple(rest[:2]) in WRITE_WORDS:
        return True
    graphql_read = rest[1:2] == ["graphql"] and "mutation" not in command  # a query sends its text with -f too
    api_write_flags = ("-X", "--method", "-f", "-F", "--field", "--raw-field", "--input")  # a prefix, so -XPOST, -fk=v and --field=k=v count
    if words[-1].endswith("$"):  # an unquoted $(...) cut the step, so its later flags are looked for in the whole command
        words = command.split()
    explicit = any(x.startswith(api_write_flags) for x in words)
    return rest[:1] == ["api"] and explicit and not any(m in words for m in ("GET", "--method=GET")) and not graphql_read


def _script_word(words: list[str]) -> tuple[str, bool] | None:
    """(the file a command runs, whether a shell was named to read it), or None when it runs no file."""
    if os.path.basename(words[0]) not in policy.SHELLS and words[0] not in ("source", "."):
        return (words[0], False) if "/" in words[0] else None
    options, args = _shell_options(words[1:])
    if any(re.fullmatch(r"-[a-z]*n[a-z]*", o) for o in options):  # `bash -n` checks the syntax and runs nothing
        return None
    return (args[0], True) if args else None


def _writes_by_untracked_script(words: list[str], command: str, cwd: Path, depth: int) -> bool:
    """A command that runs a shell script holding a gh write, where no git checkout tracks the script. A script the
    same command writes through a heredoc is read from the heredoc, as its file is not written yet.
    shortcut: a path built from a variable the command sets is not followed, resolve those if scripts slip through."""
    found = _script_word(words)
    if not found:
        return False
    word, by_shell = found
    path = cwd / os.path.expanduser(os.path.expandvars(word))
    text = None
    for m in policy.HEREDOC.finditer(command):
        opening, _, rest = m.group(0).partition("\n")
        line = command[command.rfind("\n", 0, m.start()) + 1:m.start()] + opening
        if re.search(rf"(>|\btee\s+(-a\s+)?)\s*[\"']?{re.escape(word)}(?![\w./-])", line):
            text = rest.rsplit("\n", 1)[0]
    try:
        exists = path.is_file()
        if text is None:
            if not exists or path.stat().st_size > 1_000_000:
                return False
            text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if not by_shell:
        first = text.split("\n", 1)[0]
        shell = re.match(r"#!.*\b(ba|z|da|k)?sh\b", first) if first.startswith("#!") else word.endswith((".sh", ".bash", ".zsh"))
        if not shell:
            return False
    if count_writes(text, str(cwd), depth + 1) == 0:
        return False
    if not exists:
        return True
    real = path.resolve()
    # 1 is an untracked file and 128 a folder outside any checkout. A git that did not finish refuses nothing.
    return gitfiles.run(real.parent, "ls-files", "--error-unmatch", "--", real.name, timeout=5).returncode in (1, 128)


def count_writes(command: str, cwd: str = "", depth: int = 0, steps: list | None = None) -> int | None:
    """How many writes to GitHub a command sends, or None when the number cannot be read: a write in a loop, run by
    xargs, or in a shell script that git does not track. `steps` is the command's _steps when the caller built them."""
    here, total, plain = Path(cwd or "."), 0, strip_heredocs(command)
    for raw, words, repeated in _steps(command) if steps is None else steps:
        if raw[0] == "cd" and raw[1:]:
            here = here / os.path.expanduser(os.path.expandvars(raw[-1]))
        if depth < 2 and _writes_by_untracked_script(raw, command, here, depth):
            return None
        if _step_writes(words, plain):
            if repeated:
                return None
            total += 1
    return total


ONE_PER_COMMAND = ("The GitHub writes in this command cannot be counted: one runs in a loop, through xargs or from a shell script git "
                   "does not track. Send one write per command. See docs/RULES.md, Execution.")
# A step that starts with one of these is part of a compound command, so replacing it would break the shell syntax.
COMPOUND_WORDS = policy.KEYWORDS | {"for", "select", "case", "done", "fi", "esac"}


def refusal(command: str, session: str = "", cwd: str = "", steps: list | None = None) -> str:
    """Why a `gh` command is refused, or '' when it may run. Each write of a command that passes the other checks is counted.
    `steps` is the command's _steps when the caller built them."""
    steps = list(_steps(command)) if steps is None else steps
    # Counted before the gh test: `bash w.sh` shows no gh until its script is read.
    writes = count_writes(command, cwd, steps=steps)
    if writes is None:
        return ONE_PER_COMMAND
    uses = _uses(steps)
    if not uses:
        return ""
    points = "points" in uses
    why = gh_budget.refusal("graphql" if points else "rest") or (points and (gh_budget.points_refusal() or gh_cost.share_refusal(session))) or ""
    if not why and re.search(r"\bgh\s+project\s+item-edit\b", command):  # one field of one card, about five points each
        why = ("A per-field `gh project item-edit` spends about five points a card. Put every card and field in one input "
               "file for skills/backlog/scripts/batch_project.py. See docs/RULES.md, Execution.")
    lane = "drain" if failure_log.headless() else ""  # a runner's session spends the drain's share
    return why or gh_budget.reserve_call() or (gh_budget.reserve_write(lane=lane, count=writes) if writes else "")


def check(data: dict) -> str:
    """The refusal for one hook payload, or '' when the call may run. A gh call that may run is costed: the GraphQL points
    and REST requests left before it are noted, and gh_watch.py logs the drop afterwards."""
    command = (data.get("tool_input") or {}).get("command") or ""
    steps = list(_steps(command))
    why = refusal(command, data.get("session_id") or "", data.get("cwd") or "", steps)
    if not why and data.get("tool_use_id") and _uses(steps):
        gh_cost.note_before(data["tool_use_id"])
    return why


def top_level_steps(command: str) -> list[tuple[str, str]] | None:
    """The command as (step, separator) pairs split on `&&`, `;` and newlines outside quotes, or None when it holds
    anything the split cannot keep whole: a pipe, `||`, a substitution, a subshell, a group or a heredoc."""
    steps, buf, quote, i = [], "", "", 0
    while i < len(command):
        c = command[i]
        if quote:
            quote = "" if c == quote else quote
        elif c in "'\"":
            quote = c
        elif c in "|`(){<>" or command.startswith("$(", i):
            if c not in "<>" or command.startswith("<<", i):
                return None
        elif c in ";\n" or command.startswith("&&", i):
            sep = "&&" if c == "&" else c
            steps.append((buf, sep))
            buf, i = "", i + len(sep)
            continue
        buf += c
        i += 1
    return None if quote else steps + [(buf, "")]


def hold_only_gh(command: str, why: str) -> str | None:
    """A command with a git step and a gh step, rewritten so each gh step prints the refusal and fails while the git
    steps run as written. None when the command holds no git step or cannot be split safely, which includes a loop or a
    condition, and a command whose writes cannot be counted."""
    steps = top_level_steps(command)
    if why == ONE_PER_COMMAND or not steps or any(COMPOUND_WORDS.intersection(s.split()[:1]) for s, _ in steps):
        return None
    if not any(os.path.basename(w[0]) == "git" for s, _ in steps for w in segments(s)):
        return None
    stub = f"{{ echo {shlex.quote(why)} >&2; false; }}"
    # A refused step must not stop the git steps after it, so `&&` after a stub becomes `;`.
    return "".join(f"{stub}{';' if sep == '&&' else sep}" if uses_gh(s) else f"{s}{sep}" for s, sep in steps)
