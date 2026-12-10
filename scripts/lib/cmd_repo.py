"""Launcher commands on repos: discover, bootstrap, place, clean, worktree, policy and gh-limit."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from collections import Counter
from pathlib import Path

from lib.cli import require_dir
from lib import gitfiles, repo_gates, repo_state
from lib.local_config import claude_dir as _claude_dir


def _report_rules(claude_dir: Path, oc_root: Path) -> None:
    """The CLAUDE.md line: a link into this checkout, a link elsewhere, a real file, or absent."""
    rules = claude_dir / "CLAUDE.md"
    if rules.is_symlink():
        target = rules.resolve()
        owner = "OliverCode" if Path(target).is_relative_to(oc_root) else f"elsewhere -> {target}"
        print(f"  CLAUDE.md   symlink ({owner})")
    elif rules.is_file():
        print("  ~/.claude/CLAUDE.md is a real file, and `install` backs it up and keeps it.")
    else:
        print("  CLAUDE.md   absent")


def _sort_skills(skills_dir: Path, oc_root: Path) -> tuple[list, list, list, list]:
    """Sort each skill: linked into this checkout, linked elsewhere, a real directory or broken."""
    ours, foreign, real, broken = [], [], [], []
    for entry in sorted(skills_dir.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.is_symlink():
            if not entry.exists():
                broken.append(entry.name)
            elif entry.resolve().is_relative_to(oc_root):
                ours.append(entry.name)
            else:
                foreign.append((entry.name, entry.resolve()))
        elif entry.is_dir():
            real.append(entry.name)
    return ours, foreign, real, broken


def _report_claude_dir(oc_root: Path) -> None:
    """Print an inventory of ~/.claude: links into this checkout, links elsewhere, real
    directories holding untracked content and broken links."""
    claude_dir = _claude_dir()
    print("\n~/.claude inventory")
    print("-" * 40)
    if not claude_dir.is_dir():
        print("  ~/.claude is not present, and `olivercode install` creates it.")
        return

    _report_rules(claude_dir, oc_root)
    skills_dir = claude_dir / "skills"
    if not skills_dir.is_dir():
        print("  skills/     absent")
        return

    ours, foreign, real, broken = _sort_skills(skills_dir, oc_root)
    print(f"  skills/     {len(ours)} linked to this checkout, {len(foreign)} linked elsewhere, "
          f"{len(real)} real dirs, {len(broken)} broken")
    if foreign:
        print("\n  These skills link outside this checkout. That is fine when deliberate, since personal and business")
        print("  skills belong in your own area per docs/RULES.md:")
        for name, target in foreign:
            print(f"    {name} -> {target}")
    if real:
        print("\n  Real directories, untracked by any repo. `install` does NOT touch these.")
        print("  Vendor skills are the usual reason; anything else is content with no backup:")
        for name in real:
            print(f"    {name}")
    if broken:
        print("\n  These links are broken, because the target moved or was deleted, and `olivercode health` fails on them:")
        for name in broken:
            print(f"    {name}")


_NOISE = {"node_modules", ".next", "vendor", "worktrees", "_worktrees", "_worktrees.noindex"}


def _git_entries(root: Path):
    """Every `.git` file or folder under root, never descending into vendored or nested-checkout noise or into a `.git` folder."""
    if _NOISE & set(root.parts):
        return
    for here, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _NOISE]
        if ".git" in dirs:
            dirs.remove(".git")
            yield Path(here) / ".git"
        if ".git" in files:
            yield Path(here) / ".git"


def command_discover(oc_root: Path, roots: list[Path]) -> int:
    """Find git repos under the given roots and report which agent-rules files and hooks each has. It changes no repo."""
    print("OliverCode discover reads your repos and changes nothing.")
    print("=" * 40)
    found: list[tuple[str, Path, str, str]] = []
    for root in roots:
        for git_dir in sorted(_git_entries(root)):
            repo = git_dir.parent
            if git_dir.is_file():
                continue  # a linked worktree points back to its repo through a .git file
            if repo.resolve() == oc_root.resolve():
                continue  # the framework repo governs the fleet; it is not part of it
            if repo_state.skipped(repo.name, repo):
                continue
            rules = next((n for n in ("CLAUDE.md", "AGENTS.md", ".cursorrules") if (repo / n).is_file()), "none")
            hooks = subprocess.run(
                ["git", "-C", str(repo), "config", "--get", "core.hooksPath"],
                capture_output=True, text=True,
            ).stdout.strip() or "unset"
            found.append((repo.name, repo, rules, hooks))

    if not found:
        print("  No git repositories found under: " + ", ".join(str(r) for r in roots))
        return 1

    width = max(len(n) for n, _, _, _ in found)
    for name, repo, rules, hooks in found:
        flag = "" if hooks != "unset" else "   <- ungoverned: git runs no hooks here"
        print(f"  {name:<{width}}  rules={rules:<12} hooksPath={hooks}{flag}")

    print(f"\n{len(found)} repo(s). Rules files named anything other than CLAUDE.md do not")
    print("auto-load in Claude Code, so merge them into CLAUDE.md (docs/SETUP.md Step 4).")

    _report_claude_dir(oc_root)
    return 0


def repo_visibility(slug: tuple[str, str] | None) -> tuple[str, str]:
    """The repo's GitHub visibility as ("public" | "private", reason). Anything unreadable is public, the stricter variant, which runs the PII gate."""
    if not slug:
        return "public", "the repo has no origin remote"
    try:
        done = subprocess.run(["gh", "api", f"repos/{slug[0]}/{slug[1]}", "--jq", ".visibility"],
                              capture_output=True, text=True, timeout=30)
        if done.returncode == 0 and done.stdout.strip():
            return ("public" if done.stdout.strip() == "public" else "private"), ""
    except (OSError, subprocess.SubprocessError):
        pass
    return "public", "gh could not read the repo's visibility"


