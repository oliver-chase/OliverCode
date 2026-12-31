"""The one model-call layer: every model call OliverCode makes runs Claude Code headless (`claude -p`) through `run_cli`.
OliverCode holds no API key and makes no paid API call, since the model, its tools and its hooks are the owner's signed-in Claude Code; standard library only."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path

from lib import claude_settings, run_scope, saved_state
from lib.failure_log import HEADLESS_ENV
from lib.local_config import claude_dir

TIMEOUT = 900
ALLOWED_TOOLS = "Read,Edit,Write,Bash,Grep,Glob"
EMPTY_MCP = '{"mcpServers":{}}'  # with --strict-mcp-config, no connector loads into a headless run (#878)
# Any value but "0" runs the call with the project's settings; "0" loads the owner's current setup.
PROJECT_ENV = "OLIVERCODE_PROJECT_SETTINGS"

TOKEN_FILE = "olivercode-builder-token"  # in ~/.claude: the limited GitHub token the owner makes for builders
# Where this machine stores sign-ins. A Read deny rule binds the file tools and, through the sandbox, every shell command.
CREDENTIALS = ("~/.ssh/**", "~/.aws/**", "~/.azure/**", "~/.gnupg/**", "~/.kube/**", "~/.config/gcloud/**", "~/.config/gh/**", "~/.config/git/credentials",
               "~/.git-credentials", "~/.netrc", "~/.npmrc", "~/.pypirc", "~/.docker/config.json", "~/Library/Keychains/**",
               "~/.claude/.credentials.json", f"~/.claude/{TOKEN_FILE}")
# The fence every headless call runs in: shell commands are sandboxed to the working folder and temp folder, and the file tools write nowhere else.
# shortcut: gh cannot verify TLS inside the macOS sandbox, and `enableWeakerNetworkIsolation` stays off; turn it on when a builder has to call gh
FENCE = {"sandbox": {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
                     "network": {"allowLocalBinding": True,
                                 "allowedDomains": ["github.com", "api.github.com", "*.githubusercontent.com", "registry.npmjs.org", "pypi.org", "files.pythonhosted.org"]}},
         "permissions": {"blockWritesOutsideWorkingDirectories": True, "deny": [f"Read({path})" for path in CREDENTIALS] + ["Bash(security:*)"]}}
# The owner's own ways to sign in, which no headless call inherits. The API keys also keep a run on the subscription, never billed per token.
OWNER_SIGN_INS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "SSH_AUTH_SOCK")
_SECRET_SUFFIX = ("_TOKEN", "_API_KEY", "_SECRET", "_PASSWORD", "_ACCESS_KEY", "_PRIVATE_KEY", "_AUTHTOKEN")  # beyond OWNER_SIGN_INS and GH_TOKEN, a sealed run drops any name ending one of these, case ignored
SECRET_NAMES = ("AWS_ACCESS_KEY_ID", "AWS_BEARER_TOKEN_BEDROCK", "ANTHROPIC_CUSTOM_HEADERS")  # secrets no ending catches, dropped by name and always denied to a builder's commands
SEALED_ENV = "OLIVERCODE_SEALED"  # set in a sealed run's own environment, so a validation it starts seals no second time (sandbox-exec cannot nest)
SEALED_GH_DIR = "olivercode-sealed-gh"  # in ~/.claude, never made: a sealed run's gh finds no config and falls back to its dud token
SHELL_STARTUP = (".zshrc", ".zprofile", ".bash_profile", ".bashrc", ".profile", ".zshenv", ".zlogin", ".bash_login", ".zlogout", ".bash_logout")  # what a new shell reads and runs, so a sealed run may not rewrite one


def _rev_parse_path(cwd: str, flag: str) -> Path | None:
    """The path git names for `flag` (such as --git-common-dir) under cwd, resolved against cwd, or None when git cannot say."""
    ran = subprocess.run(["git", "-C", cwd, "rev-parse", flag], capture_output=True, text=True)
    return (Path(cwd) / ran.stdout.strip()).resolve() if ran.returncode == 0 and ran.stdout.strip() else None


def worktree_writes(cwd: str) -> list[str]:
    """What a sandboxed commit in a linked worktree writes beyond its folder: the worktree's own git folder and the main repo's objects, refs, logs and
    packed-refs. The main repo's hooks and config stay closed. [] for a folder that is no linked worktree, when git cannot say, or when its pointer
    files (the worktree's own git-dir and the common-dir they should share) were altered to name folders outside that normal layout (#3686)."""
    own, common = _rev_parse_path(cwd, "--absolute-git-dir"), _rev_parse_path(cwd, "--git-common-dir")
    if not own or not common or own == common or own.parent.parent != common:
        return []
    return [str(p) for p in (own, common / "objects", common / "refs", common / "logs", common / "packed-refs")]


def _secret(name: str) -> bool:
    """True for an environment name a sealed run drops: every name in OWNER_SIGN_INS and GH_TOKEN by name, SECRET_NAMES, and one ending in _SECRET_SUFFIX in any case."""
    return name in OWNER_SIGN_INS or name == "GH_TOKEN" or name in SECRET_NAMES or name.upper().endswith(_SECRET_SUFFIX)


def _no_credential_helper(env: dict, gh_token: str, gh_dir: str) -> dict:
    """`env` with gh given `gh_token` and `gh_dir` (never made) and the git credential helper emptied, so neither reads a stored sign-in."""
    env["GH_TOKEN"] = gh_token
    env["GH_CONFIG_DIR"] = str(claude_dir() / gh_dir)
    # an empty helper drops the ones configured before it, such as the keychain's
    env.update({"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "",
                "GIT_CONFIG_KEY_1": "credential.helper", "GIT_CONFIG_VALUE_1": "!gh auth git-credential"})
    return env


def _link_and_target(path: Path) -> list[str]:
    """`path` and, when it is a symlink, the file or folder it points to, as profile filters: a deny on the link alone leaves its target writable."""
    out = [f'(subpath "{path}")']
    if path.is_symlink():
        out.append(f'(subpath "{path.resolve()}")')
    return out


def _seal_profile(home: str, cwd: str) -> str:
    """The sandbox-exec profile a sealed run executes under: it denies reading CREDENTIALS under `home` and starting the security tool, and denies
    writing the Claude settings, a shell startup file, the global and XDG git config, the LaunchAgents folder, cwd's shared git hooks and config and,
    unless cwd belongs to this OliverCode checkout, its scripts, core, skills, git hooks and local settings plus the launcher and Python links with their targets; it allows everything else,
    including /bin/ps running unsandboxed, since ps is setuid and a plain deny breaks it. A deny the Discovery trial could not verify without a
    pop-up, denying the keychain lookup itself, is left out; emptying the git credential helper and gh's token above cover its usual doors instead."""
    reads = [f'(subpath "{path.replace("~", home, 1)[:-3]}")' if path.endswith("/**") else f'(literal "{path.replace("~", home, 1)}")' for path in CREDENTIALS]
    writes = [f'(literal "{home}/.claude/settings.json")', f'(subpath "{home}/Library/LaunchAgents")']
    writes += [f'(literal "{home}/{name}")' for name in SHELL_STARTUP]
    writes += [f'(literal "{home}/.gitconfig")', f'(literal "{home}/.config/git/config")']
    common = _rev_parse_path(cwd, "--git-common-dir")
    if common:
        writes += [f'(subpath "{common / "hooks"}")', f'(literal "{common / "config"}")']
    oc = Path(__file__).resolve().parents[2]
    if common != _rev_parse_path(str(oc), "--git-common-dir") and not Path(cwd).resolve().is_relative_to(oc):
        for name in ("scripts", "core", "skills", ".githooks", ".claude/settings.local.json", "olivercode.local.json"):
            writes.append(f'(subpath "{oc / name}")')
        for link in (Path(home) / ".local/bin/olivercode", Path(os.environ.get("OLIVERCODE_HOME") or Path(home) / ".olivercode") / "bin"):
            writes += _link_and_target(link)
    return "\n".join((
        "(version 1)",
        "(allow default)",
        f"(deny file-read* {' '.join(reads)})",
        f"(deny file-write* {' '.join(writes)})",
        '(deny process-exec (literal "/usr/bin/security"))',
        '(allow process-exec (literal "/bin/ps") (with no-sandbox))',
    ))


def sealed(command: list[str], cwd: str | Path, env: dict | None = None) -> tuple[list[str], dict]:
    """(command, environment) to run `command` in `cwd` sealed from the owner's sign-ins: every name in OWNER_SIGN_INS, GH_TOKEN, SECRET_NAMES, and one ending
    _TOKEN, _API_KEY, _SECRET, _PASSWORD, _ACCESS_KEY, _PRIVATE_KEY or _AUTHTOKEN in any case dropped from `env` (os.environ when None), gh given a dud token and an unmade config folder, and the git
    credential helper emptied. On macOS, when the run is not already sealed or headless, `command` runs under a sandbox-exec profile (_seal_profile);
    a run already sealed or headless adds no prefix, since a second sandbox-exec fails inside the first. On another OS the variables are dropped and
    no profile is added."""
    cwd = str(cwd)
    out = {k: v for k, v in (os.environ if env is None else env).items() if not _secret(k)}
    out = _no_credential_helper(out, "no-builder-token", SEALED_GH_DIR)
    already = out.get(SEALED_ENV) == "1" or out.get(HEADLESS_ENV) == "1"
    out[SEALED_ENV] = "1"
    if already or sys.platform != "darwin":
        return list(command), out
    # resolved: sandbox-exec matches subpath and literal filters against the kernel's canonical path, so an unresolved HOME (one
    # under a symlink such as /tmp or /var) would deny nothing a real file access actually takes (#3684)
    home = str(Path(out.get("HOME") or Path.home()).resolve())
    return ["/usr/bin/sandbox-exec", "-p", _seal_profile(home, cwd), *command], out


STDERR_TAIL = 800  # characters of the CLI's stderr a result keeps (#877)


class ModelError(RuntimeError):
    """A call the layer refused or could not complete. The message says why and what to do."""


class ModelTimeout(ModelError):
    """The call ran past its timeout and was stopped. `session_id` names the Claude Code session it was running, so a caller can resume it (#877)."""

    def __init__(self, message: str, session_id: str = ""):
        super().__init__(message)
        self.session_id = session_id


class ModelStopped(ModelError):
    """The caller set the call's stop signal, so the session was ended before it finished."""


def project_settings() -> str:
    """The `--settings` JSON a project-only run takes: only OliverCode's hook entries from the owner's settings file, so the gates and guards still run (#911), and auto memory off where this checkout keeps the memory unless the owner set it on (#1686).
    Raises ModelError when that file gives none, because a run without them would commit with no gate."""
    path = claude_dir() / "settings.json"
    settings = saved_state.read(path)
    hooks = claude_settings.managed_hooks(settings)
    if not hooks:
        raise ModelError(f"A project-only run needs OliverCode's hooks in {path}, and that file has none. Run `scripts/olivercode install`.")
    out = {"hooks": hooks}
    if claude_settings.keeps_memory() and settings.get(claude_settings.AUTO_MEMORY) is not True:
        out[claude_settings.AUTO_MEMORY] = False
    return json.dumps(out)


def builder_token(folder: Path) -> str:
    """The token in `folder` (the owner's ~/.claude), or "" when the owner has made none."""
    path = folder / TOKEN_FILE
    return path.read_text(encoding="utf-8").strip() if path.is_file() else ""


def builder_env() -> dict:
    """The environment of a headless call. git and gh hold the builder token, never the owner's own."""
    env = {k: v for k, v in os.environ.items() if k not in OWNER_SIGN_INS}
    env[HEADLESS_ENV] = "1"
    return _no_credential_helper(env, builder_token(claude_dir()) or "no-builder-token", "olivercode-builder-gh")


def build_fence(cwd: str, folder: str, env: dict) -> dict:
    """FENCE for a call in `cwd` with temp folder `folder`: the folders it may write and a deny for each secret in `env`.
    A secret whose name has characters a setting cannot name leaves `env` instead."""
    held = {k for k in env if _secret(k) and k != "GH_TOKEN"}
    for name in [k for k in held if not re.fullmatch(r"[A-Za-z0-9_]+", k)]:
        held.discard(name)
        del env[name]
    deny = sorted(held | set(SECRET_NAMES))
    return {**FENCE, "sandbox": {**FENCE["sandbox"], "filesystem": {"allowWrite": [*worktree_writes(cwd), folder]}, "credentials": {"envVars": [{"name": name, "mode": "deny"} for name in deny]}}}


def run_cli(prompt: str, cwd: str, allowed_tools: str = ALLOWED_TOOLS, max_turns: int = 8, timeout: int = TIMEOUT,
            system: str = "", model: str = "", resume: str = "", schema: dict | None = None, stop: threading.Event | None = None) -> dict:
    """Run `claude -p` once in a directory: {'code', 'text', 'tokens', 'session_id', 'usage', 'cost_usd', 'stop', 'stderr', 'structured'}; `resume` continues an earlier session, `schema` is a JSON Schema the reply must fit, and `stop` as an event ends the session as at the timeout and raises ModelStopped.
    The session runs inside FENCE with the project's settings and OliverCode's own hooks (the owner's ~/.claude settings left out unless PROJECT_ENV is "0", #911, #1016), in a temp folder of its own, and `allowed_tools` is both the tools it loads and may use (#1546)."""
    if not shutil.which("claude"):
        raise ModelError("The claude command is not on PATH. Install Claude Code and sign in with `claude`.")
    project = os.environ.get(PROJECT_ENV) != "0"
    argv = ["claude", "-p", "--output-format", "json"]
    argv += ["--max-turns", str(max_turns)]
    argv += ["--strict-mcp-config", "--mcp-config", EMPTY_MCP]
    if project:
        argv += ["--setting-sources", "project,local"]
    folder = os.path.realpath(run_scope.make_folder())  # the call's temp folder: without it in the fence, Python's tempfile falls back to the worktree (#2933)
    env = builder_env()
    fence = build_fence(cwd, folder, env)
    argv += ["--settings", json.dumps({**fence, **(json.loads(project_settings()) if project else {})})]
    if allowed_tools:
        argv += ["--tools", allowed_tools, "--allowedTools", allowed_tools]  # --tools loads only these; --allowedTools alone approves them and still loads every built-in (#1546)
    if system:
        argv += ["--append-system-prompt", system]
    if model:
        argv += ["--model", model]
    if schema:
        argv += ["--json-schema", json.dumps(schema)]
    if resume:
        argv += ["--resume", resume]
        known = resume
    else:
        known = str(uuid.uuid4())  # a session id we chose, so a run that times out can still be resumed
        argv += ["--session-id", known]
    try:
        with tempfile.TemporaryFile("w+") as sent:  # the prompt goes on the session's input: an argument over ARG_MAX fails with "Argument list too long" (#3655)
            sent.write(prompt)
            sent.seek(0)
            ran = run_scope.run(argv, folder=folder, cwd=cwd, stdin=sent, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout, env=env, **({"stop": stop} if stop else {}))
    except subprocess.TimeoutExpired as exc:
        raise ModelTimeout(f"claude -p ran past {timeout} seconds and was stopped.", known) from exc
    if stop and stop.is_set():
        raise ModelStopped("The story was closed or moved, so its session was stopped.")
    out = {"code": ran.returncode, "text": ran.stdout, "tokens": 0, "session_id": "", "stop": "", "stderr": (ran.stderr or "").strip()[-STDERR_TAIL:],
           "usage": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}, "cost_usd": None, "structured": None}
    try:
        data = json.loads(ran.stdout)
        out["text"] = str(data.get("result") or "")
        out["session_id"] = str(data.get("session_id") or "")
        if isinstance(data.get("structured_output"), dict):
            out["structured"] = data["structured_output"]
        out["stop"] = str(data.get("terminal_reason") or data.get("subtype") or "")
        if not out["text"] and data.get("errors"):
            out["text"] = "; ".join(str(e) for e in data["errors"])
        usage = data.get("usage") or {}
        ints = {k: v for k, v in usage.items() if isinstance(v, int) and k.endswith("tokens")}
        out["tokens"] = sum(v for k, v in ints.items() if "cache_read" not in k)
        out["usage"] = {"input": ints.get("input_tokens", 0), "output": ints.get("output_tokens", 0),
                        "cache_read": ints.get("cache_read_input_tokens", 0), "cache_write": ints.get("cache_creation_input_tokens", 0)}
        cost = data.get("total_cost_usd")
        out["cost_usd"] = float(cost) if isinstance(cost, (int, float)) else None
    except (ValueError, AttributeError):
        pass
    return out
