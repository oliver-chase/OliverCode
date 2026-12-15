"""One repeatable setup and repair for a repo's GitHub Project board.

`olivercode backlog-setup [DIR] [--apply]` calls `run_setup`. The baseline itself lives once in `shared/kanban-baseline.json`, and the
comparison lives once in `skills/backlog/scripts/check_kanban_baseline.py`, which this module imports.

Every GitHub call goes through the injectable `Api` in `lib/board_api.py`, so the unit tests run with a fake runner and no network.

Why the repair is safe: GitHub's `updateProjectV2Field` keeps an option's id and every item value on it when the
option is sent with its `id`, and clears those values when it is sent without one. The command sends every
existing option with its id, snapshots every item first and verifies the per-option counts afterward.
"""

from __future__ import annotations

import datetime
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

from lib.local_config import LOCAL_BACKLOG_CONFIG, OC_ROOT
sys.path.insert(0, str(OC_ROOT / "skills" / "backlog" / "scripts"))
import check_kanban_baseline as kanban  # noqa: E402
from lib import board_api, board_mirror, claims, gh_budget, intake, repo_gates  # noqa: E402
# The board's GraphQL side lives in board_api.py.
from lib.board_api import (  # noqa: E402
    FIELD_KEYS, Api, SetupError, count_problems, create_field, describe_plans, field_key,
    gh_field_list, origin_owner_name, plan_board, read_board, restore_values, snapshot_board,
    update_field)


def workflow_steps(project_url: str) -> list[str]:
    """The two built-in board workflows, which are optional and cover issues opened or closed elsewhere."""
    return [f"Filing a story adds its card, and closing it sets Status to Complete. Two built-in board workflows are optional: "
            f"they cover issues opened or closed elsewhere, as does a board sweep once you approve its fixes. "
            f"To turn them on, open {project_url}/workflows, pick each workflow in the left list, set the value and save:",
            "  - Item closed: set Status to Complete",
            "  - Auto-add to project: choose this repo and set the filter to is:issue is:open"]


def uncommitted_lines(target: Path, paths: list[Path]) -> list[str]:
    """One line naming each written file that git does not yet have committed, or [] when all are committed."""
    names = [str(p.relative_to(target)) if p.is_relative_to(target) else str(p) for p in paths if p.exists()]
    if not names:
        return []
    done = subprocess.run(["git", "-C", str(target), "status", "--porcelain", "--untracked-files=all", "--", *names],
                          capture_output=True, text=True)
    left = [ln[3:].strip() for ln in done.stdout.splitlines() if ln.strip()]
    if not left:
        return []
    return ["These files were written and are not committed yet. Commit them so the board setup travels with the repo:"] + \
           [f"  - {n}" for n in left]


def unsized_line(board: dict) -> str:
    """A next step when open issues sit on the board with no Size, or "" when every card has one."""
    size = next((f for f in board["fields"] if f["name"].lower() == "size"), None)
    if not size:
        return ""
    n = sum(1 for i in board["items"] if i.get("state") == "OPEN" and size["id"] not in i["values"])
    if not n:
        return ""
    return (f"{n} issue{' has' if n == 1 else 's have'} no Size yet. An issue is built only in Ready with a Size, "
            "so set a Size on each one and move it to Ready when it is wanted.")


def write_snapshot(snapshot: dict, target: Path, stamp: str) -> Path:
    # The git dir is never tracked, so a snapshot of item titles cannot be committed by accident.
    found = subprocess.run(["git", "-C", str(target), "rev-parse", "--absolute-git-dir"], capture_output=True, text=True)
    if found.returncode != 0 or not found.stdout.strip():
        raise SetupError(f"{target} has no git dir to keep the board snapshot in. Run git init there first.")
    path = Path(found.stdout.strip()) / "backlog-backups" / f"backlog-snapshot-{stamp}.json"
    write_config(path, snapshot)
    for old in path.parent.glob("backlog-snapshot-*.json"):  # only the last snapshot is kept
        if old != path:
            old.unlink(missing_ok=True)
    return path


