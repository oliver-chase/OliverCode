"""`olivercode guide`: how work runs, the first steps and every command grouped by the job it does, one plain line each, in COMMAND_SETS's own order and grouping.
`olivercode guide NAME` says what one command, gate, guard, job or skill does and where it lives, read from the command table, docs/GATES.md, the hooks' docstrings and the skills' descriptions so it cannot drift; `guide tour` lists all of them (#1674, #1747)."""

from __future__ import annotations

import re
from pathlib import Path

from lib import launchd, local_config
from lib.cli import COMMANDS, spend_cap_words, first_sentence
from lib.skills_catalog import skill_dirs

# How work runs, printed first (#972). cmd_install's introduction quotes THREAD_LINE.
HOW_WORK_RUNS = (
    "You work in Claude Code normally: exploration, strategic conversation, planning, debugging and paired coding remain interactive.",
    "You ask for the change in chat and Claude files the story on the repo's board and tells you its number, apart from a small one-file change, which it commits directly. `olivercode drain` builds only filed stories.",
    "The queue entry point, `olivercode drain REPO`, starts isolated Claude Code worktrees, runs validation and safely lands or reports blocked work.",
    "Ask where are we, and Claude shows what is building, what landed, the next story, what needs you and today's spend.",
)

THREAD_LINE = "The thread that started a run is the one to steer it. Asking where are we in any thread reads it at no token cost."

# Heads down, printed once in the habits below and once as the tour's mode line, so the guide, the first install and the tour agree (#1746).
def heads_down() -> str:
    return ("Say heads down to have queued stories worked on their own for a set time or until none is left, with each that passes pushed. "
            "Name hours, a dollar cap, a goal, other repos or none of these. Say stop or run `olivercode drain --stop` to end it. "
            f"Spending is at API prices and stops at {spend_cap_words()} unless you name a cap or say no cap; a goal run has it too.")


HEADS_DOWN = heads_down()

# The habits that keep OliverCode cheap, printed by the guide and by the first install's introduction, one line each (#991).
USING_IT_WELL = (
    "Use interactive Claude Code for thinking and collaboration; delegate explicitly when you want OliverCode to take responsibility for execution.",
    "Describe the outcome, constraints and what done looks like; OliverCode builds from that without needing the steps.",
    "Say what the story depends on; OliverCode builds only the stories on its board that are Ready.",
    "Keep owner decisions for genuine trade-offs, permissions, production actions and ambiguous requirements.",
    HEADS_DOWN,
)

# An example of one story from the first thread to the landed commit, printed after how it works.
EXAMPLE = (
    "1. You tell Claude Code: \"The export button times out on large reports.\" You talk it through in chat; nothing is queued.",
    "2. You ask Claude to fix it. Claude files the story on the repo's board and names its number, say 42.",
    "3. olivercode drain REPO: one headless builder claims the story, builds in its own worktree, runs the repo's validation and lands the commit.",
    "4. where are we shows it building, then landed. A step only you can take appears in olivercode owner list.",
    "5. When it lands you get the commit, the checks run and the cost in the story comment. If it stops, the comment says why and the card is on Backlog.",
)

