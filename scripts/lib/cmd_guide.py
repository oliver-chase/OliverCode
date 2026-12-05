"""`olivercode guide`: how work runs, the first steps and every command grouped by the job it does, one plain line each, in the order of the README table.

`olivercode guide NAME` says what one command, gate, guard, scheduled job or skill does and where it lives, read from the launcher's command table, docs/GATES.md,
the hooks' own docstrings and the skills' own descriptions, so it cannot drift from them. `olivercode guide tour` lists all of
them with each command's usage, each skill's phrases, each mode in MODE_LINES and every setting, and says which settings are saved without printing a value
(#1674, #1747)."""

from __future__ import annotations

import re
from pathlib import Path

from lib import local_config
from lib.cli import COMMANDS, first_sentence

# How work runs, printed first (#972). cmd_install's introduction and the first install's closing text quote these lines.
HOW_WORK_RUNS = (
    "You work in Claude Code normally: exploration, strategic conversation, planning, debugging and paired coding remain interactive.",
    "The one-story rule is stated in `CLAUDE.md`. For unattended execution today, explicitly delegated work is represented by a story on the repo's board; the owner may need to create or choose that story before it can run.",
    "The current queue entry points, `olivercode dispatch N` and `olivercode drain REPO`, start isolated Claude Code worktrees, run validation and safely land or report blocked work.",
    "`olivercode status` shows the open count, each run's state and what is next.",
)

THREAD_LINE = "The thread that started a run is the one to steer it. `olivercode status` answers status from any thread or terminal at no token cost."

# How the work is split today, printed after how work runs.
ARCHITECTURE = (
    "Claude Code — you think, plan and debug together in the chat. Nothing is queued until you hand it over.",
    "Dispatch and drain — `olivercode dispatch N` and `olivercode drain REPO` build queued stories in isolated worktrees, run the repo's validation and land the commit or report why it is blocked.",
    "Status and watch — `olivercode status` and `olivercode watch REPO` show each run's progress at no token cost.",
    "Owner list — `olivercode owner list` shows the steps that need you.",
)

# Heads down, printed once in the habits below and once as the tour's mode line, so the guide, the first install and the tour agree (#1746).
HEADS_DOWN = ("Say heads down to have queued stories worked on their own for a set time or until none is left, with each that passes pushed. "
              "Name hours, a dollar cap, a goal, other repos or none of these. Say stop or run `olivercode drain --stop` to end it. "
              "Spending is at API prices and stops at 100 US dollars unless you name another cap.")

# The habits that keep OliverCode cheap, printed by the guide and by the first install's introduction, one line each (#991).
USING_IT_WELL = (
    "Use interactive Claude Code for thinking and collaboration; delegate explicitly when you want OliverCode to take responsibility for execution.",
    "Describe the outcome, constraints and what done looks like; OliverCode builds from that without needing the steps.",
    "Say what the story depends on; OliverCode builds only the stories on its board that are Ready.",
    "Use `olivercode status` to see progress, blockers, completed work and decisions that need you.",
    "Keep owner decisions for genuine trade-offs, permissions, production actions and ambiguous requirements.",
    "Use `olivercode dispatch N` and `olivercode drain REPO` to run queued stories.",
    HEADS_DOWN,
)

# An example of one story from the first thread to the landed commit, printed after how it works.
EXAMPLE = (
    "1. You tell Claude Code: \"The export button times out on large reports.\" You talk it through in chat; nothing is queued.",
    "2. You decide to hand it over. File the story on the repo's board and note its number, say 42.",
    "3. olivercode dispatch 42: one headless builder claims the story, builds in its own worktree, runs the repo's validation and lands the commit.",
    "4. olivercode status shows it building, then landed. A step only you can take appears in olivercode owner list.",
    "5. When it lands you get the commit, the checks run and the cost in the story comment. If it stops, the comment says why and the card is back on Ready.",
)

