"""A tracked permission policy per repo, enforced before an agent acts.

`.olivercode/policy.json` lists the commands and paths an agent may use and the moments it must
stop and ask. `scripts/hooks/policy_guard.py` calls `evaluate_bash` and `evaluate_path` on every
Bash, Edit and Write call, and each deny or ask is written to the failure log. A repo with no
policy file gets the headless download rule only, and `olivercode health` reports it.

Standard library only: the hook runs on every tool call.
"""

from __future__ import annotations

import fnmatch
import ipaddress
import json
import os
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path

try:
    from lib import failure_log, gitfiles
    from lib.local_config import OC_ROOT
except ImportError:  # loaded bare, with scripts/lib on the path
    import failure_log
    import gitfiles
    from local_config import OC_ROOT

POLICY_FILE = ".olivercode/policy.json"
# A wrapper runs the command that follows it. VALUE_OPTIONS lists the options that take a value, and
# OPERANDS the positional arguments (a duration) that sit between the wrapper and its command.
XARGS_VALUE_FLAGS = {"-a", "-d", "-E", "-I", "-J", "-L", "-n", "-P", "-R", "-s"}
VALUE_OPTIONS = {"env": {"-u", "-C", "-S"}, "command": set(), "builtin": set(), "exec": {"-a"}, "nohup": set(),
                 "sudo": {"-u", "-g", "-h", "-p", "-C", "-T", "-r", "-t", "-U"}, "time": {"-f", "-o"},
                 "nice": {"-n"}, "timeout": {"-s", "-k"}, "gtimeout": {"-s", "-k"}}
OPERANDS = {"timeout": 1, "gtimeout": 1}
WRAPPERS = set(VALUE_OPTIONS)
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
INTERPRETERS = re.compile(r"(?:python|node|ruby|perl)[\d.]*$")
OPERATOR_CHARS = ";&|()`\n"
NESTING = 8  # how many strings run by `eval`, `bash -c` or a shell heredoc `commands` follows, one inside the next
CLOSERS = ("fi", "done", "esac")
MARK = re.compile("\x01(\\d+)\x01")  # follows a double-quoted text holding substitutions
REDIRECT_CHARS = "();<>|&\n"  # for a write guard: `<` and `>` also stand as their own words
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# A redirect such as 2>&1, >&2 or &>file holds `&`, which the lexer would read as an operator. A descriptor
# copy writes no file and is dropped, and &> and &>> become the file redirects > and >>.
FD_COPY = re.compile(r"\d*[<>]&(?:\d+-?|-)(?=\s|$|[;&|)])")
FD_FILE = re.compile(r"&(>>?)")
# A heredoc's body is data for the command, unless a shell reads it as its script (shell_heredoc_bodies).
HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)(\w+)\1[^\n]*\n.*?^[ \t]*\2[ \t]*$", re.S | re.M)
# The shell words that stand before the command they run, or close a compound command ahead of its redirects.
KEYWORDS = {"do", "then", "if", "elif", "else", "while", "until", "!", "{", "}", "fi", "done", "esac"}
SPECIAL = re.compile(r"""['"\\#]""")
CASE_WORD = re.compile(r"(?<![\w.-])(case|esac)(?![\w.-])")
# Group 1 is quoted or escaped text, which stays, and group 2 the inside of a backtick substitution outside it.
BACKTICKS = re.compile(r"""('[^']*'|"(?:\\[\s\S]|[^"\\])*"|\\.)|`([^`]*)`""")
# A `NAME()` header declares a function and runs nothing, so only its body is read. Group 1 is quoted or escaped text.
DEFINITION = re.compile(r"""('[^']*'|"(?:\\[\s\S]|[^"\\])*"|\\.)|(?<![^\s;&|(){}])(?:function[ \t]+)?[^\s;&|()<>'"\\=$]+[ \t]*\(\)(?=\s*[{(])""")

# The command denials every repo gets, with or without a policy file: a downloaded script piped or substituted into a shell
# (the shell at any path, behind sudo or env), and a command that points git's hooks anywhere but .githooks.
SHELL_WORD = r"(?:\S*/)?(?:ba|z|da|k|c|tc|fi)?sh\b"
WRAPPER_WORD = r"(?:\S*/)?(?:sudo|env)(?:\s+-\S+(?:\s+\S+)?)*(?:\s+\w+=\S*)*\s+"
DENY_COMMANDS = [
    rf"(curl|wget)\b.*\|\s*(?:{WRAPPER_WORD})*{SHELL_WORD}",
    rf"(?<!\S)(?:{SHELL_WORD}|source|eval|\.(?=\s))(?:\s+-\S+)*\s*(?:\$[\s\x00(]*|(?:<\s*)+\(\s*|`\s*)(curl|wget)",  # the view spaces out <( and $(, and a quoted word holds \x00 for each space and parenthesis
    r"git\s+-c\s+core\.hooksPath=(?!(\./)?\.githooks\b)",
    r"git\s+config\s+(\S+\s+)*--unset(-all)?\s+core\.hooksPath",
    r"git\s+config\s+(\S+\s+)*core\.hooksPath\s+(?!(\./)?\.githooks\b)[^\s;&|]",
]

DEFAULT = {
    "version": 1,
    "commands": {"allow": [], "deny": []},
    # Installs the owner has forbidden: [{"manager": "pip|brew|npm|...|*", "package": "glob", "reason": "..."}].
    "installs": {"deny": []},
    "paths": {
        "allow": ["**"],
        "deny": [".git/**", ".env", ".env.*", ".secrets/**", ".githooks/**", ".olivercode/**"],
    },
    "triggers": {"deleteFiles": 10, "push": True},
}


@dataclass
class Decision:
    kind: str  # deny or ask
    rule: str
    reason: str


KINDS = ("code", "skills", "files")
# The default for a key a repo's policy does not set, by its declared kind. A "code" repo (or one that names no
# kind) keeps every behavior as it was before kinds existed, so it holds no row here.
KIND_TESTS_DEFAULT = {"skills": {"allow": []}, "files": {"allow": []}}


def load(root: Path) -> dict | None:
    """The repo's policy, or None when it has none. A policy file that does not parse gives the default policy,
    so a broken file never lifts every rule. A declared "kind" (KINDS) fills in the keys the repo's own policy
    does not set with that kind's default (KIND_TESTS_DEFAULT for "tests"), and the repo's own keys always win."""
    try:
        text = (root / POLICY_FILE).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return DEFAULT
    if not isinstance(data, dict):
        return DEFAULT
    default = KIND_TESTS_DEFAULT.get(data.get("kind"))
    return {**data, "tests": default} if default is not None and "tests" not in data else data


def repo_kind(policy: dict | None) -> str:
    """The repo's declared kind (KINDS), or "code" when its policy names none or an unknown one."""
    kind = (policy or {}).get("kind")
    return kind if kind in KINDS else "code"