# The commands by what the owner wants to do. Every command the launcher lists appears once.
COMMAND_SETS = (
    ("Install and keep things up to date", "install · uninstall · update · bootstrap · sync-hooks"),
    ("Check and maintain your setup", "health · maintain · limits · place · clean · repos · policy · never-ship"),
    ("Build and deliver work",
     "drain · stop · resume · where · watch · land · wip · validated · worktree"),
    ("Manage stories and boards", "backlog-setup · board fit · gh-limit"),
    ("Keep track of work", "owner · found · report"),
    ("Releases and documentation", "commit-check · promote · guide"),
)
# One line on what each setting in olivercode.local.json does. The guide tests fail for a setting the code reads that has no line here.
SETTING_LINES = {
    "addAllowRules": "False keeps install from adding the session tools to permissions.allow; rules an earlier install added stay",
    "allowOutside": "Checkouts that `olivercode place` allows to stay outside repoRoot",
    "autoCompactWindow": "The context size Claude Code summarizes a chat against, which install writes to ~/.claude/settings.json; 250000 by default",
    "clearToolCaches": "Tool caches (npm, pip, brew) the daily job clears once over 2 GB",
    "contrastComments": "True refuses a Write or Edit that adds a comment with contrast framing; off by default",
    "dailyCapDollars": "The day's spend at API prices past which a chat is warned once",
    "dailyRepoChanges": "Lets the daily job fast-forward and commit in adopted repos, file their repair stories and change their GitHub setting and description",
    "designFile": "Your own design file, linked as ~/.claude/DESIGN.md",
    "engineBranch": "The branch of OliverCode whose stories start from and land on this install",
    "excludedRepos": "Repos under repoRoot `olivercode repos` excludes; update and maintain leave them unmentioned",
    "fixedLimits": "Pinned limits (maxBuilders, validationTurns) a run may not adjust",
    "handoffSummaries": "Auto compactions before a chat younger than a day is asked for a handoff; 5 by default",
    "includedRepos": "Repos under repoRoot `olivercode repos` includes",
    "maxBuilders": "How many builders run at once on this machine; unset, it sizes itself",
    "maxHelpers": "How many helpers one chat runs at once",
    "neverShip": "Terms (a company name, say) no commit or validation may let into a file of any repo",
    "notifications": "False keeps a drain's macOS notice from sending; on by default",
    "organizationNames": "Company names the portability check looks for, when no org config file names them",
    "otherDeviceOwners": "GitHub accounts whose repos belong on another device, so cloning one here is refused",
    "otherDeviceRepos": "Repos that belong on another device, so cloning one here is refused",
    "privateRepos": "Your private repos, which health checks and sync-hooks reach outside repoRoot",
    "repairIncluded": "Whether the owner said, in `olivercode repos`, to bring every included repo to a working state",
    "repoRoot": "The one folder that holds every repo, worktree and backup",
    "rescuedDays": "Days a rescued patch is kept before prune removes it; unset, rescued patches are kept",
    "sonnetSubagents": "True keeps subagents on Sonnet: refuses another model you did not name and adds Sonnet to an untyped one; off by default",
    "scanOutside": "The only folders outside the repo root that `olivercode place` reads for strays; none by default",
    "skillsRoot": "Your personal skills folder, which health checks",
    "statusBand": "False keeps install and update from adding the status band mod to env.CLAUDE_CODE_PLUGIN_DIRS; on by default",
    "timeZone": "The time zone that times print in",
    "validationTurns": "How many validations run at once; unset, it sizes itself",
    "voiceFile": "Your own voice file, linked as ~/.claude/VOICE.md",
    "watchRoots": "The folders the write guard refuses loose files and scratch names in; none by default, so it refuses nothing",
    "workRoot": "The one folder for files that are not part of a repo (default `_work` inside the repo root)",
}
# One line for each mode a user asks for by words in a chat: what it does and how to ask.
MODE_LINES = {
    "heads down": HEADS_DOWN,
    "audit and fix": "Say audit and fix to have an audit fix what it files, where an audit of a whole repo otherwise stops at the report and the filed issues",
    "stop": "Say stop with a request made in the middle of a task to change the order of work, which a new request otherwise joins without reordering",
    "do this first": "Say do this first with a mid-task request to move it ahead of the other work",
    "drop that": "Say drop that in the middle of a task to take that work out of the order",
}


def skill_triggers(oc_root: Path) -> list[tuple[str, str]]:
    """Each (skill, what it does and the phrases that load it) pair from the skills' own descriptions, sorted by name."""
    rows = []
    for md in (d / "SKILL.md" for d in skill_dirs(oc_root / "skills")):
        m = re.search(r"^description:\s*(.*?)(?=^\w[\w-]*:|^---)", md.read_text(encoding="utf-8"), re.S | re.M)
        if m:
            text = " ".join(m.group(1).strip().lstrip(">|-").strip().strip("\"'").split())
            sentences = [s.strip().rstrip(".") + "." for s in re.split(r"(?<=\.)\s+", text) if s.strip()]
            trigger = next((s for s in sentences[1:] if s.lower().startswith(("trigger", "use when", "use it when"))), "")
            rows.append((md.parent.name, " ".join(filter(None, (sentences[0] if sentences else "", trigger)))))
    return rows


def gate_rows(oc_root: Path) -> list[tuple[str, str]]:
    """Each (gate, what it blocks) row of the tables headed "Gate | What it blocks" in docs/GATES.md, in the order the file lists them."""
    gates = oc_root / "docs" / "GATES.md"
    rows: list[tuple[str, str]] = []
    in_gates = False
    for line in gates.read_text(encoding="utf-8").splitlines() if gates.is_file() else []:
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not line.startswith("|"):
            in_gates = False
        elif cells[:2] == ["Gate", "What it blocks"]:
            in_gates = True
        elif in_gates and not set(cells[0]) <= set("-:"):
            rows.append((cells[0], cells[1]))
    return rows


def _guard_files(oc_root: Path) -> list[tuple[str, Path]]:
    """Each (guard, file) pair: the guard hooks and the main checkout guard."""
    files = [(p.stem, p) for p in sorted((oc_root / "scripts" / "hooks").glob("*guard.py"))]
    return [*files, ("main_checkout_guard", oc_root / "scripts" / "lib" / "main_checkout.py")]


def guard_rows(oc_root: Path) -> list[tuple[str, str]]:
    """Each (guard, what it does) pair from the guards' own docstrings."""
    rows = []
    for name, path in _guard_files(oc_root):
        text = re.sub(r"^Claude Code [^:]*:\s*|\s*\(#\d+\)", "", first_sentence(_doc_first(path)))
        rows.append((name, text[:1].upper() + text[1:]))
    return rows


