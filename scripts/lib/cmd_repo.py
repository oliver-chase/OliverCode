"""Launcher commands on repos: discover, bootstrap, place, clean, worktree, policy and gh-limit."""

from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

from lib.cli import require_dir
from lib import gitfiles, local_config, repo_gates, repo_state
from lib.local_config import claude_dir as _claude_dir


def _report_claude_dir(oc_root: Path) -> None:
    """Print an inventory of ~/.claude: links into this checkout, links elsewhere, real directories holding untracked content and broken links."""
    claude_dir = _claude_dir()
    print("\n~/.claude inventory")
    print("-" * 40)
    if not claude_dir.is_dir():
        print("  ~/.claude is not present, and `olivercode install` creates it.")
        return

    rules = claude_dir / "CLAUDE.md"
    if rules.is_symlink():
        target = rules.resolve()
        owner = "OliverCode" if Path(target).is_relative_to(oc_root) else f"elsewhere -> {target}"
        print(f"  CLAUDE.md   symlink ({owner})")
    elif rules.is_file():
        print("  ~/.claude/CLAUDE.md is a real file, and `install` backs it up and keeps it.")
    else:
        print("  CLAUDE.md   absent")

    skills_dir = claude_dir / "skills"
    if not skills_dir.is_dir():
        print("  skills/     absent")
        return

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
            hooks = gitfiles.out(repo, "config", "--get", "core.hooksPath").strip() or "unset"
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


