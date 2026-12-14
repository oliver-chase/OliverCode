"""The one model-call layer: every model call OliverCode makes runs Claude Code headless (`claude -p`) through `run_cli`.

OliverCode holds no API key and makes no paid API call. The model, its tools and its hooks are the owner's signed-in Claude Code, so a call
is covered by the same subscription as an interactive session. Standard library only.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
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


def worktree_writes(cwd: str) -> list[str]:
    """What a sandboxed commit in a linked worktree writes beyond its folder: the worktree's own git folder and the main repo's objects, refs, logs and
    packed-refs. The main repo's hooks and config stay closed. [] for a folder that is no linked worktree, or when git cannot say."""
    def where(flag):
        ran = subprocess.run(["git", "-C", cwd, "rev-parse", flag], capture_output=True, text=True)
        return (Path(cwd) / ran.stdout.strip()).resolve() if ran.returncode == 0 and ran.stdout.strip() else None
    own, common = where("--absolute-git-dir"), where("--git-common-dir")
    if not own or not common or own == common:
        return []
    return [str(p) for p in (own, common / "objects", common / "refs", common / "logs", common / "packed-refs")]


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
    """The `--settings` JSON a project-only run takes: only OliverCode's hook entries from the owner's settings file, so the gates and guards still run (#911).
    Where this checkout keeps the memory, it also turns auto memory off unless the owner set it on (#1686).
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
    env["GH_TOKEN"] = builder_token(claude_dir()) or "no-builder-token"  # with GH_TOKEN unset, gh reads the owner's token from the keychain
    env["GH_CONFIG_DIR"] = str(claude_dir() / "olivercode-builder-gh")  # never made: the owner's gh folder is unreadable in the fence
    # an empty helper drops the ones configured before it, such as the keychain's
    env.update({"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "",
                "GIT_CONFIG_KEY_1": "credential.helper", "GIT_CONFIG_VALUE_1": "!gh auth git-credential"})
    return env


def run_cli(prompt: str, cwd: str, allowed_tools: str = ALLOWED_TOOLS, max_turns: int = 8, timeout: int = TIMEOUT, session: str = "",
            system: str = "", model: str = "", resume: str = "", schema: dict | None = None, stop: threading.Event | None = None) -> dict:
    """Run `claude -p` once in a directory: {'code', 'text', 'tokens', 'session_id', 'usage', 'cost_usd', 'stop', 'stderr', 'settings', 'structured'}. `resume` continues an earlier Claude Code session.
    `stop` is the CLI's own stop reason: its `terminal_reason` ('max_turns' when the turn cap ended the session), else its result subtype, and '' when it gave none (#877).
    `stderr` is the last STDERR_TAIL characters of what the CLI wrote to stderr.
    The session runs with the project's settings and OliverCode's own hooks, with the owner's ~/.claude settings left out, unless PROJECT_ENV is "0" (#911, #1016); `settings` names which setup ran: 'project' or 'current'. The installed OliverCode hooks run on every tool the call uses, because Claude Code loads them from ~/.claude.
    The call runs inside FENCE with the environment builder_env gives it.
    `schema` is a JSON Schema the reply must fit, and `structured` is the object the CLI returns for it, None when it returns none.
    The call gets a temp folder of its own, and what it started ends with it (#1615).
    `stop` is an event: once set, the session ends as at the timeout and ModelStopped is raised.
    `allowed_tools` is both the tools the session loads (`--tools`) and the ones it may use (`--allowedTools`); an empty value passes neither flag, so the default set loads (#1546)."""
    if not shutil.which("claude"):
        raise ModelError("The claude command is not on PATH. Install Claude Code and sign in with `claude`.")
    project = os.environ.get(PROJECT_ENV) != "0"
    argv = ["claude", "-p", prompt, "--output-format", "json"]
    argv += ["--max-turns", str(max_turns)]
    argv += ["--strict-mcp-config", "--mcp-config", EMPTY_MCP]
    if project:
        argv += ["--setting-sources", "project,local"]
    folder = os.path.realpath(run_scope.make_folder())  # the call's temp folder: without it in the fence, Python's tempfile falls back to the worktree (#2933)
    fence = {**FENCE, "sandbox": {**FENCE["sandbox"], "filesystem": {"allowWrite": [*worktree_writes(cwd), folder]}}}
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
        ran = run_scope.run(argv, folder=folder, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout, env=builder_env(), **({"stop": stop} if stop else {}))
    except subprocess.TimeoutExpired as exc:
        raise ModelTimeout(f"claude -p ran past {timeout} seconds and was stopped.", known) from exc
    if stop and stop.is_set():
        raise ModelStopped("The story was closed or moved, so its session was stopped.")
    out = {"code": ran.returncode, "text": ran.stdout, "tokens": 0, "session_id": "", "stop": "", "stderr": (ran.stderr or "").strip()[-STDERR_TAIL:],
           "usage": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}, "cost_usd": None,
           "settings": "project" if project else "current", "structured": None}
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