# The commands by what the owner wants to do. Every command the launcher lists appears once.
COMMAND_SETS = (
    ("Install and keep things up to date", "install · uninstall · update · bootstrap · sync-hooks"),
    ("Check and maintain your setup", "health · maintain · limits · place · clean · discover · policy"),
    ("Build and deliver work", "dispatch · drain · watch · land · promote · wip · validated · worktree"),
    ("Manage stories and boards", "backlog-setup · board fit · gh-limit"),
    ("Keep track of work", "status · status digest · owner"),
    ("Releases and documentation", "version-cut · docs-check · commit-check · guide"),
)
WHEN_TO_USE = (
    ("Working through an idea", "Claude Code"),
    ("Planning or debugging together", "Claude Code"),
    ("Handing off a task", "`dispatch`"),
    ("Running a repo's queue", "`drain`"),
    ("Checking progress", "`status`"),
    ("Finding decisions or blockers", "`owner list`"),
)
# The scheduled jobs as the README names them, each with the command `--schedule` goes on, with any argument it needs, and what it does.
JOBS = {
    "maintain": ("maintain", "Daily, checks this machine and repairs what is safe"),
    "gh-limit": ("gh-limit", "Every 10 minutes, sends the GitHub writes queued during a rate limit"),
    "version-cut": ("version-cut --story REF", "Nightly, cuts a version from the new commits on main"),
}
# One line on what each setting in olivercode.local.json does. The guide tests fail for a setting the code reads that has no line here.
SETTING_LINES = {
    "addAllowRules": "False keeps install from adding the session tools to permissions.allow; rules an earlier install added stay",
    "allowOutside": "Checkouts that `olivercode place` allows to stay outside repoRoot",
    "allowedAuthors": "Puts an issue or pull request by an author outside this list of GitHub logins on your owner list",
    "auditMode": "Lets an audit fix what it finds: full runs with no prompt and gated asks once first",
    "clearToolCaches": "Tool caches (npm, pip, brew) the daily job clears once over 2 GB",
    "dailyCapDollars": "The day's spend at API prices past which a chat is warned once",
    "dailyRepoChanges": "Lets the daily job fast-forward and commit in adopted repos and file their repair stories",
    "deleteMergedRemoteBranches": "Lets the daily job delete merged story branches on origin",
    "designFile": "Your own design file, linked as ~/.claude/DESIGN.md",
    "engineBranch": "Makes this install a maintainer of OliverCode, whose stories start from and land on this branch",
    "fleetRegistry": "An older release's repo list, which sync-hooks reads to name the repos it no longer reaches",
    "liveCopies": "Folders a running bot reads, each with the copy that install and update must run from",
    "maxBuilders": "How many builder sessions run at once on this machine",
    "maxHelpers": "How many helpers one chat runs at once",
    "otherDeviceOwners": "GitHub accounts whose repos belong on another device, so cloning one here is refused",
    "otherDeviceRepos": "Repos that belong on another device, so cloning one here is refused",
    "privateRepos": "Your private repos, which get the private commit hook and health checks",
    "repoPaths": "Moved folders of the repos in an older release's repo list",
    "repoRoot": "The one folder that holds every repo, worktree and backup",
    "schedules": "Retired names that scheduled tasks must not mention, and the launchd label prefixes health treats as yours",
    "skillsRoot": "Your personal skills folder, which health checks",
    "standing": "Your standing rules, set with `olivercode owner done KIND --always ACTION`, which the daily job applies without asking",
    "timeZone": "The time zone that times print in",
    "voiceFile": "Your own voice file, linked as ~/.claude/VOICE.md",
    "watchRoots": "The folders `olivercode place` scans for stray checkouts",
}
# One line for each mode a user asks for by words in a chat: what it does and how to ask. The guide tests fail for a skill section named by one of
# its trigger phrases, or a message prefix a hook reads, that has no line here.
MODE_LINES = {
    "heads down": HEADS_DOWN,
    "audit and fix": "Say audit and fix to have an audit fix what it files, where an audit of a whole repo otherwise stops at the report and the filed issues",
    "ask:": "Start a message with `ask:` to send a status question to the model, where a message that is only a status question is otherwise "
            "answered from the status file with no model turn",
    "stop": "Say stop with a request made in the middle of a task to change the order of work, which a new request otherwise joins without reordering",
    "do this first": "Say do this first with a mid-task request to move it ahead of the other work",
    "drop that": "Say drop that in the middle of a task to take that work out of the order",
}


def skill_triggers(oc_root: Path) -> list[tuple[str, str]]:
    """Each (skill, what it does and the phrases that load it) pair from the skills' own descriptions, sorted by name."""
    rows = []
    for md in sorted((oc_root / "skills").glob("*/SKILL.md")):
        m = re.search(r"^description:\s*(.*?)(?=^\w[\w-]*:|^---)", md.read_text(encoding="utf-8"), re.S | re.M)
        if m:
            text = " ".join(m.group(1).strip().lstrip(">|-").strip().strip("\"'").split())
            sentences = [s.strip().rstrip(".") + "." for s in re.split(r"(?<=\.)\s+", text) if s.strip()]
            trigger = next((s for s in sentences[1:] if s.lower().startswith(("trigger", "use when", "use it when"))), "")
            rows.append((md.parent.name, " ".join(filter(None, (sentences[0] if sentences else "", trigger)))))
    return rows