def _kind_validation_default(root: Path) -> list[str] | None:
    """The validation command a repo's declared kind runs when the repo names none of its own: for "skills" with a
    skills folder, the structure check (dangling references, the description word cap, the portability scan) over
    it, the closest match since no exact skill-name-length check exists anywhere in the codebase to run; for
    "files" with an installed hook, the repo's own secrets, PII and owner-identifier gates, through
    `.githooks/pre-commit` run over the whole tree. None for "code" (unchanged) or when that prerequisite is missing."""
    kind = repo_kind(load(root))
    if kind == "skills" and (root / "skills").is_dir():
        return [sys.executable, str(OC_ROOT / "skills" / "audit" / "scripts" / "check_skill_structure.py"), "--baseline", str(root)]
    if kind == "files" and (root / ".githooks" / "pre-commit").is_file():
        return ["bash", "-c", "OLIVERCODE_SCAN_TREE=1 bash .githooks/pre-commit"]
    return None


def validation_command(cwd: str | Path) -> list[str] | None:
    """The repo's own validation command, or None when it has none this loop can run: scripts/validate.sh, then an
    `npm run NAME` that CLAUDE.md names and package.json defines, then an npm validate or check script, then the
    repo's declared kind's default (_kind_validation_default), which a repo's own command always overrides."""
    root = Path(cwd)
    if (root / "scripts" / "validate.sh").is_file():
        return ["bash", "scripts/validate.sh"]
    try:
        scripts = json.loads((root / "package.json").read_text(encoding="utf-8")).get("scripts", {})
    except (OSError, ValueError, AttributeError):
        scripts = None
    if scripts is not None:
        try:
            text = (root / "CLAUDE.md").read_text(encoding="utf-8", errors="ignore")
        except OSError:
            text = ""
        for name in [*re.findall(r"npm run ([\w:.-]+)", text), "validate", "check"]:
            if name in scripts:
                return ["npm", "run", name]
    return _kind_validation_default(root)


def tests_allow(policy: dict | None) -> set[str] | None:
    """The repo's allow list of test files, when its policy sets `tests.allow`, else None for a repo with no such
    setting, which holds its tests as every repo did before this key existed. `load` already fills this from the
    repo's kind when it names one and sets no `tests` key of its own."""
    tests = (policy or {}).get("tests")
    return set(tests.get("allow") or []) if isinstance(tests, dict) and "allow" in tests else None


def write_default(root: Path) -> Path:
    path = root / POLICY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(DEFAULT, indent=2) + "\n", encoding="utf-8")
    return path


def unwrap(words: list[str]) -> tuple[list[str], list[str]]:
    """(environment assignments, the words from the command that runs). Shell keywords, braces, `function NAME` and
    wrappers are stepped past, so `then nice -n 5 timeout 9 git x` gives ([], ["git", "x"])."""
    env: list[str] = []
    while words:
        w = words[0]
        name = os.path.basename(w)
        if ASSIGNMENT.match(w):
            env.append(w)
            words = words[1:]
        elif w in KEYWORDS:
            words = words[1:]
        elif w == "function":
            words = words[2:]
        elif name in WRAPPERS:
            words = words[1:]
            while words and words[0].startswith("-"):
                option, words = words[0], words[1:]
                if option in VALUE_OPTIONS[name] and words:
                    words = words[1:]
            for _ in range(OPERANDS.get(name, 0)):
                words = words[1:]
        else:
            break
    return env, words


def _backtick_end(text: str, i: int) -> int:
    """The index past the backtick that closes the one at `i`, or -1."""
    i += 1
    while i < len(text):
        if text[i] == "`":
            return i + 1
        i += 2 if text[i] == "\\" else 1
    return -1


def _paren_end(text: str, i: int) -> int:
    """The index past the `)` that closes a `(` just before `i`, or -1. A quoted text inside holds its own brackets, and a
    `case` pattern's `)` closes nothing."""
    depth, cases = 1, []
    while i < len(text):
        ch = text[i]
        if ch in "'\"`":
            i = text.find("'", i + 1) + 1 or -1 if ch == "'" else _double(text, i)[0] if ch == '"' else _backtick_end(text, i)
            if i < 0:
                return -1
            continue
        if ch == "\\":
            i += 2
            continue
        word = CASE_WORD.match(text, i)
        if word:
            cases.append(depth) if word[1] == "case" else cases and cases.pop()
            i = word.end()
            continue
        if ch == "(":
            depth += 1
        elif ch == ")" and not (cases and cases[-1] == depth):
            depth -= 1
            if not depth:
                return i + 1
        i += 1
    return -1


def _double(text: str, i: int) -> tuple[int, list[tuple[int, int, str]]]:
    """(the index past the double-quoted text that opens at `i`, the (start, end, body) of each substitution in it), or
    (-1, []) when it never closes. An inner quote or bracket does not end it, as in the shell. shortcut: a `$(( ))`
    arithmetic has no body, so a substitution inside it is not read; upgrade when a guard needs one."""
    spans, start = [], i
    i += 1
    while i < len(text):
        if text[i] == '"':
            return i + 1, spans
        if text.startswith("$(", i) or text[i] == "`":
            end = _paren_end(text, i + 2) if text[i] == "$" else _backtick_end(text, i)
            if end < 0:
                return -1, []
            body = text[i + 2 : end - 1] if text[i] == "$" else re.sub(r"\\([$`\"\\])", r"\1", text[i + 1 : end - 1])
            arithmetic = text[i] == "$" and body.startswith("(") and body.endswith(")")
            spans.append((i - start, end - start, "" if arithmetic or not body.strip() else body))
            i = end
        else:
            i += 2 if text[i] == "\\" else 1
    return -1, []


def _scan(command: str):
    """(kind, text, spans) for each piece of `command`: a quoted or escaped text ("q", with the spans `_double` finds in a
    double-quoted one), a comment ("c"), or the text between ("o"). A quote that never closes is plain text."""
    i = 0
    while i < len(command):
        found = SPECIAL.search(command, i)
        if not found or found.start() > i:
            end = found.start() if found else len(command)
            yield "o", command[i:end], []
            i = end
            continue
        ch, kind, bodies, end = command[i], "q", [], -1
        if ch == "'":
            end = command.find("'", i + 1) + 1 or -1
        elif ch == '"':
            end, bodies = _double(command, i)
        elif ch == "\\":
            end = i + 2 if command[i + 1 : i + 2] not in ("", "\n") else -1
        elif i == 0 or command[i - 1].isspace() or command[i - 1] in ";&|()":
            kind, end = "c", command.find("\n", i)
            end = len(command) if end < 0 else end
        yield (kind, command[i:end], bodies) if end > 0 else ("o", ch, [])
        i = end if end > 0 else i + 1


def _comments(command: str, keep=lambda text: "") -> str:
    """The text with each comment replaced by `keep(comment)`."""
    return "".join(keep(text) if kind == "c" else text for kind, text, _ in _scan(command))


def _drop_heredoc_comments(command: str) -> str:
    """The text without the comments that hold `<<`, which open no heredoc and must not swallow the lines after them."""
    return _comments(command, lambda text: "" if "<<" in text else text)


def _cut_heredocs(command: str) -> str:
    """The line with each heredoc body cut to its first line."""
    return HEREDOC.sub(lambda m: m.group(0).split("\n", 1)[0], _drop_heredoc_comments(command))


def _drop_fd(command: str) -> str:
    return FD_FILE.sub(r"\1", FD_COPY.sub("", command))


