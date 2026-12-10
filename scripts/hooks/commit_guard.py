#!/usr/bin/env python3
"""Claude Code PreToolUse hook helper (Bash): refuses a `git commit` that would skip the repo's gates.

Git's own pre-commit hook cannot catch the case where it never runs. This hook sits one
level up, in Claude Code, and refuses a commit in five cases:

- the repo ships `.githooks/pre-commit` but git is not pointed at it (see repo_gates)
- the commit passes `--no-verify` or `-n`, which skips every hook
- the commit is wrapped in `bash -c`, `sh -c`, `zsh -c` or `eval`; the wrapped string is read as a command line
- the command overrides `core.hooksPath`: `git -c`, `--config-env`, a `GIT_CONFIG_*` variable, or an earlier `git config` in the same line
- an alias chain is deeper than 200 expansions, too deep to follow to its end

A repo with no gates of its own commits normally, with any flags, since there is nothing to
skip; the session-start check names that gap.
Fails open on anything it cannot parse: a guard that blocks a legitimate commit because of
its own bug costs more than the rare case it misses.
"""

from __future__ import annotations

import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib import policy, repo_gates  # noqa: E402

# git's global options whose value is the next word; read as a subcommand, the value hid the commit.
GLOBAL_VALUE_OPTIONS = {"--git-dir", "--work-tree", "--namespace", "--super-prefix"}


def _located(where: Path, option: str, value: str) -> Path:
    """The directory a commit runs against once `--git-dir` or `--work-tree` names one."""
    path = (where / Path(value).expanduser()).resolve()
    if option == "--git-dir":
        return path.parent if path.name == ".git" else path
    return path if option == "--work-tree" else where


def _wrapped(words: list[str], here: Path, exported: list[str], env: list[str],
             aliases_in: dict | None, depth: int, seen: frozenset,
             verbs: tuple) -> tuple[bool, list]:
    """`bash -c "git commit ..."` or `eval ...` hides the commit inside a string; read that
    string as a command line. (matched, entries) -- matched is True for a shell or eval word."""
    if words and Path(words[0]).name in policy.SHELLS:
        flags = [k for k, w in enumerate(words[1:], 1)
                 if w.startswith("-") and not w.startswith("--") and "c" in w]
        if not (flags and flags[0] + 1 < len(words)):
            return True, []
        inner = _commits(words[flags[0] + 1], here, aliases_in, depth + 1, seen, verbs)
        return True, [(w, k, exported + env + e, a) for w, k, e, a in inner]
    if words and Path(words[0]).name == "eval":
        inner = _commits(" ".join(words[1:]), here, aliases_in, depth + 1, seen, verbs)
        return True, [(w, k, exported + env + e, a) for w, k, e, a in inner]
    return False, []


def _git_prefix(words: list[str], here: Path, aliases_in: dict | None, exported: list[str],
                 env: list[str]) -> tuple[list[str], int, Path, dict]:
    """git's global options before the subcommand: (-c keys they set, the subcommand's index, the
    directory it runs in, `git -c alias.ci='commit -n' ci`'s aliases)."""
    keys, i, where = [], 1, here
    aliases = dict(aliases_in or {})
    while i < len(words) and words[i].startswith("-"):
        w = words[i]
        nxt = words[i + 1] if i + 1 < len(words) else ""
        if w == "-C" and nxt:
            where = (where / Path(nxt).expanduser()).resolve()
            i += 2
        elif w in ("-c", "--config-env") and nxt:
            keys.append(nxt.split("=", 1)[0].lower())
            _alias(nxt if w == "-c" else _from_env(nxt, exported + env), aliases)
            i += 2
        elif w.startswith("-c") and len(w) > 2:
            keys.append(w[2:].split("=", 1)[0].lower())
            _alias(w[2:], aliases)
            i += 1
        elif w.startswith("--config-env="):
            keys.append(w.split("=", 1)[1].split("=", 1)[0].lower())
            _alias(_from_env(w.split("=", 1)[1], exported + env), aliases)
            i += 1
        elif w.split("=", 1)[0] in GLOBAL_VALUE_OPTIONS and ("=" in w or nxt):
            option, value = w.split("=", 1) if "=" in w else (w, nxt)
            where = _located(where, option, value)
            i += 1 if "=" in w else 2
        else:
            i += 1
    return keys, i, where, aliases