def gate_rows(oc_root: Path) -> list[tuple[str, str]]:
    """Each (gate, what it blocks) row of the tables in docs/GATES.md, in the order the file lists them."""
    gates = oc_root / "docs" / "GATES.md"
    rows = re.findall(r"(?m)^\| ([^|]+?) \| ([^|]+?) \|", gates.read_text(encoding="utf-8")) if gates.is_file() else []
    return [row for row in rows if row[0] != "Gate"]


def guard_rows(oc_root: Path) -> list[tuple[str, str]]:
    """Each (guard, what it does) pair from the guards' own docstrings: the guard hooks and the main checkout guard."""
    files = [(p.stem, p) for p in sorted((oc_root / "scripts" / "hooks").glob("*guard.py"))]
    files.append(("main_checkout_guard", oc_root / "scripts" / "lib" / "main_checkout.py"))
    rows = []
    for name, path in files:
        text = re.sub(r"^Claude Code [^:]*:\s*|\s*\(#\d+\)", "", first_sentence(_doc_first(path)))
        rows.append((name, text[:1].upper() + text[1:]))
    return rows


def _lives(oc_root: Path, name: str) -> str:
    stem = name.split()[0].replace("-", "_")
    for cand in (f"cmd_{stem}.py", f"cmd_{stem.replace('_', '')}.py", f"{stem}.py"):
        if (oc_root / "scripts" / "lib" / cand).is_file():
            return f"scripts/lib/{cand}"
    return "scripts/olivercode"


def _doc_first(path: Path) -> str:
    m = re.match(r'\s*(?:#![^\n]*\n)?\s*"""(.*?)(?:\n\n|""")', path.read_text(encoding="utf-8"), re.S)
    return " ".join(m.group(1).split()) if m else ""


def explain(oc_root: Path, name: str) -> list[str]:
    """What NAME is and where it lives, for each command, gate, guard, job or skill that carries it. Empty when none does."""
    key = name.lower().removeprefix("olivercode ").strip()
    out: list[str] = []
    for cmd, desc in COMMANDS:
        words = cmd.split()
        if words[1] == key.split()[0]:
            out.append(f"Command: {cmd}\n  {desc}\n  Lives in {_lives(oc_root, words[1])}")
            break
    if key in JOBS:
        out.append(f"Scheduled job: `olivercode {JOBS[key][0]} --schedule` installs it through launchd and `--unschedule` removes it. It starts no model.")
    for skill, text in skill_triggers(oc_root):
        if skill == key:
            out.append(f"Skill: {skill}\n  {text}\n  Lives in skills/{skill}/SKILL.md")
    for row in gate_rows(oc_root):
        if row[0].lower() == key:
            out.append(f"Gate: {row[0]}\n  Blocks: {row[1]}\n  Lives in docs/GATES.md, and its script in core/hooks/gates/")
            break
    for cand in (f"{key}.py", f"{key.replace('-', '_')}.py", f"{key.replace('-', '_')}_guard.py", f"{key}-guard.py"):
        hook = oc_root / "scripts" / "hooks" / cand
        if hook.is_file() and ("guard" in cand or "guard" in _doc_first(hook).lower() or key.endswith("guard")):
            out.append(f"Guard: {key}\n  {_doc_first(hook)}\n  Lives in scripts/hooks/{cand}")
            break
    return out


def status_steps(oc_root: Path) -> list[str]:
    """How to follow a run from a terminal, at no token cost. Install's closing lines, the adoption skill and `olivercode guide status` all print these."""
    return [
        "1. In the Terminal app, run `olivercode watch REPO`. It prints a line as each story is claimed, builds, validates, lands or stops, with its time, tokens and API-price equivalent.",
        "2. Run `olivercode status`. It shows the open count, the landing pace and what is next.",
        f"3. From any folder, run `olivercode status --root {oc_root}` for this OliverCode checkout.",
        "Builds run on the signed-in Claude subscription, and watch and status show tokens with an API-price equivalent that is not billed.",
        "Watch and status cost no model turn, so run them as often as you like.",
    ]