def _report_protections(slug: tuple[str, str] | None, visibility: str, unread: str) -> None:
    """A public repo's comment limit and privacy advice. It only reads: the adoption skill asks before it sets a limit."""
    if unread:
        print(f"\nPublic repo protections were not checked, because {unread}.")
        return
    if visibility != "public":
        return
    from lib import outsiders
    limit = outsiders.comment_limit("/".join(slug))
    if limit is None:
        line = "was not checked, because GitHub is held or the read failed."
    elif not limit:
        line = "none is set."
    else:
        ends = limit.get("expires_at")
        line = f"{limit.get('limit')}, " + (f"ends on {ends[:10]}." if ends else "with no end date reported.")
    print("\nPublic repo protections")
    print(f"  Comment limit: {line}")
    print("  Commits, author addresses, issues and comments are visible to anyone.")
    print("  Commit with your GitHub noreply address, and keep secrets and personal data out.")


def _outside(root: Path, rel: str) -> str:
    """The line for a path a link takes out of the repo, where nothing is written, or ""."""
    if (root / rel).resolve().is_relative_to(root.resolve()):
        return ""
    return f"{root / rel} leads outside the repo through a link, so nothing is written there"


def hand_changes(root: Path, incoming: dict[str, bytes]) -> list[str]:
    """One line for each path in INCOMING that must not be written: one that leads outside the repo, or one that differs from its incoming
    bytes and is a link or holds uncommitted work, an ignored file included. A deleted file is neither."""
    lines = []
    for rel, new in incoming.items():
        path, why = root / rel, _outside(root, rel)
        if not why and path.is_file() and path.read_bytes() != new:
            status = gitfiles.run(root, "status", "--porcelain", "--ignored", "--untracked-files=all", "--", rel)
            if path.is_symlink() or status.returncode or status.stdout:
                discard = ("delete the link" if path.is_symlink()  # a checkout restores a committed link as it was
                           else f'run `git -C "{root}" checkout HEAD -- {rel}`, or delete an untracked file')
                why = (f"{path} differs from the incoming copy and is a link or holds uncommitted work, so it is left unchanged. To keep the edit, "
                       f"leave the file as it is. To discard it, {discard}, then run the command again")
        if why:
            lines.append(why)
    return lines


def wanted(root: Path, entry: dict) -> bool:
    """False when the manifest entry has a `requires` list and the repo holds none of its paths, so the file would read nothing there."""
    return not entry.get("requires") or any((root / rel).exists() for rel in entry["requires"])


def _hand_made(root: Path, rel: str, new: bytes, shipped) -> str:
    """Why bootstrap leaves the strict file at REL, or "": hand_changes names it, or it differs from NEW and SHIPPED finds no version of it."""
    line = "".join(hand_changes(root, {rel: new}))
    path = root / rel
    if not line and path.is_file() and path.read_bytes() != new and not shipped(path):
        line = f"{path} matches no shipped version, so it is left unchanged. To take the current copy, delete it and run the command again"
    return line


