"""`olivercode gap`: the one way every gap OliverCode has with a user's setup reaches them.

A check that fails for lack of OliverCode's support prints `gap_line`'s message: what failed, the
local fix in place, and that `olivercode gap` sends a request to fix it for good. `command_gap`
drafts that request (an issue for the OliverCode repo, scrubbed for anything private, with the `gh`
command that posts it) on an install with no `engineBranch`, or the same gap as a story body for the
board on one that owns it, and posts nothing itself. Once the user says yes and posts the issue,
`--issue` saves a temporary record (`local_config.temporary`) so the daily job (`maintain.check_temporary`)
undoes the local fix once the issue closes as completed, or keeps it if it closes as not planned.
"""

from __future__ import annotations

import re
import shlex

from lib import gitfiles, intake
from lib.cli import take_value
from lib.local_config import OC_ROOT, is_maintainer, save_local, temporary

USAGE = "Usage: olivercode gap WHAT_FAILED --fix LOCAL_FIX --undo UNDO_COMMAND [--issue OWNER/REPO#N]"
ISSUE = re.compile(r"[\w.-]+/[\w.-]+#\d+")


def gap_line(what: str, fix: str) -> str:
    """The one message a check prints when it fails for lack of OliverCode's support for the user's
    setup: what failed, the local fix now in place, and that `olivercode gap` sends a request to fix
    it for good. Names no install mode or role, so it reads the same on every install."""
    return f"{what}. This is a gap in OliverCode. Local fix: {fix}. Run `olivercode gap` to send a request to fix it for good."


def _draft(what: str, fix: str, undo: str) -> tuple[str, str]:
    """(title, body) describing the gap: what failed and the local fix in place with its undo. Each argument is scrubbed by the caller first."""
    title = f"Gap: {what}"[:120]
    body = (f"OliverCode lacks support for this setup.\n\nWhat failed: {what}\n\n"
            f"Local fix now in place: {fix}\nIts undo: {undo}\n")
    return title, body


def command_gap(argv: list[str]) -> int:
    fix, rest = take_value(argv, "--fix")
    undo, rest = take_value(rest, "--undo")
    issue, rest = take_value(rest, "--issue")
    if len(rest) != 1 or fix is None or undo is None or (issue is not None and not ISSUE.fullmatch(issue)):
        print(USAGE)
        return 1
    what = rest[0]
    if issue:
        save_local({"temporary": [*temporary(), {"change": fix, "undo": undo, "until": issue}]})
        print(f"Saved: `{fix}` stays until {issue} closes. The daily job undoes it with `{undo}` "
              f"once {issue} closes as completed, and keeps it if {issue} closes as not planned.")
        return 0
    what, fix, undo = (intake.public_text(v, 300) for v in (what, fix, undo))
    title, body = _draft(what, fix, undo)
    if is_maintainer():
        print(f"Story body for OliverCode's own board (file it with the backlog skill):\n\nTitle: {title}\n\n{body}")
        return 0
    slug = gitfiles.origin_of(OC_ROOT) or "the OliverCode repo"
    print(f"Drafted issue for {slug}, naming no private repo, path or person. Posting nothing itself:\n\n"
          f"Title: {title}\n\n{body}\n"
          f"Run this to send it:\ngh issue create --repo {shlex.quote(slug)} --title {shlex.quote(title)} --body-file - <<'EOF'\n{body}EOF\n\n"
          f"Once it is posted, run `olivercode gap {shlex.quote(what)} --fix {shlex.quote(fix)} --undo {shlex.quote(undo)} --issue {shlex.quote(slug + '#N')}` "
          "with its number, so the daily job undoes the local fix once it closes as completed, or keeps it "
          "if it closes as not planned.")
    return 0