def _uncomment(command: str) -> str:
    """The text with comments and function headers dropped and continued lines joined."""
    command = _comments(command).replace("\\\n", "")
    return DEFINITION.sub(lambda m: m.group(1) or "", command)


def spell_backticks(command: str) -> str:
    """The text without comments and with backticks written as $(...), for a guard that must see where a substitution
    cut a word: it then ends in `$`. The others split at the backtick, so `rm -rf ~/`x`` still names `~/`."""
    return BACKTICKS.sub(lambda m: m.group(1) or f"$({m.group(2)})", _comments(command))


def read_line(command: str) -> str:
    """The line as every guard reads it. A heredoc body is data and is cut."""
    return _drop_fd(_uncomment(_cut_heredocs(command)))


def segments(command: str):
    """The simple commands of the line as `lex` reads it, for a hook that walks the nested forms itself."""
    return lex(read_line(command))


def shell_options(args: list[str]) -> tuple[list[str], list[str]]:
    """(a shell's own options, the words from the first one that is none), so a script's arguments are never read as options."""
    options = []
    while args and (args[0].startswith(("-", "+")) or args[0] == "<"):
        options.append(args[0])
        args = args[2 if re.fullmatch(r"[-+][A-Za-z]*[oO]|--rcfile|--init-file", args[0]) else 1:]
    return options, args


def _c_script(rest: list[str]) -> str | None:
    """The command string after -c, alone or in a flag cluster such as -lc or -ic, in a shell's words."""
    options, args = shell_options(rest)
    return args[0] if args and any(re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", o) for o in options) else None


def _tokens(command: str, punctuation: str):
    """The words and operators of `command`, one token each. A quoted separator stays in its word."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=punctuation)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    # A newline lexes as one token with the punctuation beside it, such as `\n>`, so it is split off again.
    for token in lexer:
        yield from re.findall(r"\n|[^\n]+", token) if token and set(token) <= set(punctuation) else [token]


def lex(command: str, punctuation: str = OPERATOR_CHARS):
    """The simple commands in `command`, each as its list of words."""
    words: list[str] = []
    for token in _tokens(command, punctuation):
        if token and set(token) <= set(OPERATOR_CHARS):
            if words:
                yield words
            words = []
        else:
            words.append(token)
    if words:
        yield words


def _split(command: str, punctuation: str) -> tuple[list[list[str]], list[str]]:
    """`lex` of the line, or of each part between operators when an odd quote breaks the whole, so one unreadable part
    hides no other; with the parts that could not be read."""
    try:
        return list(lex(command, punctuation)), []
    except ValueError:
        found: list[list[str]] = []
        skipped: list[str] = []
        for part in re.split(r"&&|\|\||[;|\n`()]", command):
            try:
                found += lex(part, punctuation)
            except ValueError:
                skipped.append(part.strip())
        return found, skipped


def _read(command: str, punctuation: str) -> list[list[str]]:
    return _split(command, punctuation)[0]


def unread(command: str) -> list[str]:
    """The parts of `command` that an odd quote leaves unreadable, so a guard can ask what was skipped."""
    return _split(command, OPERATOR_CHARS)[1]


def _body(heredoc: re.Match) -> str:
    return heredoc.group(0).partition("\n")[2].rsplit("\n", 1)[0]


def _script(words: list[str]) -> str | None:
    """The command line that `eval` or a shell's `-c` runs from the string it is given."""
    name, args = _head(words)
    return " ".join(args) if name == "eval" else _c_script(args) if name in SHELLS else None


def _past_xargs(args: list[str]) -> list[str]:
    """The command `xargs` runs, past its own options."""
    while args and args[0].startswith("-"):
        args = args[2 if args[0] in XARGS_VALUE_FLAGS else 1:]
    return args


def _follow(words: list[str], repeated: bool, depth: int, spell: bool, redirects: bool):
    yield words, repeated
    name, args = _head(words)
    if name == "xargs" and _past_xargs(args):
        yield from _follow(_past_xargs(args), True, depth, spell, redirects)
    script = _script(words)
    if script is not None and depth < NESTING:  # `eval` and `bash -c` run their string as a command line
        yield from command_rows(script, depth + 1, spell, redirects, repeated)


def _mark_quoted(line: str) -> tuple[str, list[list[str]]]:
    """The line with a marker after each double-quoted text that holds substitutions, and the bodies by marker, so a
    body stays with the word it came from. A quote inside a substitution is escaped, so the lexer keeps the text one word."""
    quoted: list[list[str]] = []
    out = []
    for _, text, spans in _scan(line):
        if spans:
            for a, b, _ in reversed(spans):
                text = text[:a] + text[a:b].replace("\\", "\\\\").replace('"', '\\"') + text[b:]
            if any(body for *_, body in spans):
                quoted.append([body for *_, body in spans if body])
                text += f"\x01{len(quoted) - 1}\x01"
        out.append(text)
    return "".join(out), quoted


def command_rows(command: str, depth: int = 0, spell: bool = False, redirects: bool = False, repeated: bool = False):
    """(words, repeated) of each simple command in `command`: a command inside `eval`, `bash -c` or `xargs` right after
    the one that runs it, a body of `$(...)` or backticks inside double quotes after its command, then each heredoc body a
    shell reads. `repeated` marks a command in a loop, run by `xargs`, or inside one. A part an odd quote breaks is read
    apart from the rest. `spell` reads backticks as spell_backticks does, at every depth. With `redirects`, `<` and `>` stand
    as their own words, a line that starts with its redirect gets `:` as its command so the target is not read as the
    command's name, and a heredoc body no shell runs is read too, as data after `:`, with its newlines inside the words,
    since a `>` there may write through a pipe or a substitution. A quoted body fed to python, node, ruby or perl, with no
    shell on its line, is code and is not read."""
    punctuation = REDIRECT_CHARS if redirects else OPERATOR_CHARS
    line, quoted = _mark_quoted(read_line(spell_backticks(_cut_heredocs(command)) if spell else command))
    loops = 0
    for words in _read(line, punctuation):
        inside = [body for w in words for i in MARK.findall(w) for body in quoted[int(i)]]
        words = [MARK.sub("", w) for w in words]
        rest = words if words[0] in CLOSERS else unwrap(words)[1]  # a closer keeps its redirects
        loops += bool({"while", "until"} & set(words[:len(words) - len(rest)])) or rest[:1] in (["for"], ["select"])
        again = repeated or loops > 0 or _head(words)[0] == "xargs"
        if rest and re.match(r"done(?![\w.-])", rest[0]):  # also `done<list`, which the lexer keeps as one word
            loops = max(0, loops - 1)
        yield from _follow([":", *rest] if redirects and rest and REDIRECT.match(rest[0]) else words, again, depth, spell, redirects)
        for body in inside:
            yield from command_rows(body, depth, spell, redirects, again)
    run = list(shell_heredoc_bodies(command))
    for match in HEREDOC.finditer(_drop_heredoc_comments(command)):
        body = _body(match)
        if body in run and depth < NESTING:
            yield from command_rows(body, depth + 1, spell, redirects, repeated)
        elif redirects and not _is_code(_drop_heredoc_comments(command), match):
            data = _read(_uncomment(body), punctuation.rstrip("\n"))
            yield from (([":", *words] if i == 0 else words, repeated) for i, words in enumerate(data))


def commands(command: str, depth: int = 0, spell: bool = False, redirects: bool = False):
    """The words of each simple command in `command`, as `command_rows` reads them."""
    return (words for words, _ in command_rows(command, depth, spell, redirects))


def write_segments(command: str):
    """The commands a write guard reads: `commands` with its redirects, and backticks spelled out so a write
    hidden inside them reads the same as one inside $( )."""
    return commands(command, spell=True, redirects=True)


def writes_by_folder(command: str, here: str = "."):
    """(folder, command name, words after it, targets) for each command that writes, with the folder it runs in: each `cd`
    and `pushd` moves the folders after it. A target is a path as written, so a relative one is read against its folder."""
    for words in write_segments(command):
        name, rest = _head(words)
        yield here, name, rest, [t for t in _write_targets(name, rest, True) if t and not t.startswith("&")]
        here = after_cd(here, name, rest)


def _head(words: list[str]) -> tuple[str, list[str]]:
    """The command a simple command runs, with the words that follow it."""
    _, rest = unwrap(words)
    if not rest:
        return "", []
    if REDIRECTION.match(rest[0]) and KEYWORDS & set(words[:len(words) - len(rest)]):
        return "", rest  # `} > file` runs no command, and its redirect still writes
    return os.path.basename(rest[0]), rest[1:]

head = _head  # the public name for the hooks outside this module that read a simple command


def _is_code(command: str, heredoc: re.Match) -> bool:
    """True for a quoted heredoc fed to an interpreter on a line no shell stands on, whose `>` compares and writes nothing."""
    start = command.rfind("\n", 0, heredoc.start()) + 1
    try:
        feeding = list(segments(command[start : heredoc.start()] + heredoc.group(0).split("\n", 1)[0]))
    except ValueError:
        return False
    heads = [_head(words)[0] for words in feeding]
    return bool(heredoc.group(1)) and bool(heads) and bool(INTERPRETERS.match(heads[-1])) and not SHELLS & set(heads)


def shell_heredoc_bodies(command: str):
    """The body of each heredoc that a shell reads as its script, such as `bash <<EOF`."""
    command = _drop_heredoc_comments(command).replace("\\\n", "")
    for match in HEREDOC.finditer(command):
        line = command[command.rfind("\n", 0, match.start()) + 1 : match.start()]
        try:
            feeding = list(segments(line))
        except ValueError:
            continue
        if feeding and _head(feeding[-1])[0] in SHELLS:
            yield _body(match)


def commands_with_env(command: str, spell: bool = False):
    """(words stepped past, environment assignments, command name, words after it) for each command in `commands`. The
    name is empty for a bare assignment or a closer."""
    for words in commands(command, spell=spell):
        env, unwrapped = unwrap(words)
        name, rest = _head(words)
        yield words[:len(words) - len(unwrapped)], env, name, rest


def _view(command: str) -> str:
    """The command line as its parsed words, operators kept. A quoted word that holds a space or an operator has them
    replaced by a placeholder, so text inside a commit message or an echo cannot match a pattern that reads the structure
    of the line, while an option such as `-c "core.hooksPath=x"` reads the same quoted or not."""
    out = []
    for token in _tokens(_drop_fd(_cut_heredocs(command)), OPERATOR_CHARS):
        operator = bool(token) and set(token) <= set(OPERATOR_CHARS)
        out.append(token if operator else re.sub(rf"[\s{re.escape(OPERATOR_CHARS)}]", "\x00", token))
    return " ".join(out)


def _pattern_views(command: str, depth: int = 0) -> list[str]:
    """The line a deny pattern is matched against, then the command string of each `bash -c` and `eval` in it. A line
    that does not parse is matched as written, and its parts are still read apart."""
    try:
        views = [_view(command)]
    except ValueError:
        views = [command]
    if depth < 2:
        quoted = [body for bodies in _mark_quoted(read_line(command))[1] for body in bodies]
        scripts = [_script(words) for words in commands(command, NESTING)] + list(shell_heredoc_bodies(command)) + quoted
        for script in scripts:
            if script is not None:
                views += _pattern_views(script, depth + 1)
    return views


def _glob(pattern: str) -> re.Pattern:
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out + r"\Z")