def _make_dirs(target: Path, manifest: dict, dry_run: bool) -> None:
    """Make each required directory the repo lacks, unless a link would take it outside the repo."""
    made_dirs = []
    for rel in manifest.get("requiredDirectories", []):
        d = target / rel
        if not d.is_dir() and not _outside(target, rel):
            made_dirs.append(rel)
            if not dry_run:
                d.mkdir(parents=True, exist_ok=True)
    if made_dirs:
        print(f"  directories: {', '.join(made_dirs)}")


def _hook_losses(target: Path, oc_root: Path, templates_dir: Path, manifest: dict,
                 visibility: str) -> list[str]:
    """Print and return each reason no hook file is written, including a strict hook a hand
    change keeps."""
    strict_hooks = tuple(Path(e["target"]).name for e in manifest.get("templatedFiles", [])
                         if e["target"].startswith(".githooks/") and e.get("mode") == "strict")
    losses = repo_gates.hook_losses(target, templates_dir, visibility != "public", strict_hooks)
    live = repo_gates.live_hook(visibility != "public")
    for name in strict_hooks:
        src = templates_dir / (live if name == "pre-commit" else name)
        path = target / ".githooks" / name
        if src.is_file() and not any(loss.endswith(f"delete {path}") for loss in losses):  # each file is named once
            line = _hand_made(target, f".githooks/{name}", src.read_bytes(), lambda copy: repo_gates.shipped_hook(oc_root, copy))
            losses += [line] if line else []
    for loss in losses:
        print(f"  [KEPT] {loss}")
    if losses:
        print("  [KEPT] no hook file is written. docs/GATES.md (\"Kept hooks\") says how to keep a check.")
    return losses


def _drop_unwanted(target: Path, entry: dict, dry_run: bool) -> str:
    """Remove the copy of an entry whose `requires` paths the repo lacks, unless a hand change
    keeps it. Returns "removed" or ""."""
    dst_rel = entry["target"]
    dst = target / dst_rel
    if not (dst.is_file() or dst.is_symlink()):
        return ""
    if kept_line := hand_changes(target, {dst_rel: b""}):
        print(f"  [KEPT] {kept_line[0]}")
        return ""
    print(f"  [REMOVED  ] {dst_rel}   (the repo holds none of: {', '.join(entry['requires'])})")
    if not dry_run:
        dst.unlink()
    return "removed"


def _stamp_entry(target: Path, oc_root: Path, entry: dict, visibility: str, losses: list[str],
                 command: list[str], dry_run: bool) -> str:
    """Write one manifest entry and print its line. Returns its outcome, or "" when not counted."""
    if not wanted(target, entry):
        return _drop_unwanted(target, entry, dry_run)
    src, dst_rel, mode = oc_root / entry["source"], entry["target"], entry.get("mode", "presence")
    if dst_rel == ".githooks/pre-commit" and visibility != "public":
        src = src.with_name("pre-commit-private")
    if losses and dst_rel.startswith(".githooks/"):
        return ""
    if not src.is_file():
        return "missing"
    if command[:1] == ["npm"] and dst_rel == "scripts/validate.sh":
        print(f"  [SKIP] {dst_rel} is not written, because `{' '.join(command)}` already "
              "validates this repo")
        return ""
    # the one placeholder the template ships
    data = src.read_bytes().replace(b"<Repo>", target.name.encode())
    if command[:1] == ["npm"] and dst_rel == "CLAUDE.md":
        data = data.replace(b"bash scripts/validate.sh", " ".join(command).encode())
    left = _outside(target, dst_rel)
    # the hooks were compared above
    if not left and mode == "strict" and not dst_rel.startswith(".githooks/"):
        left = _hand_made(target, dst_rel, data,
                          lambda copy: gitfiles.shipped(oc_root, entry["source"], copy))
    if left:
        print(f"  [KEPT] {left}")
        return ""
    dst = target / dst_rel
    exists = dst.exists()
    if exists and mode == "presence":
        return "kept"
    action = "OVERWRITE" if exists else "NEW"
    print(f"  [{action:<9}] {dst_rel}" + (f"   ({mode})" if exists else ""))
    if not dry_run:
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
        if src.suffix == ".sh" or dst_rel.startswith(".githooks/"):
            dst.chmod(0o755)
    return "overwritten" if exists else "new"