def plain_guide(oc_root: Path) -> list[str]:
    """The guide, short enough to read in under a minute. The long parts live behind `olivercode guide skills` and `guide design`."""
    from lib import cmd_fleet, placement  # loaded here, since no other topic needs the fleet code
    adopted = [p for p in cmd_fleet._repos_under_root(oc_root) if (p / "QUALITY_BASELINE.md").is_file() and not placement.is_worktree(p)]
    count = len({p.resolve() for p in [*local_config.private_repos().values(), *adopted]})  # a listed repo that is also adopted counts once
    out = ["OliverCode", "",
           "OliverCode lets you hand Claude Code work to complete on its own. You keep working normally, and OliverCode runs delegated work, checks it and gets it across the finish line.", "",
           "How work runs"] + [f"  {sentence}" for sentence in HOW_WORK_RUNS] + [f"  {THREAD_LINE}", "",
           "How the work is split"] + [f"  {part}" for part in ARCHITECTURE] + ["",
           "Getting started",
           f"  {count} project{'' if count == 1 else 's'} connected." if count else '  No projects are connected yet. Say "Set up OliverCode" in Claude.',
           "  Run `olivercode health` to check that everything is working.",
           "  To hand off work, choose a story and run `olivercode dispatch 42`, or run `olivercode drain REPO` to work through a repo's queue.", "",
           "How it works"]
    out += [f"  {n}. {step}" for n, step in enumerate((
        "Work through an idea with Claude Code.", "When you are ready to hand it off, put it on your repo's board.", "Run `olivercode dispatch 42`.",
        "OliverCode builds it in its own workspace, runs the checks and lands it if everything passes.",
        "Check `olivercode status` to see how it went. If something needs you, OliverCode says so."), 1)]
    out += ["", "An example"] + [f"  {line}" for line in EXAMPLE] + ["", "Using it well"] + [f"  {habit}" for habit in USING_IT_WELL]
    out += ["", "What to use when"] + [f"  {task:<32} {tool}" for task, tool in WHEN_TO_USE] + ["", "Commands"]
    for title, cmds in COMMAND_SETS:
        out += [f"  {title}", f"    {cmds}", ""]
    out += ["Your projects, your rules",
            "  OliverCode uses your repo's rules, validation and permissions. You stay in control of approvals, sensitive actions and anything that needs your judgment.", ""]
    out += ["Run `olivercode guide NAME` for a closer look at any command or skill. `guide skills` and `guide design` cover those topics, "
            "and `guide tour` lists every feature and setting."]
    return out


def _skills_topic(oc_root: Path) -> list[str]:
    out = ["Skills", "", "Say the phrase to Claude Code and the skill loads.", ""]
    for skill, phrases in skill_triggers(oc_root):
        out += [f"  {skill}", f"      {phrases}"]
    return out


def _design_topic(oc_root: Path) -> list[str]:
    return ["Your design file", "", "  Set designFile in olivercode.local.json to your own path, then run `olivercode install` to link it as ~/.claude/DESIGN.md."]


def _tour_topic(oc_root: Path) -> list[str]:
    saved = local_config.load_local()
    groups = (
        ("Commands", [(cmd.split()[1], first_sentence(desc) + (f"\n      {cmd}" if len(cmd.split()) > 2 else "")) for cmd, desc in COMMANDS]),
        ("Skills", skill_triggers(oc_root)),
        ("Modes, and how to ask for each", [(name.rstrip(":"), line) for name, line in MODE_LINES.items()]),
        ("Scheduled jobs", [(name, f"{line}. `olivercode {cmd} --schedule` turns it on") for name, (cmd, line) in JOBS.items()]),
        ("Gates, with what each blocks", [(name, first_sentence(text)) for name, text in gate_rows(oc_root)]),
        ("Guards", guard_rows(oc_root)),
        ("Settings in olivercode.local.json",
         [(f"{key} ({'saved' if key in saved else 'default'})", SETTING_LINES.get(key, "")) for key in sorted(local_config.DEFAULTS)]),
    )
    out = ["Every feature and setting"]
    for title, rows in groups:
        out += ["", title] + [f"  {name}: {line}" for name, line in rows]
    return out


TOPICS = {"skills": _skills_topic, "design": _design_topic, "tour": _tour_topic}


def command_guide(oc_root: Path, name: str | None = None) -> int:
    if name is not None:
        topic = name.lower().removeprefix("olivercode ").strip()
        if not topic:
            print("Usage: olivercode guide [NAME]")
            return 1
        if topic in TOPICS:
            print("\n".join(TOPICS[topic](oc_root)))
            return 0
        found = explain(oc_root, name)
        if name.lower().removeprefix("olivercode ").strip() == "status":
            found.append("Status steps\n" + "\n".join(f"  {step}" for step in status_steps(oc_root)))
        if not found:
            print(f"Error: nothing named '{name}' is a command, gate, guard, job or skill. Run `olivercode guide` for the list.")
            return 1
        print("\n\n".join(found))
        return 0
    for line in plain_guide(oc_root):
        print(line)
    return 0