def _matches(pattern: str, rel: str) -> bool:
    """A deny pattern matches at the repo root and at any depth below it."""
    return bool(_glob(pattern).match(rel) or _glob("**/" + pattern).match(rel))


def evaluate_path(policy: dict, root: Path, file_path: str) -> Decision | None:
    """A decision for an edit of file_path, or None when the policy allows it. A relative path is read
    from the repo root, and a symlink is checked under its own name and under the file it points to."""
    base = Path(os.path.abspath(root))
    target = Path(file_path).expanduser()
    target = Path(os.path.abspath(target if target.is_absolute() else base / target))
    rels = []
    for candidate in (target, Path(os.path.realpath(target))):
        for anchor in (base, Path(os.path.realpath(base))):
            try:
                rels.append(candidate.relative_to(anchor).as_posix())
                break
            except ValueError:
                continue
    if not rels:
        return None
    paths = policy.get("paths", {})
    for rel in rels:
        for pattern in paths.get("deny", []):
            if _matches(pattern, rel):
                return Decision("deny", f"paths.deny {pattern}", f"The policy in {POLICY_FILE} denies edits to {rel} (paths.deny {pattern}). See docs/GATES.md, Permission policy.")
    allow = paths.get("allow", [])
    if allow and not any(_glob(p).match(rels[0]) for p in allow):
        return Decision("deny", "paths.allow", f"{rels[0]} is not listed in paths.allow of {POLICY_FILE}. See docs/GATES.md, Permission policy.")
    return None


# The pre-tool guards and the maintenance run log their own refusals under these names. Only a commit gate that blocked a commit is
# a commit-gate failure, which drain reads to name the gate behind a policy stop.
NON_COMMIT_GATES = {"policy", "commit_guard", "archived_guard", "placement_guard", "reset_guard", "main_checkout_guard", "model_guard",
                    "watch_guard", "gh_guard", "memory_guard", "helper_guard", "suite_guard",
                    "maintain", "pre-push", "hook-crash"}

REDIRECT = re.compile(r"^(?:\d*>>?|&>>?|>\|)$")
WRITERS_ALL = {"tee", "touch", "rm", "mv", "truncate", "chmod", "chown"}
WRITERS_LAST = {"cp", "install", "ln"}
HOME_FORMS = {"", "~", "$HOME", "${HOME}"}


def redirect_targets(words: list[str], own: bool = False) -> list[str]:
    """The files the redirects among a simple command's words write. `own` says the words come from `write_segments`, where
    every redirect is its own word, so a `>` inside a word is quoted text."""
    targets = []
    for i, w in enumerate(words):
        if REDIRECT.match(w):
            targets += words[i + 1:i + 2]
        elif not own and ">" in w and len(w) > 1 and not w.endswith(">") and not re.search(r"\s", w):  # a word holding a space is quoted text
            targets.append(re.split(r">+\|?", w)[-1])
    return targets