LIVES_AS = {"board": "intake"}  # `board fit` is the launcher's call to intake.command_fit, so no cmd_board.py or command_board exists


def _lives(oc_root: Path, name: str) -> str:
    word = name.split()[0]
    stem = LIVES_AS.get(word, word.replace("-", "_"))
    for cand in (f"cmd_{stem}.py", f"cmd_{stem.replace('_', '')}.py", f"{stem}.py"):
        if (oc_root / "scripts" / "lib" / cand).is_file():
            return f"scripts/lib/{cand}"
    for path in sorted((oc_root / "scripts" / "lib").glob("*.py")):  # the module whose command_ function the launcher dispatches to
        if re.search(rf"^def command_{stem}\(", path.read_text(encoding="utf-8"), re.M):
            return f"scripts/lib/{path.name}"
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
    for job in launchd.install_jobs():
        if job.command == key:
            out.append(f"Scheduled job: {job.summary}, {job.when}. `olivercode {key} --schedule` installs it through launchd and `--unschedule` removes it. It starts no model.")
    for skill, text in skill_triggers(oc_root):
        if skill == key:
            out.append(f"Skill: {skill}\n  {text}\n  Lives in skills/{skill}/SKILL.md")
    for row in gate_rows(oc_root):
        if row[0].lower() == key:
            out.append(f"Gate: {row[0]}\n  Blocks: {row[1]}\n  Lives in docs/GATES.md, and its script under core/hooks/")
            break
    for (name, path), (_, text) in zip(_guard_files(oc_root), guard_rows(oc_root)):
        if key.replace("-", "_") in (name.replace("-", "_"), name.replace("-", "_").removesuffix("_guard")):
            out.append(f"Guard: {name}\n  {text}\n  Lives in {path.relative_to(oc_root)}")
            break
    return out


def status_steps() -> list[str]:
    """How to follow your work with no terminal. Install's closing lines, the adoption skill, the tour and `olivercode guide status` all print these."""
    return [
        'Ask "where are we" in the chat. It says what is building, what landed, the next story, what needs you and today\'s spend.',
        "Or open the repo's Issues on GitHub, sort by recently updated, and switch between open and closed.",
    ]


def plain_guide(oc_root: Path) -> list[str]:
    """The guide, short enough to read in a few minutes. The long parts live behind `olivercode guide skills` and `guide design`."""
    from lib import placement, repo_state  # loaded here, since no other topic needs the fleet code
    adopted = [p for p in repo_state.repos_under_root(placement.config().root, oc_root) if (p / "QUALITY_BASELINE.md").is_file() and not placement.is_worktree(p)]
    count = len({p.resolve() for p in [*local_config.private_repos().values(), *adopted]})  # a listed repo that is also adopted counts once
    out = ["OliverCode", "",
           "OliverCode lets you hand Claude Code work to complete on its own. You keep working normally, and OliverCode runs delegated work, checks it and gets it across the finish line.", "",
           "How work runs"] + [f"  {sentence}" for sentence in HOW_WORK_RUNS] + [f"  {THREAD_LINE}", "",
           "Getting started",
           f"  {count} project{'' if count == 1 else 's'} connected." if count else '  No projects are connected yet. Say "Set up OliverCode" in Claude.',
           "  Run `olivercode health` to check that everything is working.",
           "  To hand off work, run `olivercode drain REPO` to work through a repo's queue.", ""]
    out += ["An example"] + [f"  {line}" for line in EXAMPLE] + ["", "Using it well"] + [f"  {habit}" for habit in USING_IT_WELL]
    out += ["", "Commands"]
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
        ("Following your work", [("ways", " ".join(status_steps()))]),
        ("Commands", [(cmd.split()[1], first_sentence(desc) + (f"\n      {cmd}" if len(cmd.split()) > 2 else "")) for cmd, desc in COMMANDS]),
        ("Skills", skill_triggers(oc_root)),
        ("Modes, and how to ask for each", [(name, line) for name, line in MODE_LINES.items()]),
        ("Scheduled jobs", [(job.command, f"{job.summary}, {job.when}. `olivercode {job.command} --schedule` turns it on") for job in launchd.install_jobs()]),
        ("Gates, with what each blocks", [(name, first_sentence(text)) for name, text in gate_rows(oc_root)]),
        ("Guards", guard_rows(oc_root)),
        ("Settings in olivercode.local.json",
         [(f"{key} ({'saved' if key in saved else 'default'})", SETTING_LINES.get(key, "")) for key in sorted(local_config.DEFAULTS) if key != "engineBranch" or local_config.is_maintainer()]),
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
        if topic == "status":
            found.append("Status steps\n" + "\n".join(f"  {step}" for step in status_steps()))
        if not found:
            print(f"Error: nothing named '{name}' is a command, gate, guard, job or skill. Run `olivercode guide` for the list.")
            return 1
        print("\n\n".join(found))
        return 0
    for line in plain_guide(oc_root):
        print(line)
    return 0