def _hookspath_changed(words: list[str], i: int) -> bool:
    """True when `git ... config core.hooksPath ...` at index i points git away from the gates."""
    if not (i < len(words) and words[i] == "config"):
        return False
    rest = [w.lower() for w in words[i + 1:]]
    if "core.hookspath" not in rest:
        return False
    at = rest.index("core.hookspath")
    value = rest[at + 1] if at + 1 < len(rest) else ""
    unsets = any(w.startswith("--unset") for w in rest)
    # Pointing git back at the repo's own gates is the fix the refusal message recommends.
    restores = value in (".githooks", "./.githooks") and not unsets
    return (at + 1 < len(rest) or unsets) and not restores


def _alias_commits(words: list[str], i: int, aliases: dict, where: Path, keys: list[str],
                    exported: list[str], env: list[str], depth: int, seen: frozenset,
                    verbs: tuple) -> tuple[bool, list]:
    """`git ci -n` where `ci` is an alias for `commit -n`: expand, recurse. (matched, entries)."""
    if not (i < len(words) and words[i].lower() in aliases):
        return False, []
    name = words[i].lower()
    expansion = aliases[name]
    if (name, tuple(expansion)) in seen:
        return True, []  # an alias that expands to itself; git refuses the loop
    args = words[i + 1:]
    rest = " ".join(shlex.quote(w) for w in args)
    if expansion[0] == "!":
        # git runs a shell alias with the remaining words appended, which its body
        # can also read as "$@" and $1..$9.
        body = expansion[1]
        for token in ('"${@}"', "${@}", '"${*}"', "${*}", '"$@"', "$@", '"$*"', "$*"):
            body = body.replace(token, rest)
        for n in range(9, 0, -1):
            value = shlex.quote(args[n - 1]) if n <= len(args) else ""
            for form in (f'"${{{n}}}"', f"${{{n}}}", f'"${n}"', f"${n}"):
                body = body.replace(form, value)
        line = f"{body} {rest}"
    else:
        # Reparse as a git command line, so a chained alias or leading global options resolve too.
        head = " ".join(shlex.quote(w) for w in words[:i] + expansion)
        line = f"{head} {rest}"
    inner = _commits(line, where, aliases, depth + 1, seen | {(name, tuple(expansion))}, verbs)
    return True, [(w, k + keys, exported + env + e, a) for w, k, e, a in inner]


def _verb_entry(words: list[str], i: int, where: Path, keys: list[str], hooks_path_changed: bool,
                 exported: list[str],
                 env: list[str]) -> tuple[Path, list[str], list[str], list[str]]:
    """The (directory, config keys, env, commit args) tuple once words[i] is a verb in `verbs`."""
    if hooks_path_changed:
        keys = keys + ["core.hookspath"]
    for assignment in exported + env:
        name, _, value = assignment.partition("=")
        if name in ("GIT_DIR", "GIT_WORK_TREE") and value:
            where = _located(where, "--git-dir" if name == "GIT_DIR" else "--work-tree", value)
    return where, keys, exported + env, words[i + 1:]


def _segments_and_heredocs(command: str, here: Path, aliases_in: dict | None, depth: int,
                            seen: frozenset, verbs: tuple) -> tuple[list | None, list]:
    """This command's words split into runs by `;`, `&&` and the rest, plus whatever a `bash
    <<EOF` heredoc body finds. Segments is None when the caller should stop and return found."""
    try:
        segments = list(policy._segments(command))  # a heredoc body is data; keep its first line
    except ValueError:
        return None, []
    found = []
    if depth > 200:
        # far past any real alias chain; a None args entry is refused
        return None, [(here, [], [], None)]
    if depth < 2:
        for body in policy._shell_heredoc_bodies(command, True):  # `bash <<EOF` runs its body
            found += _commits(body, here, aliases_in, depth + 1, seen, verbs)
    return segments, found