def _write_targets(name: str, rest: list[str], own: bool = False) -> list[str]:
    """Paths a simple command writes (`own` as redirect_targets reads it): redirect targets, tee/touch/rm/mv targets, the destination of cp, install
    and ln, `sed -i` files and `dd of=`."""
    targets = redirect_targets(rest, own) + [w[3:] for w in rest if name == "dd" and w.startswith("of=")]
    reading = {i + 1 for i, w in enumerate(rest) if w == "<"}  # the file after a lone `<` is read, not written
    words = [w for i, w in enumerate(rest) if i not in reading and not w.startswith(("-", ">", "<")) and not REDIRECT.match(w)]
    if name in WRITERS_ALL or (name == "sed" and any(w.startswith("-i") or w == "--in-place" for w in rest)):
        targets += words
    elif name in WRITERS_LAST and words:
        targets.append(words[-1])
    return targets


def _recursive(rest: list[str]) -> bool:
    """An rm flag that recurses: --recursive, or r or R in a short-flag cluster."""
    return any(w == "--recursive" or (w.startswith("-") and not w.startswith("--") and ("r" in w or "R" in w)) for w in rest)


def _recursive_rm_of_home_or_root(rest: list[str]) -> bool:
    """A recursive rm whose target is `/`, `/*`, `~`, `~/` or `$HOME`, however the flags are split."""
    recursive = _recursive(rest)
    targets = [w for w in rest if not w.startswith("-") and w[:1] in "/~$"]
    return recursive and any(w.rstrip("/").removesuffix("/*").rstrip("*").rstrip("/") in HOME_FORMS for w in targets)


def _force_push(rest: list[str]) -> bool:
    """--force, -f in a flag cluster, or a refspec that starts with +, which forces that one ref."""
    flags = [w for w in rest if w.startswith("-")]
    return any(w == "--force" or (not w.startswith("--") and "f" in w[1:]) for w in flags) or any(w.startswith("+") for w in rest)


def _skips_hooks(rest: list[str]) -> bool:
    """--no-verify, or --no-verify=..., among the push flags (a refspec never starts with a dash)."""
    return any(w == "--no-verify" or w.startswith("--no-verify=") for w in rest)


def _moved(here: str, target: str) -> str:
    return os.path.normpath(os.path.join(here, os.path.expanduser(os.path.expandvars(target))))


def after_cd(here: str, name: str, rest: list[str]) -> str:
    """The folder later commands run in: `cd` and `pushd` move it, and `cd -` or any other command leaves it."""
    if name in ("cd", "pushd") and rest != ["-"]:
        return _moved(here, next((w for w in rest if not w.startswith("-")), "~"))
    return here


# git's global options whose value is the next word; read as a subcommand, the value hid the push.
GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"}


def after_git_options(rest: list[str]) -> list[str]:
    """The words of a git command from its subcommand on, past the global options and their values."""
    i = 0
    while i < len(rest) and rest[i].startswith("-"):
        i += 2 if rest[i] in GIT_VALUE_OPTIONS else 1
    return rest[i:]


def commands_by_folder(command: str, here: str = "."):
    """(folder, environment assignments, command name, words after it) for each simple command, with the folder it runs in:
    each `cd` and `pushd` moves the folders after it, and `git -C DIR` moves its own command.
    shortcut: a `cd` inside a subshell or a branch stays in force for the rest of the line, which only refuses more, and a folder held in a variable is not followed; upgrade when a refusal of a legitimate line shows it."""
    for _, env, name, rest in commands_with_env(command):
        folder = here = after_cd(here, name, rest)
        if name == "git":
            words = iter(rest)
            for w in words:
                if w == "-C":
                    folder = _moved(folder, next(words, ""))
                elif w in GIT_VALUE_OPTIONS:
                    next(words, None)
                elif not w.startswith("-"):
                    break
        yield folder, env, name, rest


def _current_branch(folder: str) -> str:
    """The branch checked out in `folder`; empty on a detached head or outside a repo."""
    return gitfiles.out(Path(folder), "symbolic-ref", "--quiet", "--short", "HEAD", timeout=5).strip()


def _is_tag(folder: str, name: str) -> bool:
    """True when `name` is a tag in `folder` and no branch, which `git push REMOTE NAME` then pushes as a tag."""
    def has(ref: str) -> bool:
        return gitfiles.run(Path(folder), "show-ref", "--verify", "--quiet", ref, timeout=5).returncode == 0
    return has(f"refs/tags/{name}") and not has(f"refs/heads/{name}")


def _pushes_every_branch(rest: list[str]) -> bool:
    """--mirror, --all, --branches or --prune among the push flags: each acts on every branch of the remote."""
    return any(w in ("--mirror", "--all", "--branches", "--prune") for w in rest[rest.index("push") + 1:] if w.startswith("--"))


def _deleted_branches(rest: list[str]) -> list[str]:
    """The branch names a `git push` deletes on the remote: each name after `--delete` or `-d`, and each `:name` refspec."""
    rest = _without_push_options(rest)
    positional = [w.lstrip("+") for w in rest if not w.startswith("-")][1:]
    if any(w in ("--delete", "-d") for w in rest):
        return [w.removeprefix("refs/heads/") for w in positional]
    return [w[1:].removeprefix("refs/heads/") for w in positional if w.startswith(":")]


def _without_push_options(rest: list[str]) -> list[str]:
    """The words after `push` with each `-o VALUE` and `--push-option VALUE` pair and each redirect with its target removed,
    so a value or a file is never read as a remote or branch."""
    words, skip = [], False
    for w in rest[rest.index("push") + 1:] if "push" in rest else rest:
        redirect = REDIRECTION.match(w)
        if skip:
            skip = False
        elif w in ("-o", "--push-option"):
            skip = True
        elif redirect:
            skip = not redirect.group(1)
        else:
            words.append(w)
    return words


def _pushed_branches(rest: list[str], folder: str = ".") -> list[str]:
    """The branch names a `git push` creates or updates on the remote: the destination of each refspec, so
    `local:refs/heads/x` names x. A push with no refspec, such as a bare `git push`, updates the checked-out branch.
    A delete (`--delete`, `-d` or `:x`), a tag push with no refspec, `tag NAME` and a tag named in a refspec name none."""
    rest = _without_push_options(rest)
    if any(w in ("--delete", "-d") for w in rest):
        return []
    positional = [w for w in rest if not w.startswith("-")]
    if len(positional) < 2:
        if "--tags" in rest:  # --tags adds every tag to the named refspecs, so alone it pushes no branch
            return []
        current = _current_branch(folder)
        return [current] if current else []
    names, specs = [], iter(positional[1:])
    for spec in specs:
        if spec == "tag":  # `git push REMOTE tag NAME` pushes the tag NAME
            next(specs, None)
            continue
        source, _, dest = spec.lstrip("+").partition(":")
        dest = dest if ":" in spec else source
        if dest == "HEAD":  # HEAD pushes the checked-out branch
            dest = _current_branch(folder) or dest
        if source == "" or dest.startswith("refs/tags/") or dest == "HEAD" or _is_tag(folder, source):
            continue
        names.append(dest.removeprefix("refs/heads/"))
    return names


