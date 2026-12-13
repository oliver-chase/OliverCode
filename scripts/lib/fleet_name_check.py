"""The fleet names and the pattern that finds them, which the engine-only gate (lib.engine_only) refuses a tracked file for.

The owner's other repo names are the git checkouts directly under repoRoot and the names in `privateRepos` in
olivercode.local.json, both private to the machine. A tracked line that names one of them leaks the operator's
other projects into the public repo.
A machine with no other checkout and no private repo, such as a fork's, has no names to find and passes.
A linked worktree holds no local config, so it reads its main checkout's file as data and runs no code from that checkout (#1586).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from lib import repo_state
from lib.local_config import LOCAL_FILE, OC_ROOT, private_repos

# The framework's own name is in every path and every doc, so it is never a fleet name to find.
OWN_NAMES = frozenset({"olivercode"})


def _sources(root: Path) -> tuple[Path, dict]:
    """(repoRoot, private repos) for the checkout at `root`. OLIVERCODE_LOCAL_CONFIG or the checkout's own file wins over a main checkout's."""
    own = "OLIVERCODE_LOCAL_CONFIG" in os.environ or (root / LOCAL_FILE.name).is_file()
    main = None if own else repo_state.main_checkout(root)
    if main is None:
        return repo_state.config().root, private_repos()
    file = main / LOCAL_FILE.name
    try:
        local = json.loads(file.read_text(encoding="utf-8")) if file.is_file() else {}
        repo_root = Path(local["repoRoot"]).expanduser() if local.get("repoRoot") else main.parent
        return repo_root, local.get("privateRepos", {})
    except (OSError, ValueError, TypeError, AttributeError):  # AttributeError: not a JSON object
        raise SystemExit(f"fleet_name_check: {file} is unreadable or its repoRoot is not a path: "
                         "fix or delete it") from None


def fleet_names(root: Path = OC_ROOT) -> list[str]:
    """The lowercased names of the git checkouts directly under repoRoot and of the private repos, longest first."""
    repo_root, private = _sources(root)
    found = {d.name.lower() for d in repo_state.checkouts(repo_root) if d.parent == repo_root and (d / ".git").is_dir()}  # a linked worktree's .git is a file; no repoRoot folder yields none
    names = found | {name.lower() for name in private}
    return sorted(names - OWN_NAMES, key=lambda n: (-len(n), n))


def name_pattern(names: list[str]) -> re.Pattern:
    """Matches a fleet name only in owner/name form (a bare word is ordinary text), as the fleet-name gates count it (#1864)."""
    alternatives = "|".join(re.escape(n) for n in names)
    # owner/name standing alone, or after a host (github.com/owner/name/issues/3), where a deeper path still names the repo.
    # A bare path such as docs/site/index.md or lib/site.py has no host, so it never matches; only a .git suffix may follow the name.
    return re.compile(r"(?<![A-Za-z0-9._-])[A-Za-z0-9][A-Za-z0-9._-]*/(?:" + alternatives + r")(?:\.git(?![A-Za-z0-9]))?(?![A-Za-z0-9_/-]|\.[A-Za-z0-9])"
                      r"|[A-Za-z0-9-]\.[A-Za-z]{2,}[/:][A-Za-z0-9][A-Za-z0-9._-]*/(?:" + alternatives + r")(?![A-Za-z0-9_-])",
                      re.IGNORECASE)