def _stamp_templates(target: Path, oc_root: Path, manifest: dict, visibility: str,
                     losses: list[str], command: list[str], dry_run: bool
                     ) -> tuple[Counter, list[str]]:
    """Stamp each templated entry. Returns the count per outcome and the missing sources."""
    outcomes, missing_src = Counter(), []
    for entry in manifest.get("templatedFiles", []):
        outcome = _stamp_entry(target, oc_root, entry, visibility, losses, command, dry_run)
        if outcome == "missing":
            missing_src.append(entry["source"])
        outcomes[outcome] += 1
    return outcomes, missing_src


def _stamp_policy(target: Path, dry_run: bool) -> str:
    """Write the default permission policy when the repo has none. Returns "new" when it is
    written or would be."""
    from lib import policy
    if (target / policy.POLICY_FILE).exists():
        return ""
    if left := _outside(target, policy.POLICY_FILE):
        print(f"  [KEPT] {left}")
        return ""
    print(f"  [NEW      ] {policy.POLICY_FILE}")
    if not dry_run:
        policy.write_default(target)
    return "new"


def _summary(target: Path, command: list[str], outcomes: Counter, missing_src: list[str],
             dry_run: bool, losses: list[str], target_origin) -> None:
    """Print the counts, the missing sources and the steps a run that writes leaves to the owner."""
    print(f"\n  {outcomes['new']} new, {outcomes['overwritten']} overwritten (strict), "
          f"{outcomes['kept']} kept (presence, already present), {outcomes['removed']} removed")
    for rel in missing_src:
        print(f"  [FAIL] template source missing from this checkout: {rel}")
    if dry_run:
        print("\nRe-run without --dry-run to apply.")
        return
    print("\nNext: run `olivercode sync-hooks`, which installs the hooks and sets core.hooksPath.")
    run, claude = " ".join(command or ["bash", "scripts/validate.sh"]), target / "CLAUDE.md"
    # as health reads it
    text = claude.read_text(encoding="utf-8", errors="ignore") if claude.is_file() else None
    if text is not None and run.removeprefix("bash ") not in text:
        print(f"Add this line to {claude}: Run `{run}` before every commit.")
    # the commit line names the copied files' story and the test gate's "No test:" reason
    if outcomes["new"] or outcomes["overwritten"]:
        print("Commit the files above: git add <those files> && git commit -m "
              "\"Adopt OliverCode's templates (#N)\" "
              "-m \"No test: files copied by olivercode bootstrap\", with N the story you cite.")
    print("Set up the repo's board with "
          f"`olivercode backlog-setup {shlex.quote(str(target))} --apply`.")
    if not target_origin and not losses:
        print("The hooks written now are the public set, because the repo has no origin remote. "
              "For a private repo, add its origin, "
              f"delete {target / '.githooks' / 'pre-commit'}, then run "
              f"`olivercode bootstrap {shlex.quote(str(target))}` again.")


def command_bootstrap(oc_root: Path, target: Path, dry_run: bool) -> int:
    """Stamp the project template into a repo, per shared/project-bootstrap-manifest.json.

    The manifest lists the templated files and the required directories, so a new repo starts
    compliant on day one. `strict` files are overwritten unless hand_changes names them or they
    match no shipped version; `presence` files are only created when missing. scripts/validate.sh
    is skipped where an npm script already validates the repo. An entry whose `requires` paths the
    repo lacks is not written, and its copy is removed unless hand_changes names it. Nothing is
    written through a link that leaves the repo.
    """
    manifest_path = oc_root / "shared" / "project-bootstrap-manifest.json"
    if not manifest_path.is_file():
        print(f"  [FAIL] manifest not found: {manifest_path}")
        return 1
    manifest = json.loads(manifest_path.read_text())
    templates_dir = repo_gates.hook_templates(oc_root)  # the manifest copies the built hooks
    if not (target / ".git").exists():
        print(f"  [FAIL] {target} is not a git repository.")
        print("         Run `git init` there first, because the hooks need a real .git.")
        return 1

    print("OliverCode bootstrap is a dry run and writes nothing." if dry_run
          else f"OliverCode bootstrap is stamping into {target}.")
    print("=" * 40)
    _make_dirs(target, manifest, dry_run)

    from lib.backlog_setup import origin_owner_name
    target_origin = origin_owner_name(target)
    visibility, why = repo_visibility(target_origin)
    if why: print(f"  The public pre-commit variant applies, because {why}.")

    losses = _hook_losses(target, oc_root, templates_dir, manifest, visibility)
    from lib import agent_loop
    command = agent_loop.validation_command(target) or []  # read before any write
    outcomes, missing_src = _stamp_templates(target, oc_root, manifest, visibility, losses,
                                             command, dry_run)
    outcomes[_stamp_policy(target, dry_run)] += 1
    _summary(target, command, outcomes, missing_src, dry_run, losses, target_origin)
    _report_protections(target_origin, visibility, why)
    return 1 if missing_src else 0