def _other_remote(rest: list[str]) -> bool:
    """True when a `git push` names a remote besides origin or rewrites history with a lease. A bare push and a push to origin go to the repo's own remote."""
    rest = _without_push_options(rest)
    if any(w.startswith("--force-with-lease") for w in rest):
        return True
    words = [w for w in rest if not w.startswith("-")]
    return bool(words) and words[0] != "origin"


def _default_branch(folder: str) -> str:
    """The branch a push lands on: engineBranch for an OliverCode checkout, else origin/HEAD."""
    return gitfiles.default_branch(folder)


BRANCH_PUSH_MESSAGE = ("{branch} is not the default branch. Decide now without asking the owner: fix it and land it on {default}, discard it, or save it with `olivercode wip`. "
                       "ALLOW_BRANCH_PUSH=1 overrides one command. See docs/GATES.md, Permission policy.")


INSTALL_SUBCOMMANDS = {"pip": {"install"}, "pipx": {"install", "inject"}, "brew": {"install", "reinstall", "upgrade"},
                       "npm": {"install", "i", "add"}, "pnpm": {"install", "i", "add"}, "yarn": {"add", "install"},
                       "uv": {"add", "install"}, "gem": {"install"}, "cargo": {"install"}, "go": {"install"}}
PACKAGE_NAME = re.compile(r"^(?:@[\w.-]+/)?[\w.+-]+")


def _installed_packages(name: str, rest: list[str]) -> tuple[str, list[str]]:
    """(manager, packages) for a package-manager install such as `pip install x==1`, `python -m pip install x`
    or `uv pip install x`, and ("", []) for any other command. A version, extra or git ref is cut from the name."""
    manager = {"pip3": "pip", "python": "pip", "python3": "pip"}.get(name, name)
    if name in ("python", "python3"):
        if rest[:2] != ["-m", "pip"]:
            return "", []
        rest = rest[2:]
    elif name == "uv" and rest[:1] == ["pip"]:
        rest, manager = rest[1:], "pip"
    if manager not in INSTALL_SUBCOMMANDS:
        return "", []
    sub = _subcommand(manager, rest)
    if sub not in INSTALL_SUBCOMMANDS[manager]:
        return "", []
    packages = []
    for w in rest[rest.index(sub) + 1:]:
        match = PACKAGE_NAME.match(w) if not w.startswith("-") else None
        if match:
            packages.append(match.group(0).lower())
    return manager, packages


def _forbidden_install(policy: dict, name: str, rest: list[str]) -> Decision | None:
    rules = policy.get("installs", {}).get("deny", [])
    if not rules:
        return None
    manager, packages = _installed_packages(name, rest)
    for rule in rules:
        if rule.get("manager", "*") not in ("*", manager):
            continue
        for package in packages:
            if fnmatch.fnmatchcase(package, str(rule.get("package", "")).lower()):
                why = rule.get("reason") or "the owner has forbidden it"
                return Decision("deny", f"installs.deny {rule.get('package')}", f"The policy in {POLICY_FILE} denies installing {package} with {manager}: {why} (installs.deny {rule.get('package')}).")
    return None


ALLOWED_HOSTS = "api.github.com and the loopback addresses (localhost, 127.0.0.0/8 and ::1)"
# The options of curl 8.7 and GNU wget that take a value, so a value is never read as an address.
VALUE_SHORT = {"curl": set("AbcCdDeEFHKmoPQrtTuUwxXyYz"), "wget": set("aABDeiIloOPQRtTUwX")}
VALUE_LONG = {
    "curl": set("""abstract-unix-socket alt-svc aws-sigv4 cacert capath cert cert-type ciphers config connect-timeout connect-to
        continue-at cookie cookie-jar create-file-mode crlfile curves data data-ascii data-binary data-raw data-urlencode
        delegation dns-interface dns-ipv4-addr dns-ipv6-addr dns-servers doh-url dump-header egd-file engine etag-compare
        etag-save expect100-timeout form form-string ftp-account ftp-alternative-to-user ftp-method ftp-port ftp-ssl-ccc-mode
        happy-eyeballs-timeout-ms haproxy-clientip header hostpubmd5 hostpubsha256 hsts interface ipfs-gateway json
        keepalive-time key key-type krb libcurl limit-rate local-port login-options mail-auth mail-from mail-rcpt max-filesize
        max-redirs max-time netrc-file noproxy oauth2-bearer output output-dir parallel-max pass pinnedpubkey preproxy proto
        proto-default proto-redir proxy proxy-cacert proxy-capath proxy-cert proxy-cert-type proxy-ciphers proxy-crlfile
        proxy-header proxy-key proxy-key-type proxy-pass proxy-pinnedpubkey proxy-service-name proxy-tls13-ciphers
        proxy-tlsauthtype proxy-tlspassword proxy-tlsuser proxy-user proxy1.0 pubkey quote random-file range rate referer
        request request-target resolve retry retry-delay retry-max-time sasl-authzid service-name socks4 socks4a socks5
        socks5-gssapi-service socks5-hostname speed-limit speed-time stderr telnet-option tftp-blksize time-cond tls-max
        tls13-ciphers tlsauthtype tlspassword tlsuser trace trace-ascii trace-config unix-socket upload-file url url-query
        user user-agent variable write-out""".split()),
    "wget": set("""accept accept-regex append-output backups base bind-address body-data body-file ca-certificate ca-directory
        certificate certificate-type ciphers compression config connect-timeout crl-file cut-dirs default-page
        directory-prefix dns-timeout domains egd-file exclude-directories exclude-domains execute follow-tags ftp-password
        ftp-user header hsts-file http-password http-user ignore-tags include-directories input-file input-metalink level
        limit-rate local-encoding max-redirect method output-document output-file password pinnedpubkey post-data post-file
        prefer-family private-key private-key-type progress proxy-password proxy-user quota random-file read-timeout referer
        regex-type reject reject-regex rejected-log remote-encoding report-speed restrict-file-names secure-protocol timeout
        tries use-askpass user user-agent wait waitretry warc-dedup warc-file warc-header warc-max-size warc-tempdir""".split()),
}
# An option that reads addresses from a file, or sends the request somewhere besides the host the URL names.
HIDING_SHORT = {"curl": set("Kx"), "wget": set("ei")}  # wget's -x only makes folders
HIDING_LONG = {
    "curl": {"abstract-unix-socket", "alt-svc", "config", "connect-to", "dns-servers", "doh-url", "ipfs-gateway", "preproxy",
             "proxy", "proxy1.0", "resolve", "socks4", "socks4a", "socks5", "socks5-hostname", "unix-socket"},
    "wget": {"config", "execute", "input-file", "input-metalink", "proxy"},
}
# A variable that points curl or wget at a proxy or at another config file. no_proxy only narrows a proxy.
REDIRECTING_ENV = re.compile(r"(?!(?i:no_proxy)=)(?:\w+_(?i:proxy)|CURL_HOME|WGETRC|SYSTEM_WGETRC|XDG_CONFIG_HOME|HOME)\+?=")
REDIRECTION = re.compile(r"^\d*(?:<<<|<<-?|<>|>>|>\||>|<)(.*)$", re.S)
# A command the parser cut at the ( of $(...) or <(...) ends in one of these.
CUT_WORD = re.compile(r"\$$|(?:^|[@=])[<>]$")
SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*")
AUTHORITY = re.compile(r"(?:[^@\s$`{}]*@)?(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._-]+)(?::\d*)?")