def _ask(prompt: str, default: bool) -> bool:
    """The owner's y/n answer to PROMPT, DEFAULT with no terminal to ask on or on a bare Enter. The bracket
    shows the default, so a saved answer is shown and an Enter keeps it."""
    if not sys.stdin.isatty():
        return default
    answer = input(f"{prompt} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    return default if not answer else answer in ("y", "yes")


def _ask_include(name: str, default: bool) -> bool:
    return _ask(f"  Include {name}?", default)


def _ask_repair(default: bool) -> bool:
    return _ask("Bring every included repo to a working state when it needs repair?", default)


def command_repos(oc_root: Path) -> int:
    """`olivercode repos`: choose, once, which repos under repoRoot this machine governs.

    Each repo GitHub reports archived is excluded with no question, since every fleet command already
    refuses to touch it. A repo whose archived state cannot be read right now (GitHub held or offline)
    is left out of both lists, to be asked about on the next run, never guessed at. Every other repo is
    asked once, with its saved answer (or, for a repo seen for the first time, Include) as the default,
    so a saved list is both shown and changeable by answering again. The repair question is asked once
    for the whole fleet. The three answers are saved in olivercode.local.json as includedRepos,
    excludedRepos and repairIncluded, and `update` and `maintain` then read them and ask nothing (#3315).
    """
    cfg = repo_state.config()
    included, excluded = set(local_config.included_repos()), set(local_config.load_local().get("excludedRepos", []))
    print(f"OliverCode repos chooses which repos under {cfg.root} this machine governs.")
    print("=" * 40)

    found = repo_state.repos_under_root(cfg.root, oc_root)
    if not found:
        print(f"  No repos found under {cfg.root}.")
        return 0

    held = []
    for path in found:
        name = path.name
        state, unread = repo_state.read_archived(path)
        if unread:
            held.append(name)
            continue
        if state:
            print(repo_state.skip_line(name, state))
            excluded.add(name)
            included.discard(name)
            continue
        if _ask_include(name, name not in excluded):
            included.add(name)
            excluded.discard(name)
        else:
            excluded.add(name)
            included.discard(name)

    repair = _ask_repair(bool(local_config.setting("repairIncluded")))
    local_config.save_local({"includedRepos": sorted(included), "excludedRepos": sorted(excluded), "repairIncluded": repair})
    print(f"\n{len(included)} included, {len(excluded)} excluded, saved to olivercode.local.json.")
    if held:
        print(f"Could not be checked against GitHub this run, so left for the next `olivercode repos`: {', '.join(held)}")
    return 0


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


def _hand_made(root: Path, rel: str, new: bytes, shipped) -> str:
    """Why bootstrap leaves the strict file at REL, or "": hand_changes names it, or it differs from NEW and SHIPPED finds no version of it."""
    line = "".join(repo_gates.hand_changes(root, {rel: new}))
    path = root / rel
    if not line and path.is_file() and path.read_bytes() != new and not shipped(path):
        line = f"{path} matches no shipped version, so it is left unchanged. To take the current copy, delete it and run the command again"
    return line


def command_bootstrap(oc_root: Path, target: Path, dry_run: bool) -> int:
    """Stamp the project template into a repo, per shared/project-bootstrap-manifest.json.

    The manifest lists the templated files and the required directories, so a new repo starts
    compliant on day one.

    Honours the manifest's modes: `strict` files are overwritten (their contract is
    byte-identity with the template) unless hand_changes names them or they match no
    shipped version. `presence` files are only created when missing so
    repo-specific content is never clobbered, and scripts/validate.sh is not created
    where an npm script already validates the repo. An entry whose `requires` paths the repo
    lacks is not written, and a copy already there is removed unless hand_changes names it.
    A missing permission policy gets the default one, and a run that writes ends by naming the steps left.
    Nothing is written through a link that leaves the repo.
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

    print("OliverCode bootstrap is a dry run and writes nothing." if dry_run else f"OliverCode bootstrap is stamping into {target}.")
    print("=" * 40)

    made_dirs = []
    for rel in manifest.get("requiredDirectories", []):
        d = target / rel
        if not d.is_dir() and not repo_gates.outside(target, rel):
            made_dirs.append(rel)
            if not dry_run:
                d.mkdir(parents=True, exist_ok=True)
    if made_dirs:
        print(f"  directories: {', '.join(made_dirs)}")

    from lib.board_api import origin_owner_name
    target_origin = origin_owner_name(target)
    visibility, why = repo_state.repo_visibility(target_origin)
    private_only, reason, _ = repo_gates.hook_variant(target)
    if private_only: print(f"  The hook without the PII scan applies: docs/PII-GATE.json tags this repo private only ({reason}).")

    strict_hooks = tuple(Path(e["target"]).name for e in manifest.get("templatedFiles", [])
                         if e["target"].startswith(".githooks/") and e.get("mode") == "strict")
    losses = repo_gates.hook_losses(target, templates_dir, private_only, strict_hooks)
    live = repo_gates.live_hook(private_only)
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

    from lib import agent_loop
    command = agent_loop.validation_command(target) or []  # read before any write, since a new validate.sh would replace an npm command
    new = overwritten = kept = removed = 0
    missing_src = []
    for entry in manifest.get("templatedFiles", []):
        src, dst_rel, mode = oc_root / entry["source"], entry["target"], entry.get("mode", "presence")
        if dst_rel == ".githooks/pre-commit" and private_only:
            src = src.with_name("pre-commit-private")
        dst = target / dst_rel
        if not repo_state.wanted(target, entry):
            if dst.is_file() or dst.is_symlink():
                if kept_line := repo_gates.hand_changes(target, {dst_rel: b""}):
                    print(f"  [KEPT] {kept_line[0]}")
                else:
                    removed += 1
                    print(f"  [REMOVED  ] {dst_rel}   (the repo holds none of: {', '.join(entry['requires'])})")
                    if not dry_run:
                        dst.unlink()
            continue
        if losses and dst_rel.startswith(".githooks/"):
            continue
        if not src.is_file():
            missing_src.append(entry["source"])
            continue
        if command[:1] == ["npm"] and dst_rel == "scripts/validate.sh":
            print(f"  [SKIP] {dst_rel} is not written, because `{' '.join(command)}` already validates this repo")
            continue
        data = src.read_bytes().replace(b"<Repo>", target.name.encode())  # the one placeholder the template ships
        if command[:1] == ["npm"] and dst_rel == "CLAUDE.md":
            data = data.replace(b"bash scripts/validate.sh", " ".join(command).encode())
        left = repo_gates.outside(target, dst_rel)
        if not left and mode == "strict" and not dst_rel.startswith(".githooks/"):  # the hooks were compared above
            left = _hand_made(target, dst_rel, data, lambda copy: gitfiles.shipped(oc_root, entry["source"], copy))
        if left:
            print(f"  [KEPT] {left}")
            continue
        exists = dst.exists()
        if exists and mode == "presence":
            kept += 1
            continue
        action = "OVERWRITE" if exists else "NEW"
        if exists:
            overwritten += 1
        else:
            new += 1
        print(f"  [{action:<9}] {dst_rel}" + (f"   ({mode})" if exists else ""))
        if not dry_run:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data)
            if src.suffix == ".sh" or dst_rel.startswith(".githooks/"):
                dst.chmod(0o755)

    from lib import policy
    if not (target / policy.POLICY_FILE).exists():
        if left := repo_gates.outside(target, policy.POLICY_FILE):
            print(f"  [KEPT] {left}")
        else:
            new += 1
            print(f"  [NEW      ] {policy.POLICY_FILE}")
            if not dry_run:
                policy.write_default(target)

    print(f"\n  {new} new, {overwritten} overwritten (strict), {kept} kept (presence, already present), {removed} removed")
    for rel in missing_src:
        print(f"  [FAIL] template source missing from this checkout: {rel}")

    if dry_run:
        print("\nRe-run without --dry-run to apply.")
    else:
        print("\nNext: run `olivercode sync-hooks`, which installs the hooks and sets core.hooksPath.")
        print(f"List this repo's test commands under tests.commands in {policy.POLICY_FILE}, or validate.sh exits 1 when it finds no test runner.")
        run, claude = " ".join(command or ["bash", "scripts/validate.sh"]), target / "CLAUDE.md"
        if claude.is_file() and run.removeprefix("bash ") not in claude.read_text(encoding="utf-8", errors="ignore"):  # as health reads it
            print(f"Add this line to {claude}: Run `{run}` before every commit.")
        if new or overwritten:
            print("Commit the files above: git add <those files> && git commit -m \"Adopt OliverCode's templates (#N)\", with N the story you cite.")
        print(f"Set up the repo's board with `olivercode backlog-setup {shlex.quote(str(target))} --apply`.")
        if not target_origin and not losses:
            print("The hooks written now are the public set, because the repo has no origin remote. For a private repo, add its origin, "
                  f"delete {target / '.githooks' / 'pre-commit'}, then run `olivercode bootstrap {shlex.quote(str(target))}` again.")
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
    itself, and a dirty one or one a builder holds is kept. A rebase that conflicts is aborted and named."""
    from lib import agent_loop, health_standards, land_steps, placement
    lines = []
    for wt in placement.worktrees():
        base = f"origin/{agent_loop.default_branch(wt.path)}"
        if wt.dirty or wt.merged or not health_standards.stale_hook(wt.path, base):
            continue
        if why := placement.held_reason(wt):  # a builder may be working in it, so a rebase would change it under them
            lines.append(f"KEPT {wt.path} ({why}), so it is not rebased")
            continue
        if not apply:
            lines.append(f"REBUILD {wt.path} (its hooks predate {base}; run with --apply to rebase "
                         f"it onto {base} and rebuild them)")
            continue
        if gitfiles.rebase(wt.path, base).returncode:
            lines.append(f"FAILED {wt.path}: the rebase onto {base} conflicts, so rebase it by hand")
            continue
        problems = land_steps.prepare_worktree(wt.path)
        lines.append(f"FAILED {wt.path}: {problems[0]}" if problems else f"REBUILT {wt.path} (rebased onto {base}, hooks built)")
    return lines


def command_clean(apply: bool) -> int:
    """`olivercode clean [--apply]`: clear closed stories and merged worktrees."""
    from lib import maintain, placement
    swept = maintain.swept_repos(placement.config())
    lines = [x for repo in sorted(swept) for x in placement.sweep(repo, apply)]
    lines += placement.clean(swept, apply=apply) + rebuild_stale_hooks(apply)
    print("\n".join(lines) if lines else "No linked worktrees found.")
    return 1 if any(line.startswith("FAILED") for line in lines) else 0


def command_worktree(argv: list[str]) -> int:
    """`olivercode worktree add N` makes story N's worktree ready to commit, `fix [PATH]` repairs one made by hand."""
    from lib import land_steps, placement
    usage = "Usage: olivercode worktree add N | olivercode worktree fix [PATH]"
    if len(argv) == 2 and argv[0] == "add" and argv[1].isdigit():
        repo = land_steps.main_checkout(Path.cwd()) or (Path.cwd() if (Path.cwd() / ".git").exists() else None)
        if repo is None:
            print("Error: this folder is not in a git repo, so no worktree is made.")
            return 1
        wt = placement.config().worktrees / f"{repo.name}-{argv[1]}"
        problems = land_steps.add_worktree(repo, wt, argv[1])
    elif argv[:1] == ["fix"] and len(argv) <= 2:
        wt = Path(argv[1] if len(argv) > 1 else ".").expanduser().resolve()
        problems = land_steps.prepare_worktree(wt) if placement.is_worktree(wt) else [f"{wt} is not a linked worktree"]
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
    """`olivercode gh-limit [clear|report|replay|--schedule|--unschedule|queue|run -- gh ...]`: the shared GitHub rate-limit hold and what each session spent."""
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
    if argv[:3] == ["run", "--", "gh"]:  # for shell files: the same door every Python caller uses
        done = gh_budget.run(argv[3:], refuse=True)
        sys.stdout.write(done.stdout or "")
        sys.stderr.write(done.stderr or "")
        return done.returncode
    if argv == ["replay"]:
        report = cmd_ghreplay.run()
        if report:  # an idle run prints nothing, so the launchd log holds only the runs that did work
            print(report)
        return 0
    if argv in (["--schedule"], ["--unschedule"]):
        return cmd_ghreplay.schedule(argv == ["--schedule"])
    if argv:
        print("Usage: olivercode gh-limit [clear|report|replay|--schedule|--unschedule|queue|run -- gh ...]")
        return 1
    why = gh_budget.refusal()
    print(why or "No GitHub rate-limit hold is on.")
    return 1 if why else 0