def command_place() -> int:
    """`olivercode place`: every repo, worktree and backup is under repoRoot or a named exception."""
    from lib import placement
    cfg = placement.config()
    print(f"OliverCode placement (repoRoot {cfg.root})")
    print("=" * 40)
    found = placement.findings(cfg)
    for f in found:
        print(f"  [FAIL] {f.kind} out of place: {f.path}. {f.fix}")
    if not found:
        print("  [OK] every repo, worktree and backup is under repoRoot")
    return 1 if found else 0


def rebuild_stale_hooks(apply: bool) -> list[str]:
    """Rebuild the hooks of each clean, unmerged worktree whose hooks predate the landing branch:
    rebase it onto that branch, then build its hooks again. A merged worktree is retired by `clean`
    itself, and a dirty one is kept. A rebase that conflicts is aborted and named."""
    from lib import agent_loop, cmd_land, health_standards, placement
    lines = []
    for wt in placement.worktrees():
        base = f"origin/{agent_loop.default_branch(wt.path)}"
        if wt.dirty or wt.merged or not health_standards.stale_hook(wt.path, base):
            continue
        if not apply:
            lines.append(f"REBUILD {wt.path} (its hooks predate {base}; run with --apply to rebase "
                         f"it onto {base} and rebuild them)")
            continue
        rebased = subprocess.run(["git", "-C", str(wt.path), "rebase", base], capture_output=True, text=True)
        if rebased.returncode:
            subprocess.run(["git", "-C", str(wt.path), "rebase", "--abort"], capture_output=True)
            lines.append(f"FAILED {wt.path}: the rebase onto {base} conflicts, so rebase it by hand")
            continue
        problems = cmd_land.prepare_worktree(wt.path)
        lines.append(f"FAILED {wt.path}: {problems[0]}" if problems else f"REBUILT {wt.path} (rebased onto {base}, hooks built)")
    return lines


ABANDONED_DAYS = 3  # a story worktree idle this long, or closed, is backed up at run end


def back_up_abandoned(apply: bool) -> list[str]:
    """Back up each dirty or unmerged story worktree that no run lock holds and is closed or idle.
    Without apply, say what would be saved. A worktree a builder used lately stays (held_reason)."""
    from lib import open_issues, placement, repo_state, run_lock
    lines, open_by_repo = [], {}
    for wt in placement.worktrees():
        story = placement.STORY_BRANCH.fullmatch(wt.branch or "")
        if not story or wt.dirty is None or not (wt.dirty or not wt.merged):
            continue
        if placement._runs_olivercode(wt.path) or placement.held_reason(wt):
            continue
        n, slug = story.group(1), repo_state.origin(wt.common, timeout=30)
        if slug and int(n) in run_lock.active(slug).get("building", []):  # the lock records ints
            continue
        if slug not in open_by_repo:
            rows = open_issues.fetch(slug) if slug else None
            open_by_repo[slug] = None if rows is None else {str(r["number"]) for r in rows}
        closed = open_by_repo[slug] is not None and n not in open_by_repo[slug]
        if closed or time.time() - placement._last_touched(wt) >= ABANDONED_DAYS * 86400:
            lines.append(_back_up(wt, n) if apply else
                         f"SAVE   {wt.path} (story #{n} closed or idle; run with --apply)")
    return lines


