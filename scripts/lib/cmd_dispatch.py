"""What a drain shares about the repo it runs in: its origin slug and the engine refusal."""

from __future__ import annotations

from lib import agent_loop, backlog_setup, local_config


def origin_slug(repo, slug: str) -> str:
    """The repo whose issues are read: a fork inherits upstream's config file, so the origin remote names it (#754, #1012)."""
    origin = backlog_setup.origin_owner_name(repo)
    if origin and f"{origin[0]}/{origin[1]}".lower() != slug.lower():
        return f"{origin[0]}/{origin[1]}"
    return slug


def is_engine(repo) -> bool:
    """True when the runner must refuse `repo`: any OliverCode checkout, unless this machine's settings name an engineBranch (#1278, #1293)."""
    return not local_config.is_maintainer() and agent_loop.is_engine_repo(repo)


ENGINE_REFUSAL = "Refused: this is the OliverCode engine repository. Engine changes are the owner's and land on staging."