def config_path(target: Path) -> Path:
    """The config file the repo's CLAUDE.md names, else docs/backlog-config.json."""
    claude = target / "CLAUDE.md"
    if claude.is_file():
        names = [n for n in re.findall(r"`?([\w./-]*backlog-config\.json)`?", claude.read_text(encoding="utf-8", errors="ignore"))
                 if not n.startswith("$")]
        # A prose mention of the bare file name must not hide the path the file really has.
        for name in names:
            if (target / name).is_file():
                return target / name
        if names:
            return target / next((n for n in names if "/" in n), "docs/backlog-config.json")
    return target / "docs" / "backlog-config.json"


def load_config(path: Path) -> dict | None:
    """The repo's config whole, or None when it is absent or still the example's placeholders. A config with no projectId is returned,
    so setup keeps its other keys."""
    if not path.is_file():
        return None
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        raise SetupError(f"{path.name} cannot be read as JSON. Fix the file or delete it, then run backlog-setup again.")
    if not isinstance(config, dict) or not (config.get("repoOwner") and config.get("repoName")):
        raise SetupError(f"{path.name} names no repoOwner and repoName. Copy shared/backlog-config.example.json over it.")
    import check_board_hygiene  # noqa: PLC0415 -- a top-level import cycles through log_action and cmd_dispatch
    if check_board_hygiene.placeholder_values(config):
        return None
    return config


def config_from_board(board: dict, owner: str, repo: str, existing: dict | None) -> dict:
    config = dict(existing) if existing else {}
    config.update({"repoOwner": owner, "repoName": repo, "projectOwner": board["owner"] or owner,
                   "projectNumber": board["number"], "projectId": board["id"]})
    fields = {}
    for f in board["fields"]:
        key = field_key(f["name"])
        if f["type"] == kanban.SINGLE_SELECT and key in FIELD_KEYS.values():
            fields[key] = {"id": f["id"], "options": {o["name"]: o["id"] for o in f["options"]}}
    config["fields"] = fields
    return config