def _back_up(wt, n: str) -> str:
    """Commit the worktree's work to backup/<name>, push it and remove the worktree.
    A failure keeps the worktree and queues a line saying why; a success queues the branch."""
    from lib import cmd_owner, placement
    name, branch = wt.path.name, f"backup/{wt.path.name}"

    def stays(why: str) -> str:
        cmd_owner.add("clean", f"{wt.path} stays: {why}. Save or discard its work by hand.",
                      key=f"backup:{name}")
        return f"FAILED {wt.path}: {why}"

    steps = [["switch", "-c", branch]]
    if wt.dirty:
        steps += [["add", "-A"],
                  ["commit", "-q", "--no-verify", "-m", f"Back up uncommitted work of story #{n}"]]
    for args in steps + [["push", "-q", "origin", branch]]:
        done = gitfiles.run(wt.path, *args, timeout=120)
        if done.returncode:
            return stays(f"its work could not be pushed to {branch} ({done.stderr.strip()[:60]})")
    if placement.uncommitted(wt.path) is not False:  # ignored .env files would be lost
        return stays("it holds local files git ignores, which were not backed up")
    done = gitfiles.run(wt.common, "worktree", "remove", str(wt.path), timeout=60)
    if done.returncode:
        why = done.stderr.strip()[:60]
        return stays(f"{branch} is pushed, but removing the worktree failed ({why})")
    cmd_owner.add("clean", f"{branch} on origin holds the work of story #{n} from {wt.path}, "
                  "which was abandoned and removed: finish it or discard it.", key=f"backup:{name}")
    return f"BACKED UP {wt.path} to {branch}, and removed it"


def command_clean(apply: bool) -> int:
    """`olivercode clean [--apply]`: remove merged clean worktrees, rebuild stale hooks,
    back up abandoned story worktrees and say why the rest stay."""
    from lib import placement
    lines = placement.clean(apply=apply) + rebuild_stale_hooks(apply) + back_up_abandoned(apply)
    print("\n".join(lines) if lines else "No linked worktrees found.")
    return 1 if any(line.startswith("FAILED") for line in lines) else 0


def command_worktree(argv: list[str]) -> int:
    """`olivercode worktree add N` makes story N's worktree ready to commit, `fix [PATH]` repairs one made by hand."""
    from lib import cmd_land, placement
    usage = "Usage: olivercode worktree add N | olivercode worktree fix [PATH]"
    if len(argv) == 2 and argv[0] == "add" and argv[1].isdigit():
        repo = cmd_land._main_checkout(Path.cwd())
        if repo is None:
            print("Error: this folder is not in a git repo, so no worktree is made.")
            return 1
        wt = placement.config().worktrees / f"{repo.name}-{argv[1]}"
        problems = cmd_land.add_worktree(repo, wt, argv[1])
    elif argv[:1] == ["fix"] and len(argv) <= 2:
        wt = Path(argv[1] if len(argv) > 1 else ".").expanduser().resolve()
        problems = cmd_land.prepare_worktree(wt) if placement.is_worktree(wt) else [f"{wt} is not a linked worktree"]
    else:
        print(usage)
        return 1
    print("\n".join(f"Error: {p}" for p in problems) if problems else f"{wt} is ready: hooks set and built, virtualenv linked. Commit there.")
    return 1 if problems else 0


def command_policy(argv: list[str]) -> int:
    """`olivercode policy init [DIR]`: write the default permission policy into a repo."""
    from lib import policy
    if not argv or argv[0] != "init" or len(argv) > 2:
        print("Usage: olivercode policy init [DIR]")
        return 1
    target = Path(argv[1] if len(argv) > 1 else ".").expanduser().resolve()
    if not require_dir(target):
        return 1
    if (target / policy.POLICY_FILE).exists():
        print(f"{target / policy.POLICY_FILE} already exists; left as it is.")
        return 0
    print(f"Wrote {policy.write_default(target)}")
    return 0


def command_gh_limit(argv: list[str]) -> int:
    """`olivercode gh-limit [clear|report|replay|--schedule|--unschedule|queue -- gh ...]`: the shared GitHub rate-limit hold and what each session spent."""
    from lib import cmd_ghreplay, gh_budget, gh_cost
    if argv == ["clear"]:
        gh_budget.clear()
        print("GitHub hold cleared.")
        return 0
    if argv == ["report"]:
        print(gh_cost.report())
        return 0
    if argv[:3] == ["queue", "--", "gh"]:
        print(f"Queued. {gh_budget.enqueue(argv[2:])} gh command(s) wait for the GraphQL reset.")
        return 0
    if argv == ["replay"]:
        report = cmd_ghreplay.run()
        if report:  # an idle run prints nothing, so the launchd log holds only the runs that did work
            print(report)
        return 0
    if argv in (["--schedule"], ["--unschedule"]):
        return cmd_ghreplay.schedule(argv == ["--schedule"])
    if argv:
        print("Usage: olivercode gh-limit [clear|report|replay|--schedule|--unschedule|queue -- gh ...]")
        return 1
    why = gh_budget.refusal()
    print(why or "No GitHub rate-limit hold is on.")
    return 1 if why else 0
