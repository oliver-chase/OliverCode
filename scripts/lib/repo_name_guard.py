"""A repo's issues, comments and commit messages never name the owner's other repos.

The names come from the checkouts under repoRoot and privateRepos through fleet_name_check.fleet_names, which reads the main checkout's
config file when this is a linked worktree, so no repo name is ever written
in a tracked file. This module refuses a text that names one (a commit message, a story body, a comment) and
lists the existing issues and comments that already do. It edits nothing on GitHub.

Usage: python3 -m lib.repo_name_guard --text-file FILE [--repo OWNER/NAME]
           (exit 1 and the lines to reword when FILE names another repo; --repo spares its own name)
       python3 -m lib.repo_name_guard --scan-issues [--repo OWNER/NAME]   (prints the numbers that name a repo)
A machine with no other checkout and no private repo has no names, so it passes.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from lib import cli  # noqa: E402

if __name__ == "__main__":
    cli.use_newer_python(["-m", "lib.repo_name_guard", *sys.argv[1:]], required=True)  # before the imports below, which fail on an old Python

from lib import gh_budget, gitfiles, outsiders, repo_state  # noqa: E402, F401 -- outsiders sets the path
from lib.fleet_name_check import fleet_names  # noqa: E402


def own_repo(config: dict) -> str:
    """OWNER/NAME of the config's own repo."""
    return f"{config['repoOwner']}/{config['repoName']}"


def others(repo: str) -> list[str]:
    """The names `repo` (OWNER/NAME) may not write: the fleet's and OliverCode's, but its own."""
    own = repo.rsplit("/", 1)[-1].lower()
    return sorted({*fleet_names(ROOT), "olivercode"} - {own}, key=lambda n: (-len(n), n))


def _pattern(names: list[str]) -> re.Pattern:
    alt = "|".join(re.escape(n) for n in names)
    # a dot folder in a path (`.olivercode/policy.json`) is a repo's own settings folder, no mention
    return re.compile(rf"(?<![A-Za-z0-9])(?:(?<!\.)|(?!(?:{alt})/))({alt})(?![A-Za-z0-9])", re.IGNORECASE)


def hits(text: str, names: list[str] | None = None, root: Path = ROOT) -> list[tuple[int, str]]:
    """(line number, matched name) for each line of `text` that names a fleet repo."""
    names = fleet_names(root) if names is None else names
    if not names:
        return []
    pattern = _pattern(names)
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        match = pattern.search(line)
        if match:
            found.append((number, match.group(1).lower()))
    return found


def scrub_count(text: str, names: list[str]) -> tuple[str, int]:
    """(`text` with each name in `names` replaced by "another repo", the number replaced), so a caller that needs
    the count (a close reporting how many it fixed) and a caller that needs only the text (#2554) share one substitution."""
    if not names:
        return text, 0
    return _pattern(names).subn("another repo", text)


def scrub(text: str, names: list[str]) -> str:
    """`text` with each name in `names` replaced by "another repo", so a reviewer's reply that names one is still acted on (#2554)."""
    return scrub_count(text, names)[0]


def refusal(text: str, names: list[str] | None = None, root: Path | str | None = None) -> str:
    """The refusal text for `text`, or "" when it names no other repo. The message never prints the name it found.
    A path tracked in `root` is real, so it is set aside before the names are matched."""
    if root and names:
        pattern = _pattern(names)
        for path in sorted(gitfiles.tracked_files(Path(root)), key=len, reverse=True):
            if pattern.search(path):
                text = text.replace(path, "")
    found = hits(text, names)
    if not found:
        return ""
    lines = ", ".join(str(n) for n, _ in found[:10])
    return (f"this text names another repo on line {lines}. OliverCode issues, comments and commits "
            f'write "another repo" instead. Reword those lines and try again.')


def _gh_pages(path: str, params: list[str]) -> list[dict] | None:
    done = gh_budget.run(["api", "-X", "GET", path, *params, "-f", "per_page=100", "--paginate", "--slurp"],
              refuse=True)
    if done.returncode:
        return None
    try:
        pages = json.loads(done.stdout or "[]")
    except ValueError:
        return None
    return [r for page in pages for r in (page if isinstance(page, list) else [page]) if isinstance(r, dict)]


def scan_issues(repo: str, names: list[str], fetch=_gh_pages) -> tuple[list[int], str]:
    """(sorted issue numbers whose title, body or comment names a fleet repo, error text). Reads over REST only."""
    issues = fetch(f"repos/{repo}/issues", ["-f", "state=all"])
    comments = fetch(f"repos/{repo}/issues/comments", [])
    if issues is None or comments is None:
        return [], f"GitHub could not be read for {repo}"
    numbers = set()
    for row in issues:
        if "pull_request" not in row and hits(f"{row.get('title') or ''}\n{row.get('body') or ''}", names):
            numbers.add(row["number"])
    for row in comments:
        tail = str(row.get("issue_url") or "").rsplit("/", 1)[-1]
        if tail.isdigit() and hits(row.get("body") or "", names):
            numbers.add(int(tail))
    return sorted(numbers), ""


def main(argv=None, out=sys.stdout, err=sys.stderr, fetch=_gh_pages, names: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Keep other repo names out of OliverCode's text.")
    p.add_argument("--text-file", help="a commit message, story body or comment to check")
    p.add_argument("--scan-issues", action="store_true", help="list the issue numbers that already name a repo")
    p.add_argument("--repo", default="",
                   help="OWNER/NAME; --scan-issues defaults to this checkout's origin")
    args = p.parse_args(argv)
    given, names = names, fleet_names(ROOT) if names is None else names
    if args.text_file:
        try:
            text = Path(args.text_file).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"repo_name_guard: cannot read {args.text_file}: {exc}", file=err)
            return 2
        reason = refusal(text, others(args.repo) if args.repo and given is None else names)
        if reason:
            print(f"repo_name_guard: {reason}", file=err)
        return 1 if reason else 0
    if args.scan_issues:
        repo = args.repo or repo_state.origin(ROOT)
        if not repo:
            print("repo_name_guard: this checkout has no GitHub origin, so pass --repo OWNER/NAME.", file=err)
            return 2
        if not names:
            print("No registry names to look for, so no issue can be listed.", file=out)
            return 0
        numbers, error = scan_issues(repo, names, fetch)
        if error:
            print(f"repo_name_guard: {error}", file=err)
            return 2
        for number in numbers:
            print(number, file=out)
        print(f"{len(numbers)} issue(s) in {repo} name another repo. Reword them by hand.", file=err)
        return 1 if numbers else 0
    p.error("pass --text-file FILE or --scan-issues")


if __name__ == "__main__":
    sys.exit(main())