def _commits(command: str, cwd: Path, aliases_in: dict | None = None, depth: int = 0,
             seen: frozenset = frozenset(), verbs: tuple = ("commit",)
             ) -> list[tuple[Path, list[str], list[str], list[str] | None]]:
    """Each `git ... commit ...` (or any verb in `verbs`) in the command: (directory it runs in, config keys it sets,
    environment assignments before it, commit args). Anything unparseable yields nothing.
    Args None means an alias chain too deep to follow, which the caller refuses."""
    here = cwd
    exported: list[str] = []  # `export NAME=value` reaches every later command in the line
    hooks_path_changed = False  # an earlier `git config core.hooksPath ...` reaches every later commit
    segments, found = _segments_and_heredocs(command, here, aliases_in, depth, seen, verbs)
    if segments is None:
        return found
    for words in segments:
        words = policy._past_keywords(words)  # `then git commit -n`, `! git commit -n`
        # A shell function definition wraps its body: `f() { git commit -n; }; f`.
        while words and (words[0] in ("{", "}") or words[0].endswith("()")):
            words = words[1:]
        env, words = policy.unwrap(words)  # past `env`, `sudo`, `nice -n 5`, `timeout 9` and the like
        if words and words[0] == "export":
            exported += [w for w in words[1:] if policy.ASSIGNMENT.match(w)]
            continue
        if len(words) >= 2 and words[0] == "cd":
            here = (here / Path(words[1]).expanduser()).resolve()
            continue
        wrapped, entries = _wrapped(words, here, exported, env, aliases_in, depth, seen, verbs)
        if wrapped:
            found += entries
            continue
        if not words or Path(words[0]).name != "git":
            continue
        keys, i, where, aliases = _git_prefix(words, here, aliases_in, exported, env)
        hooks_path_changed = hooks_path_changed or _hookspath_changed(words, i)
        matched, entries = _alias_commits(words, i, aliases, where, keys, exported, env,
                                           depth, seen, verbs)
        if matched:
            found += entries
            continue
        if i < len(words) and words[i] in verbs:
            found.append(_verb_entry(words, i, where, keys, hooks_path_changed, exported, env))
    return found


def _from_env(setting: str, env: list[str]) -> str:
    """`--config-env=KEY=VAR` takes its value from VAR: return KEY=value when the line sets VAR."""
    key, _, var = setting.partition("=")
    for assignment in reversed(env):
        name, _, value = assignment.partition("=")
        if name == var:
            return f"{key}={value}"
    return ""


def _alias(setting: str, aliases: dict) -> None:
    """Record `alias.NAME=commit ...` from a `git -c` setting as NAME -> its words."""
    key, _, value = setting.partition("=")
    if key.lower().startswith("alias.") and value.startswith("!"):
        aliases[key[len("alias."):].lower()] = ["!", value[1:]]  # a shell alias: read as a command line
        return
    if key.lower().startswith("alias.") and value:
        try:
            expansion = shlex.split(value)
        except ValueError:
            return
        if expansion:
            aliases[key[len("alias."):].lower()] = expansion  # git reads config keys without case


def _overrides_hooks_path(keys: list[str], env: list[str]) -> bool:
    if "core.hookspath" in keys:
        return True
    for assignment in env:
        name, _, value = assignment.partition("=")
        if name.startswith("GIT_CONFIG_KEY_") and value.lower() == "core.hookspath":
            return True
        if name == "GIT_CONFIG_PARAMETERS" and "core.hookspath" in value.lower():
            return True
        # A whole config file swapped in for the commit can set core.hooksPath where no key shows it.
        if name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG") and value not in ("", "/dev/null"):
            return True
    return False


VALUE_FLAGS = set("mFCct")  # commit's short flags that take a value; letters after one are that value
ATTACHED_VALUE_FLAGS = set("uS")  # optional value, only ever attached: `-uno`, `-S<keyid>`


def _skips_hooks(args: list[str]) -> bool:
    skip_next = False
    for a in args:
        if skip_next:
            skip_next = False
            continue
        if a.startswith("--no-v") and "--no-verify".startswith(a):
            return True  # git accepts any unambiguous prefix of a long option
        if a.startswith("-") and not a.startswith("--") and len(a) > 1:
            for k, ch in enumerate(a[1:]):
                if ch == "n":
                    return True
                if ch in VALUE_FLAGS:
                    skip_next = k == len(a) - 2  # the value is the next word only when the flag ends the cluster
                    break
                if ch in ATTACHED_VALUE_FLAGS:
                    break
    return False


def reason(command: str, cwd: Path) -> str:
    for where, keys, env, args in _commits(command, cwd):
        root = repo_gates.repo_root(where)
        if not (root and repo_gates.has_gates(root)):
            continue
        if args is None:
            return ("Refused: an alias chain is too deep to check whether it skips the repo's "
                    "commit gates. Shorten the chain and commit again. "
                    "See docs/GATES.md, Commit guard limits.")
        if _skips_hooks(args):
            return "This commit passes --no-verify, which skips the repo's commit gates. Commit without it and fix what the gates report. See docs/GATES.md, Commit guard limits."
        if _overrides_hooks_path(keys, env):
            return "This commit overrides core.hooksPath, which disables the repo's commit gates. Commit without the override. See docs/GATES.md, Commit guard limits."
        problem = repo_gates.gate_problem(root)
        if problem:
            return f"Refused: {problem}. Fix it, then commit again. See docs/GATES.md, Repo-local hook."
    return ""