def write_config(path: Path, config: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def hooks_dir_for(target: Path) -> tuple[Path, bool]:
    """(the folder git reads hooks from, whether core.hooksPath is unset)."""
    configured = repo_gates.hooks_path(target)
    path = Path(configured or ".githooks").expanduser()
    return (path if path.is_absolute() else target / path), not configured


def commit_msg_problem(target: Path, templates: Path) -> str:
    """Why the repo's commit-msg hook would not run or differs from the template, or "" when it is right."""
    template = templates / "commit-msg"
    hooks, _ = hooks_dir_for(target)
    hook = hooks / "commit-msg"
    if not hook.is_file():
        return f"no commit-msg hook in {hooks}"
    if not hook.stat().st_mode & 0o111:
        return f"{hook} is not executable"
    return "" if hook.read_bytes() == template.read_bytes() else "commit-msg differs from the template"


ERROR_EPIC_TITLE = "Repo health repairs"
OLD_ERROR_EPIC_TITLE = "Epic: Errors and repairs"  # still reused, so a repo keeps one epic
ERROR_WORDS = re.compile(r"\b(errors?|bugs?|defects?)\b", re.IGNORECASE)
ERROR_EPIC_BODY = """**As a repo owner**, I want bugs and repairs filed under one epic, so that OliverCode can file them without a config edit by hand.

```gherkin
Feature: Bugs and repairs have an epic
  Scenario: A filed bug or repair names this epic
    Given the repo's backlog config names this epic as errorEpic
    When OliverCode files a bug or a repair story
    Then the story is filed under this epic
```

Priority: P1. Size: L. Work type: Epic.
"""


def own_error_epic(target: Path, config: dict | None) -> int | None:
    """The errorEpic this checkout's own configs name. The git-ignored local config overrides the tracked one, which is None when inherited."""
    try:
        local = json.loads((target / LOCAL_BACKLOG_CONFIG).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        local = None
    for source in (local, config):
        number = source.get("errorEpic") if isinstance(source, dict) else None
        if isinstance(number, int) and not isinstance(number, bool):
            return number
    return None


def _rest(api: Api, args: list[str], stdin: str | None = None):
    """One `gh api` REST call's parsed JSON. A failed call raises SetupError with gh's words."""
    code, out, err = api.runner(["api", *args], stdin)
    try:
        data = json.loads(out) if code == 0 and out.strip() else None
    except ValueError:
        data = None
    if data is None:
        raise SetupError((err or out).strip() or "gh api gave no output")
    return data


def _process(api: Api):
    """The Api runner as the subprocess result that batch_project.py reads."""
    def run(args):
        code, out, err = api.runner(args, None)
        return subprocess.CompletedProcess(args, code, out, err)
    return run


def error_epic_step(api: Api, target: Path, slug: str, config: dict | None, rel_cfg: str, apply: bool,
                    changes: list[str], out) -> int | None:
    """The number to write as errorEpic, or None (#1721). A key the repo's configs already name is kept. Otherwise the repo's own
    issue with the exact title is reused, a hand-made open epic is named instead of making a second one, and the epic is created
    when the account can push. A failure is one line and never a SetupError, so the other steps and the exit status stay as without it."""
    if own_error_epic(target, config) is not None:
        return None
    try:
        repo = _rest(api, [f"repos/{slug}"])
        issues = [i for page in _rest(api, ["--paginate", "--slurp", f"repos/{slug}/issues?state=all&per_page=100"]) for i in page
                  if "pull_request" not in i]
        same = {i["number"]: i["title"] for i in issues if i.get("title") in (ERROR_EPIC_TITLE, OLD_ERROR_EPIC_TITLE) and claims.own_people(i)}
        if same:
            changes.append(f"write {rel_cfg} with errorEpic #{min(same)}, the existing '{same[min(same)]}' issue")
            return min(same)
        hand = sorted(i["number"] for i in issues if i.get("state") == "open" and claims.own_people(i) and intake.is_epic(i)
                      and ERROR_WORDS.search(i.get("title") or ""))
        if hand:
            names = ", ".join(f"#{n}" for n in hand)
            out(f"{slug} has open epic(s) {names} whose titles name errors, bugs or defects, so no error epic was created. "
                f"Set errorEpic to the one OliverCode should file under in {rel_cfg}.")
            return None
        if not repo.get("permissions", {}).get("push"):
            out(f"This account cannot push to {slug}, so no error epic was created. Set errorEpic to an epic's issue number in {rel_cfg}.")
            return None
        if not apply:
            changes.append(f"create the error epic '{ERROR_EPIC_TITLE}' in {slug} and write its number to {rel_cfg} as errorEpic")
            return None
        made = _rest(api, ["-X", "POST", f"repos/{slug}/issues", "--input", "-"],
                     json.dumps({"title": ERROR_EPIC_TITLE, "body": ERROR_EPIC_BODY}))
        number = made["number"]
        changes.append(f"created the error epic #{number}, '{ERROR_EPIC_TITLE}', in {slug}")
        # The card is queued and sent now. A held or refused send stays queued for the next board write, so setup still succeeds.
        job = {"cfg": config, "issues": [{"number": number, "fields": {"status": "Backlog", "workType": "Epic"}}]}
        import batch_project  # noqa: PLC0415 -- on the path from this module's skills import above
        batch_project.with_queue(lambda queue: (None, queue + [job]))
        outcome, dropped = batch_project.send(config, _process(api))
        for line in dropped:
            out(line)
        if isinstance(outcome, RuntimeError):
            out(f"The card for error epic #{number} is queued and the next board write sends it: {outcome}")
        return number
    except (SetupError, OSError) as exc:
        out(f"backlog-setup did not set up the error epic: {exc}. Run backlog-setup again to set errorEpic.")
        return None


def ensure_error_epic(target: Path, api: Api, out) -> tuple[str, int] | None:
    """(slug, errorEpic) for a repo whose configs name none, after its epic is reused or created and the key written to its backlog config,
    or None when the repo has no usable config or the step names why in OUT and makes none."""
    try:
        cfg_path = config_path(target)
        config = load_config(cfg_path)
        if config is None:
            return None
        slug = f"{config['repoOwner']}/{config['repoName']}"
        number = error_epic_step(api, target, slug, config, str(cfg_path.relative_to(target)), True, [], out)
    except (SetupError, OSError, ValueError) as exc:
        out(f"backlog-setup did not set up the error epic: {exc}")
        return None
    if not number:
        return None
    write_config(cfg_path, {**config, "errorEpic": number})
    return slug, number


def _merge_step(api, owner: str, repo: str, apply: bool, changes: list[str], out) -> None:
    """Step 5: GitHub deletes a merged pull request's branch (#2855). A failure is said and, like the error epic's, stops no setup."""
    try:
        on = board_api.delete_on_merge(owner, repo, apply, api.runner)
    except ValueError as exc:
        out(f"Delete branch after merge was not checked or changed: {exc}. Run backlog-setup again.")
        return
    if on is False:
        changes.append("turn on delete branch after merge")


WALL_NAME = "OliverCode: no rewrite or delete"
WALL_TYPES = {"deletion", "non_fast_forward"}
# No pull_request rule: OliverCode lands a story with an ordinary push, which such a rule would refuse.
WALL_RULESET = {"name": WALL_NAME, "target": "branch", "enforcement": "active",
                "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
                "rules": [{"type": t} for t in sorted(WALL_TYPES)]}


def wall_restore_command(target: Path | str) -> str:
    return f"olivercode backlog-setup {shlex.quote(str(target))} --apply"


def branch_wall(api: Api, slug: str) -> bool:
    """Whether GitHub refuses a force push and a delete of the default branch, by any ruleset the repo holds. Raises SetupError, with
    gh's words, when the rules cannot be read."""
    if held := gh_budget.refusal("rest"):
        raise SetupError(held)
    branch = _rest(api, [f"repos/{slug}"]).get("default_branch")
    if not branch:
        raise SetupError("gh api gave no default branch")
    return WALL_TYPES <= {r.get("type") for r in _rest(api, [f"repos/{slug}/rules/branches/{branch}"])}


def _yes(question: str) -> bool:
    """The owner's answer. With no terminal to ask on, the answer is no."""
    if not sys.stdin.isatty():
        return False
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def _wall_step(api: Api, target: Path, slug: str, apply: bool, changes: list[str], out) -> None:
    """Step 6: show the branch rule and, on a yes, add it. A repo with a rule that already refuses both is left as it is. A plan or
    account that cannot set rules is said once, and stops no setup."""
    try:
        if branch_wall(api, slug):
            return
        out(f"{slug} has no rule refusing a force push or delete of its default branch. The rule would be the ruleset '{WALL_NAME}': "
            f"{' and '.join(sorted(WALL_TYPES))} on the default branch, with no pull request required, so landing a story still works.")
        if not apply:
            changes.append("ask to add the branch rule")
        elif _yes("Add this rule on GitHub?"):
            _rest(api, ["-X", "POST", f"repos/{slug}/rulesets", "--input", "-"], json.dumps(WALL_RULESET))
            changes.append(f"added the branch rule '{WALL_NAME}'")
        else:
            out(f"The branch rule was not added. To add it later: {wall_restore_command(target)}")
    except SetupError as exc:
        out(f"The branch rule was not checked or added: {exc}. This plan or account may not allow rules. Nothing else is affected.")


def restore_from_snapshot(api: Api, config: dict | None, snapshot_file: Path, out) -> int:
    """Set every item value back from a snapshot file a failed repair left, then check the counts. Returns the exit status."""
    try:
        snapshot = json.loads(Path(snapshot_file).read_text(encoding="utf-8"))
        snapshot["items"], snapshot["counts"], snapshot["project"]["id"]
    except (OSError, ValueError, KeyError, TypeError):
        raise SetupError(f"{snapshot_file} is not a board snapshot. Name a file from .git/backlog-backups.")
    if not config or not config.get("projectId"):
        raise SetupError("The backlog config names no Project to restore into. Run backlog-setup --apply first.")
    if snapshot["project"]["id"] != config["projectId"]:
        raise SetupError(f"{snapshot_file} was taken from another Project than the config names, so nothing was restored.")
    try:
        board = read_board(api, config["projectId"])
        # A repair renames the default Status options, so a snapshot's Todo or Done now sits on the option it was carried to.
        names = {o["name"] for f in board["fields"] if field_key(f["name"]) == "status" for o in f["options"]}
        remap = {"status": {old: new for old, new in ((o.title(), n) for o, n in board_api.DEFAULT_STATUS_MAP.items())
                            if old not in names and new in names}}
        restored = restore_values(api, board, snapshot, remap)
    finally:
        board_mirror.invalidate()
    mismatches = count_problems(read_board(api, config["projectId"]), snapshot, remap)
    if mismatches:
        out("item values still differ from the snapshot after the restore: " + "; ".join(mismatches))
        return 1
    out(f"Restored {restored} item value(s) from {snapshot_file}; counts per option equal the snapshot.")
    return 0


def run_setup(target: Path, apply: bool, api: Api, oc_root: Path = OC_ROOT, out=print, restore: Path | None = None) -> int:
    """Plan, and with `apply` carry out, one repo's board setup, or with `restore` put the values in that snapshot file back.
    Returns the exit status."""
    try:
        return _run_setup(target, apply, api, oc_root, out, restore)
    except SetupError as exc:
        out(f"backlog-setup stopped: {exc}")
        return 1


def _run_setup(target, apply, api, oc_root, out, restore=None) -> int:
    target = Path(target).resolve()
    if not (target / ".git").exists():
        raise SetupError(f"{target} is not a git repository. Run git init and add an origin remote first.")
    slug = origin_owner_name(target)
    if not slug:
        raise SetupError(f"{target} has no origin remote, so the repo and its owner are unknown. "
                         "Add one with git remote add origin <url>.")
    # Setup sets an unset core.hooksPath to .githooks, which stops the hooks git runs from .git/hooks, so refuse before any write.
    if apply and hooks_dir_for(target)[1] and (lost := repo_gates.stranded_hooks(target)):
        raise SetupError("nothing was changed, because setup would switch these hooks off:\n" + "\n".join(f"  - {line}" for line in lost))
    owner, repo = slug
    baseline = kanban.load_baseline()
    cfg_path = config_path(target)
    rel_cfg = str(cfg_path.relative_to(target)) if cfg_path.is_relative_to(target) else str(cfg_path)
    config = load_config(cfg_path)
    inherited = ""
    if config and f"{config['repoOwner']}/{config['repoName']}".lower() != f"{owner}/{repo}".lower():
        inherited = f"{config['repoOwner']}/{config['repoName']}"
        config = None
    if restore:
        if not apply:
            raise SetupError("--restore changes the board, so it needs --apply.")
        return restore_from_snapshot(api, config, restore, out)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    changes: list[str] = []
    out(f"backlog-setup {'--apply' if apply else '(dry run)'} for {owner}/{repo}")
    if inherited:
        out(f"{rel_cfg} is {inherited}'s config, inherited from the repo this checkout came from. It is never read, "
            f"and {'it is replaced with' if apply else '--apply replaces it with'} {owner}/{repo}'s own.")
        changes.append(f"replace {inherited}'s inherited {rel_cfg} with {owner}/{repo}'s own")

    # 1. The Project
    board = None
    if config and config.get("projectId"):
        board = read_board(api, config["projectId"])
        out(f"Project: {board['title']} (number {board['number']}, {len(board['items'])} item(s))")
    else:
        found = find_project(api, owner, repo)
        if found:
            board = read_board(api, found["id"])
            out(f"Project: none named in {rel_cfg}, so the existing '{found['title']}' (number {found['number']}, {len(board['items'])} item(s)) is used")
            if not apply:
                changes.append(f"write {rel_cfg} for the existing Project '{found['title']}' (number {found['number']})")
        else:
            changes.append(f"create the Project '{repo}' under {owner}")
            out(f"Project: none named in {rel_cfg}")
    if apply and board is None:
        board = _create_project(api, owner, repo, cfg_path, config, out)
        config = load_config(cfg_path)

    # 2. Fields
    plans = plan_board(board, baseline)
    field_lines = describe_plans(plans)
    needs_write = [p for p in plans if p["action"] != "ok"]
    changes += field_lines
    remap: dict[str, dict[str, str]] = {}
    if apply and needs_write:
        snapshot = snapshot_board(board, {"id": board["id"], "number": board["number"], "title": board["title"]},
                                  stamp)
        backup = write_snapshot(snapshot, target, stamp)
        out(f"Snapshot of {snapshot['itemCount']} item(s) saved to {backup}")
        try:
            for p in needs_write:
                if p["action"] == "update":
                    update_field(api, p["field"]["id"], p["plan"]["final"])
                    if p["plan"]["remap"]:
                        remap[p["key"]] = p["plan"]["remap"]
                else:
                    create_field(api, board["id"], p["name"], p["plan"]["final"])
        finally:
            board_mirror.invalidate()
        after = read_board(api, board["id"])
        restored = restore_values(api, after, snapshot, remap)
        if restored:
            board_mirror.invalidate()
            after = read_board(api, board["id"])
        mismatches = count_problems(after, snapshot, remap)
        if mismatches:
            restore_values(api, after, snapshot, remap)
            board_mirror.invalidate()
            raise SetupError("item values do not match the snapshot after the change: " + "; ".join(mismatches)
                             + f". A restore was attempted. Run backlog-setup --apply --restore {backup} to try again.")
        out(f"Item values verified against the snapshot: {restored} restored, counts per option equal.")
        board = after

    # 3. Config
    if apply and board:
        wanted = config_from_board(board, owner, repo, config)
        if config != wanted:
            write_config(cfg_path, wanted)
            changes.append(f"write {rel_cfg} with the board's field and option IDs")
        config = wanted
    elif not board:
        changes.append(f"write {rel_cfg} with the new Project's field and option IDs")

    # 3b. Labels
    absent = board_api.missing_labels(api, f"{owner}/{repo}")
    if absent:
        changes.append("create the label" + ("s " if len(absent) > 1 else " ") + ", ".join(n for n, _, _ in absent))
        if apply:
            board_api.create_labels(api, f"{owner}/{repo}", absent)

    # 3c. Error epic
    number = error_epic_step(api, target, f"{owner}/{repo}", config, rel_cfg, apply, changes, out)
    if apply and number and config is not None:
        config = {**config, "errorEpic": number}
        write_config(cfg_path, config)

    # 4. Hook
    hooks, unset = hooks_dir_for(target)
    templates = repo_gates.hook_templates(oc_root)
    own = hooks / "commit-msg"
    if own.is_file() and own.read_bytes() != (templates / "commit-msg").read_bytes():
        out(f"Kept {own}, the repo's own commit-msg hook. It differs from the story-reference template, so add the template's story check to it by hand.")
    elif commit_msg_problem(target, templates):
        changes.append(f"install the story-reference commit-msg hook in {hooks}")
        if apply:
            repo_gates.deploy_hook(hooks, templates, "commit-msg")
    if unset:
        changes.append("set core.hooksPath to .githooks")
        if apply:
            done = subprocess.run(["git", "-C", str(target), "config", "core.hooksPath", ".githooks"], capture_output=True, text=True)
            if done.returncode != 0:
                raise SetupError(f"git could not set core.hooksPath: {done.stderr.strip()}. Run git -C {target} config core.hooksPath .githooks yourself.")
    _merge_step(api, owner, repo, apply, changes, out)
    _wall_step(api, target, f"{owner}/{repo}", apply, changes, out)
    # 7. Report
    verdict = 0
    if apply and board:
        problems = kanban.check_baseline(gh_field_list(board), baseline)
        if problems:
            verdict = 1
            out(f"The board is still {len(problems)} difference(s) from the baseline:")
            for p in problems:
                out(f"  - {p}")
        else:
            out("The board matches shared/kanban-baseline.json.")
    if changes:
        out(("Changed:" if apply else "Would change:"))
        for c in changes:
            out(f"  - {c}")
    else:
        out("Nothing to change. The repo is already set up.")
    if apply and board:
        written = [cfg_path, hooks / "commit-msg"]
        for line in uncommitted_lines(target, written):
            out(line)
        line = unsized_line(board)
        if line:
            out(line)
        for line in workflow_steps(board_api.project_url(board["ownerType"], board["owner"] or owner, board["number"])):
            out(line)
    if not apply and changes:
        out(f"Next: run `{wall_restore_command(target)}` to make these changes.")
    return verdict


def find_project(api: Api, owner: str, repo: str) -> dict | None:
    """The open Project the owner already has under the repo's name, or None. Two of them need the owner's choice."""
    data = api.graphql("query($o:String!,$t:String!){repositoryOwner(login:$o){... on ProjectV2Owner{"
                       "projectsV2(first:20,query:$t){nodes{id number title closed}}}}}", o=owner, t=repo)
    nodes = (((data.get("repositoryOwner") or {}).get("projectsV2") or {}).get("nodes")) or []
    same = [n for n in nodes if n and not n.get("closed") and n["title"].lower() == repo.lower()]
    if len(same) > 1:
        raise SetupError(f"{owner} has {len(same)} open Projects named '{repo}' (numbers {', '.join(str(n['number']) for n in same)}). "
                         "Copy shared/backlog-config.example.json to docs/backlog-config.json and set the right one.")
    return same[0] if same else None


def _create_project(api, owner, repo, cfg_path, existing, out) -> dict:
    owner_id = (api.graphql("query($o:String!){repositoryOwner(login:$o){id}}", o=owner).get("repositoryOwner") or {}).get("id")
    if not owner_id:
        raise SetupError(f"GitHub owner {owner} was not found.")
    made = api.graphql("mutation($o:ID!,$t:String!){createProjectV2(input:{ownerId:$o,title:$t}){projectV2{id number title}}}",
                       o=owner_id, t=repo)["createProjectV2"]["projectV2"]
    out(f"Created Project '{made['title']}' (number {made['number']}).")
    # Write the config stub now, so a run that stops later finds this Project and creates no second one.
    write_config(cfg_path, config_from_board({"id": made["id"], "number": made["number"], "owner": owner, "fields": []}, owner, repo, existing))
    repo_id = api.graphql("query($o:String!,$r:String!){repository(owner:$o,name:$r){id}}", o=owner, r=repo)["repository"]["id"]
    api.graphql("mutation($p:ID!,$r:ID!){linkProjectV2ToRepository(input:{projectId:$p,repositoryId:$r}){repository{id}}}",
                p=made["id"], r=repo_id)
    return read_board(api, made["id"])