def _allowed_host(host: str) -> bool:
    if host in ("api.github.com", "localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _download_addresses(name: str, rest: list[str]) -> tuple[list[str], str]:
    """(the addresses a curl or wget command names, why they cannot all be read). A call for help or the version
    names none."""
    if rest and CUT_WORD.search(rest[-1]):
        return [], "it takes a word from a command substitution"
    addresses, words, options = [], iter(rest), True
    for word in words:
        if options and word == "--":
            options = False
        elif options and word.startswith("--"):
            option, equals, value = word[2:].partition("=")
            if option in ("help", "version"):
                return [], ""
            known = option in VALUE_LONG[name]
            # Both programs accept a shortened long option, so the start of a hiding one counts as it.
            if option in HIDING_LONG[name] or option.startswith("expand-") or (not known and any(h.startswith(option) for h in HIDING_LONG[name])):
                return [], f"--{option} can send it elsewhere"
            if known and not equals:
                value = next(words, None)
                if value is None:
                    return [], f"--{option} has no value on the line"
            if option == "url":
                addresses.append(value)
        elif options and word.startswith("-") and len(word) > 1:
            for i, letter in enumerate(word[1:], 1):
                if letter in HIDING_SHORT[name]:
                    return [], f"-{letter} can send it elsewhere"
                if letter in "hV":
                    return [], ""
                if letter in VALUE_SHORT[name]:
                    if i == len(word) - 1 and next(words, None) is None:
                        return [], f"-{letter} has no value on the line"
                    break
        else:
            redirect = REDIRECTION.match(word)
            if not redirect:
                addresses.append(word)
            elif not redirect.group(1):
                next(words, None)  # the file or text the redirect names
    return addresses, ""


def headless_download(command: str) -> Decision | None:
    """In a headless session, deny a curl or wget that names a host outside ALLOWED_HOSTS or whose host cannot be
    read, so text that steers a build cannot make it fetch from anywhere. Only the process environment says the
    session is headless, so a prefix on the command cannot lift the rule. The limits are in docs/GATES.md."""
    if not failure_log.headless():
        return None
    commands = list(commands_with_env(command, spell=True))
    assigned = [w for _, env, name, rest in commands for w in env + (rest if name in ("export", "declare", "typeset") else [])]
    redirected = next((w.partition("=")[0] for w in assigned if REDIRECTING_ENV.match(w)), "")
    for _, _, name, rest in commands:
        if name not in VALUE_LONG:
            continue
        addresses, unread = _download_addresses(name, rest)
        if redirected:
            unread = f"{redirected} is set on the line and can send it elsewhere"
        for address in addresses if not unread else []:
            scheme, separator, after = address.partition("://")
            authority = re.split(r"[/?#]", after if separator else address, maxsplit=1)[0]
            if scheme.lower() == "file" and separator and not authority:
                continue
            match = AUTHORITY.fullmatch(authority)
            if not match or address.startswith("@") or (separator and not SCHEME.fullmatch(scheme)):
                unread = f"`{address[:80]}` holds a variable, a pattern or a form the guard does not parse"
                break
            host = match.group(1).strip("[]").rstrip(".").lower()
            if not _allowed_host(host):
                return Decision("deny", "headless download host", f"A headless session downloads only from {ALLOWED_HOSTS}, and this {name} names {host}. See docs/GATES.md, Headless downloads.")
        if unread:
            return Decision("deny", "headless download unreadable", f"The host of this {name} cannot be read: {unread}. Write the URL on the line, with no proxy, input file or config file. A headless session downloads only from {ALLOWED_HOSTS}. See docs/GATES.md, Headless downloads.")
    return None


def evaluate_bash(policy: dict | None, command: str, repo: str = "", root: Path | None = None, where=None) -> Decision | None:
    """A decision for a Bash command line: deny, ask or None, per the kinds docs/GATES.md lists under Permission policy.
    `repo` is the folder the line starts in. Each simple command is judged under `where(folder)`, the (policy, repo root)
    of the folder it runs in, or under `policy` and `root` when `where` is None. DENY_COMMANDS and the headless download
    rule apply to every line, whatever policy a folder holds."""
    here = repo or "."
    scope = where or (lambda _folder: (policy, root))
    located = [(folder, *scope(folder), env, name, rest) for folder, env, name, rest in commands_by_folder(command, here)]
    # shortcut: a pattern is matched against the whole line, so one line that runs in two repos is read under both repos' patterns
    own = [p for p in [scope(here)[0], *(rules for _, rules, *_ in located)] if p]
    views = _pattern_views(command)
    for pattern in DENY_COMMANDS + [d for p in own for d in (p.get("commands") or {}).get("deny") or []]:
        if any(re.search(pattern, view) for view in views):
            return Decision("deny", f"commands.deny {pattern}", f"The policy in {POLICY_FILE} denies this command (commands.deny {pattern}). See docs/GATES.md, Permission policy.")
    download = headless_download(command)
    if download:
        return download
    ask = None
    for folder, rules, here_root, env, name, rest in located:
        if rules is None:
            continue
        allow, triggers = (rules.get("commands") or {}).get("allow") or [], rules.get("triggers") or {}
        if allow and name not in {*allow, "", "for", "select"}:  # a loop header runs nothing
            return Decision("deny", "commands.allow", f"`{name}` is not in commands.allow of {POLICY_FILE}. Add it there if the repo should run it. See docs/GATES.md, Permission policy.")
        sub = _subcommand(name, rest)
        hit = _forbidden_install(rules, name, rest)
        if hit:
            return hit
        if name == "rm" and _recursive_rm_of_home_or_root(rest):
            return Decision("deny", "rm home or root", "A recursive delete of the root or home folder is always denied. See docs/GATES.md, Permission policy.")
        if name == "git" and sub == "push" and _force_push(rest):
            return Decision("deny", "git push --force", "A force push rewrites shared history, so the policy denies it. Use --force-with-lease and ask the owner. See docs/GATES.md, Permission policy.")
        if name == "git" and sub == "push" and _skips_hooks(rest):
            return Decision("deny", "git push --no-verify", "`git push --no-verify` skips every pre-push gate, so the policy refuses it. Run the push without the flag and fix what the gates report. See docs/GATES.md, Pre-push gates.")
        if name == "git" and sub == "push" and _pushes_every_branch(rest):
            return Decision("deny", "git push --mirror", "`git push --mirror`, `--all`, `--branches` and `--prune` update or delete every branch on the remote at once, so the policy denies them. Push the one branch by name. See docs/GATES.md, Permission policy.")
        default = _default_branch(folder) if name == "git" and sub == "push" else ""  # one git call per push
        if name == "git" and sub == "push":
            gone = [b for b in _deleted_branches(rest) if b in (default, "main", "master")]
            if gone:
                return Decision("deny", "git push --delete", f"A push that deletes {gone[0]} destroys the default branch on the remote, so the policy denies it. See docs/GATES.md, Permission policy.")
        # ALLOW_BRANCH_PUSH=1 set in the environment of this one git command, as a prefix or through `env`, lifts the
        # branch gate. The text inside an echo or a commit message, and the prefix of another command, does not.
        if name == "git" and sub == "push" and "ALLOW_BRANCH_PUSH=1" not in env:
            stray = [b for b in _pushed_branches(rest, folder) if b not in (default, "main", "master")]
            if stray:
                return Decision("deny", "git push branch", BRANCH_PUSH_MESSAGE.format(branch=stray[0], default=default))
        if here_root is not None:
            for target in _write_targets(name, rest):
                hit = evaluate_path(rules, here_root, os.path.join(folder, os.path.expanduser(target)))
                if hit and hit.kind == "deny":
                    return Decision("deny", hit.rule, hit.reason.replace("denies edits to", "denies writes from Bash to"))
        if name == "git" and sub == "push" and triggers.get("push") and not ask and _other_remote(rest):
            ask = Decision("ask", "triggers.push",
                           "This is a push to a remote besides origin or a lease push, so the "
                           "policy asks first. A plain push to origin passes, because the pre-push "
                           "gates validate it. See docs/GATES.md, Pre-push gates.")
        limit = triggers.get("deleteFiles")
        if limit and not ask:
            targets = [w for w in rest if not w.startswith("-")]
            if name == "git" and sub == "rm" and _headless_worktree_rm(rest):
                continue
            if (name == "rm" and (_recursive(rest) or len(targets) > limit)) or (name == "git" and sub == "rm" and len(targets) - 1 > limit):
                if failure_log.headless():
                    return Decision("deny", "triggers.deleteFiles", "This deletes a folder or more than " + str(limit) +
                                     " files, and a headless session cannot answer the policy's ask, so it is refused instead. Use "
                                     "Python's shutil or tempfile for a fixture, or `git rm` by named path for tracked files, never "
                                     "`rm -rf`. See docs/GATES.md, Permission policy.")
                ask = Decision("ask", "triggers.deleteFiles", "This deletes a folder or more than " + str(limit) + " files, so the policy asks first. See docs/GATES.md, Permission policy.")
    return ask


def _headless_worktree_rm(rest: list[str]) -> bool:
    """True for `git rm` in a headless session whose paths all stay inside the working folder, since git restores
    every tracked file it removes. -C or -c, an absolute, home or parent path and a variable keep the ask. Only the
    process environment counts, so a prefix on the command cannot grant itself the exemption."""
    if not failure_log.headless() or any(w in GIT_VALUE_OPTIONS for w in rest):
        return False
    paths = [w for w in rest[rest.index("rm") + 1:] if not w.startswith("-")]
    return all(not (p.startswith(("/", "~")) or "$" in p or ".." in Path(p).parts) for p in paths)


def _subcommand(name: str, rest: list[str]) -> str:
    """The first word after the command that is not a flag, skipping the values of git's global options."""
    return next((w for w in (after_git_options(rest) if name == "git" else rest) if not w.startswith("-")), "")


def log_block(decision: Decision, repo: str, command: str = "") -> None:
    """Write the decision to the failure log, in the format failure_log.record writes: the rule, then ` | ` and the first 120 characters of the command (#1473)."""
    cmd = " ".join(command.split())[:120]
    failure_log.record("policy", f"{decision.kind} {decision.rule}" + (f" | {cmd}" if cmd else ""), repo)


# OliverCode scripts that call gh themselves, which the hook cannot see inside.
GH_SCRIPTS = ("complete_story", "log_action", "check_board_hygiene", "check_kanban_baseline")


def gh_steps(command: str, repeated: bool = False):
    """(words, words past an interpreter, repeated) for each command the shell would run, with leading shell words,
    wrappers and variable assignments removed. `repeated` marks a command in a loop or run by xargs."""
    for words, again in command_rows(command, spell=True, repeated=repeated):
        while words and words[0] not in CLOSERS:
            rest = unwrap(words)[1]  # past shell keywords, wrappers and assignments
            if rest == words and re.fullmatch(r"-\S+|\d+[smh]?", words[0]):  # a wrapper option or duration unwrap left
                rest = words[1:]
            if rest == words:
                break
            words = rest
        if not words or os.path.basename(words[0]) == "xargs":  # the command it runs is a row of its own
            continue
        raw = words
        if os.path.basename(words[0]).startswith("python") or os.path.basename(words[0]) in SHELLS:
            if _script(words) is not None:
                continue  # `bash -c "gh pr merge 1"`: its string is a row of its own
            lead = next((i for i, w in enumerate(words[1:], 1) if not w.startswith("-")), None)  # the interpreter's own options end here; the script keeps its flags
            words = words[lead:] if lead else words
            if len(words) == 1 and " " in words[0]:  # `python -c "gh pr merge 1"`
                yield from gh_steps(words[0], again)
                continue
        yield raw, words, again


def _launcher_backlog_setup(words: list[str]) -> bool:
    """`olivercode backlog-setup`, which calls gh from inside the launcher."""
    return os.path.basename(words[0]) == "olivercode" and words[1:2] == ["backlog-setup"]


def gh_uses(steps) -> set[str]:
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
    return bool(gh_uses(gh_steps(command)))


def spends_points(command: str) -> bool:
    """A command that spends GraphQL points: a gh call that is not a REST `gh api`, or a script that calls gh."""
    return "points" in gh_uses(gh_steps(command))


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
WRITE_SCRIPTS = ("complete_story", "log_action")
READ_FLAGS = {"--check-claim", "--dry-run", "--help"}  # a write script run with one of these changes nothing


# gh's global flags whose value is the next word, which would otherwise read as the subcommand.
GH_VALUE_FLAGS = {"-R", "--repo", "--hostname"}


def gh_words(words: list[str]) -> list[str]:
    """The subcommand words of a gh call, past its global flags."""
    rest, skip = [], False
    for x in words[1:8]:
        if skip:
            skip = False
        elif x in GH_VALUE_FLAGS:
            skip = True
        elif not x.startswith("-"):
            rest.append(x)
    return rest


def step_writes(words: list[str], every: list[str]) -> bool:
    """One command that changes GitHub: a gh write subcommand, a gh api call that is not a GET, or a script that writes.
    `every` is the words of every command in the line."""
    if _launcher_backlog_setup(words):
        return "--apply" in words
    head = os.path.basename(words[0])
    if head != "gh":
        return head.startswith(WRITE_SCRIPTS) and not READ_FLAGS.intersection(words)
    rest = gh_words(words)
    if tuple(rest[:2]) in WRITE_WORDS:
        return True
    graphql_read = rest[1:2] == ["graphql"] and not any("mutation" in w for w in every)  # a query sends its text with -f too
    api_write_flags = ("-X", "--method", "-f", "-F", "--field", "--raw-field", "--input")  # a prefix, so -XPOST, -fk=v and --field=k=v count
    if words[-1].endswith("$"):  # an unquoted $(...) cut the step, so its later flags are looked for in the whole command
        words = every
    explicit = any(x.startswith(api_write_flags) for x in words)
    return rest[:1] == ["api"] and explicit and not any(m in words for m in ("GET", "--method=GET")) and not graphql_read
