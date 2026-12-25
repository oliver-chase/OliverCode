# OliverCode

OliverCode is a harness for Claude Code. It runs Claude Code headless on your signed-in subscription, with no API key and no per-token billing, and each run ends with the repo's own validation. It gives every project the same shared instructions, skills, commit gates and repository checks, and each project keeps its own code and configuration.

## What it is for

OliverCode is for changing software with agents so that each job is changed whole, in any repo, and the system gets smaller and clearer as it gets more capable. Every stage follows five rules, which `scripts/lib/standard.py` states once and the builder, reader and audit all follow.

| Stage | What it does |
| --- | --- |
| Plan | Files one story for the whole job, at or below size M, or an epic of stages above it. Large work states a short plan first |
| Build | A fresh session finds every place that does the job, changes them together and proves what can do harm |
| Read | A second fresh session checks the change against the story and the rules before it lands. Medium and larger changes and changes to risky paths get this reader; a small routine change is checked by the validation and the commit gates |
| Audit | Maps each job to the places that do it, groups the confirmed findings by root cause on a whole-target audit, and files one rewrite for each scattered job. A whole-repo audit includes the cut pass |

## How work runs

You say what you want in one thread, and each request becomes a story on the repo's board. One story covers a whole job and names its files. Closing a story sets its card to Complete, and for issues opened or closed on GitHub, the optional board workflows that the [setup guide's board step](docs/SETUP.md#45-board) turns on keep the board current.

`olivercode drain REPO` works a repo's open stories in priority order. For each one, a script with no model picks the story, sets up a clean worktree and picks the model for the story's size. A fresh headless Claude session builds it, commits, and stops. The runner then validates the commit, lands it on the repo's release branch, logs the story and closes it. A fresh reviewer checks medium and larger changes against the story. `olivercode where` shows what is building and what has landed. The release branch and how a release is cut are in [docs/VERSIONING.md](docs/VERSIONING.md).

A drain stops starting work after 100 US dollars of spend at API prices, or the cap you set, and waits for your word. For heads down work, give a drain hours and the repos, and it works them in the order you name them. You can also say heads down in a chat, and the run asks its questions there. With no chat open, the questions wait in the owner queue and the report. `olivercode stop` ends every run without you and `olivercode resume` lets them start again, or with a repo named, lifts only that repo's stop. When a chat starts a heads down run with `--autonomous`, the run answers each owner question that has a recommendation with that recommendation, except owner-only ones, and holds the story of any other question.

| Say | It covers | What runs underneath |
| --- | --- | --- |
| heads down | Start, stop or give a new cap to a run of queued stories | `olivercode drain`, which a chat runs for you |
| where are we | What is building, what landed, what is next, what needs you, today's spend and any problem the last check found | `olivercode where` |
| role read | Before a story is written for an ask that names a goal or spans jobs, one fresh agent (`read-roles`) reads it against the repo's goal and job map, and post one decision brief on the story | The backlog skill's step 3, with `scripts/lib/brief.py` building the facts file |
| do a cut | Reports code, tests and settings the repo no longer needs, with the evidence counted, and files each confirmed cut on its story. It removes nothing unless you say "audit and fix" | The `audit` skill's cut pass, which also answers everyday size questions such as "how could this repo be smaller" |

## What it guards

Commit gates refuse secrets, personal data and any change not tied to a story. Tool guards refuse unsafe commands, unsafe pushes and GitHub spend past the shared budget. Health checks confirm the gates still run in OliverCode and in each adopted repo. Failures are reported and never turned silently into a gate or an issue edit. You decide production deploys, payments, credentials and the rules files, and the runner leaves those to you.

## Install and use

Clone the public repository, or fork it on GitHub and clone your fork. OliverCode runs on macOS and Linux with `git`, `bash`, `python3` 3.12 or newer, `gh` and the Claude Code CLI (`claude`), signed in.

```bash
mkdir -p ~/Developer/Repos && cd ~/Developer/Repos
git clone <repo-url-or-fork-url> OliverCode
cd OliverCode
python3 scripts/olivercode install
```

Or say "Set this up for me." in Claude Code, and Claude installs OliverCode, registers your repos and checks that the gates block. The install command links `CLAUDE.md`, `VOICE.md`, `DESIGN.md` and the skills into `~/.claude`, and it backs up anything it replaces. It is safe to run again. It also links `CLAUDE.md` into every Claude Code session on the machine, and the agents it governs merge stories without asking, so read `CLAUDE.md` and [`docs/RULES.md`](docs/RULES.md) first. For a copy with no history, `python3 scripts/qa/leak_scan.py --release DIR` writes one.

From a project folder, bootstrap adds the managed project files, and sync-hooks installs the current hooks in each repo that needs them. Discover lists your repos, and health checks the installation. Machine paths go in `olivercode.local.json`, which is gitignored, so copy the example file to start.

### Commands

`--help` gives the arguments. `maintain` and `gh-limit` take `--schedule` and `--unschedule` to install and remove their launchd job.

| Job | Commands |
| --- | --- |
| Install and update | `olivercode install`, `olivercode uninstall`, `olivercode update`, `olivercode bootstrap`, `olivercode sync-hooks`, `olivercode place`, `olivercode clean`, `olivercode worktree`, `olivercode commit-check` |
| Check a machine or a repo | `olivercode health`, `olivercode maintain`, `olivercode limits`, `olivercode never-ship` |
| Run and land work | `olivercode drain`, `olivercode stop`, `olivercode resume`, `olivercode where`, `olivercode watch`, `olivercode report`, `olivercode land`, `olivercode promote`, `olivercode wip`, `olivercode validated` |
| Backlog and boards | `olivercode backlog-setup`, `olivercode board fit`, `olivercode gh-limit` |
| Owner and decisions | `olivercode owner`, `olivercode gap` |
| Fleet and policy | `olivercode discover`, `olivercode policy` |
| Orientation | `olivercode guide` |

## Documentation

| Document | Purpose |
|---|---|
| [`docs/SETUP.md`](docs/SETUP.md) | Setup, removal and troubleshooting |
| [`docs/REFERENCE.md`](docs/REFERENCE.md) | Folder structure, maintenance and run costs |
| [`docs/VERSIONING.md`](docs/VERSIONING.md) | How the version moves and a release is cut |
| [`CHANGELOG.md`](CHANGELOG.md) | What each release changed |
| [`docs/RULES.md`](docs/RULES.md) | Standing rules and project lifecycle. The five rules above live in `scripts/lib/standard.py` |
| [`docs/BUILDER-RULES.md`](docs/BUILDER-RULES.md) | The working rules a builder follows, written into each project |
| [`docs/CONTRACT.md`](docs/CONTRACT.md) | Required project shape |
| [`docs/GATES.md`](docs/GATES.md) | Gate list and enforcement scope |
| [`docs/VOICE.md`](docs/VOICE.md) | Writing rules |
| [`docs/DESIGN.md`](docs/DESIGN.md) | Design standard for visual work |
| [`docs/AUDIT-ACCEPTED.md`](docs/AUDIT-ACCEPTED.md) | Audit findings the owner accepted |
| [`docs/SYSTEM-MAP.md`](docs/SYSTEM-MAP.md) | How the system works and the tests that guard it |
| [`docs/SHARING.md`](docs/SHARING.md) | Whether the repository can be shared |
| [`docs/PRODUCT.md`](docs/PRODUCT.md) | OliverCode's product brief: purpose, goal, metric and users |
| [`skills/INDEX.md`](skills/INDEX.md) | Skill catalog |

## License

MIT, in [`LICENSE`](LICENSE).
