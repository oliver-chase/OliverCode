# OliverCode

OliverCode is a harness for Claude Code. It runs Claude Code headless on your signed-in subscription, with no API key and no per-token billing, and each run ends with the repo's own validation. It gives every project the same shared instructions, skills, commit gates and repository checks, and each project keeps its own code and configuration.

## How work runs

You say what you want in one thread, and each request becomes a story on the repo's board. Keep a story small and name its files. Closing a story sets its card to Complete, and for issues opened or closed on GitHub, the board workflows in [the setup guide](docs/SETUP.md#board-workflows-are-set-at-install) keep the board current.

`olivercode drain REPO` works a repo's open stories in priority order. For each one, a script with no model picks the story, sets up a clean worktree and picks the model for the story's size. A fresh headless Claude session builds it, commits, and stops. The runner then validates the commit, lands it on the repo's release branch, logs the story and closes it. A fresh reviewer checks medium and larger changes against the story. `olivercode watch` shows what is building and what has landed. The release branch and how a release is cut are in [docs/VERSIONING.md](docs/VERSIONING.md).

A drain stops starting work after 100 US dollars of spend at API prices, or the cap you set, and waits for your word. For heads down work, give a drain hours and the repos, and it works them in the order you name them. You can also say heads down in a chat, and the run asks its questions there. With no chat open, the questions wait in the owner queue and the report.

## What it guards

Commit gates refuse secrets, personal data and any change not tied to a story. Tool guards refuse unsafe commands, unsafe pushes and GitHub spend past the shared budget. Health checks confirm the gates still run in OliverCode and in each adopted repo. Failures are reported and never turned silently into a gate or an issue edit. You decide production deploys, payments, credentials and the rules files, and the runner leaves those to you. The gate list is in the table below.

## Install and use

Clone the public repository, or fork it on GitHub and clone your fork. OliverCode runs on macOS and Linux with `git`, `bash`, `python3` 3.12 or newer and `gh`.

```bash
mkdir -p ~/Developer/Repos && cd ~/Developer/Repos
git clone <repo-url-or-fork-url> OliverCode
cd OliverCode
python3 scripts/olivercode install
```

Or say "Set this up for me." in Claude Code, and Claude installs OliverCode, registers your repos and checks that the gates block. The install command links `CLAUDE.md`, `VOICE.md`, `DESIGN.md` and the skills into `~/.claude`, and it backs up anything it replaces. It is safe to run again. It also links `CLAUDE.md` into every Claude Code session on the machine, and the agents it governs merge stories without asking, so read `CLAUDE.md` and [`docs/RULES.md`](docs/RULES.md) first. For a copy with no history, `python3 scripts/qa/leak_scan.py --release DIR` writes one.

From a project folder, bootstrap adds the managed project files, and sync-hooks installs the current hooks in each repo that needs them. Discover lists your repos, and health checks the installation. Machine paths go in `olivercode.local.json`, which is gitignored, so copy the example file to start.

### Commands

This table lists every command by its job. `--help` gives the arguments. `maintain` and `gh-limit` take `--schedule` and `--unschedule` to install and remove their launchd job.

| Job | Commands |
| --- | --- |
| Install and update | `olivercode install`, `olivercode uninstall`, `olivercode update`, `olivercode bootstrap`, `olivercode sync-hooks`, `olivercode place`, `olivercode clean`, `olivercode worktree`, `olivercode commit-check` |
| Check a machine or a repo | `olivercode health`, `olivercode maintain`, `olivercode limits` |
| Run and land work | `olivercode drain`, `olivercode watch`, `olivercode land`, `olivercode promote`, `olivercode wip`, `olivercode validated` |
| Docs | `olivercode docs-check` |
| Backlog and boards | `olivercode backlog-setup`, `olivercode board fit`, `olivercode gh-limit` |
| Owner and decisions | `olivercode owner` |
| Fleet and policy | `olivercode discover`, `olivercode policy` |
| Orientation | `olivercode guide` |

## Documentation

| Document | Purpose |
|---|---|
| [`docs/SETUP.md`](docs/SETUP.md) | Setup, removal and troubleshooting |
| [`docs/REFERENCE.md`](docs/REFERENCE.md) | Folder structure, maintenance and run costs |
| [`docs/VERSIONING.md`](docs/VERSIONING.md) | How the version moves and a release is cut |
| [`CHANGELOG.md`](CHANGELOG.md) | What each release changed |
| [`docs/RELEASE-NOTES.md`](docs/RELEASE-NOTES.md) | Commits waiting for the next promotion |
| [`docs/RULES.md`](docs/RULES.md) | Standing rules and project lifecycle |
| [`docs/CONTRACT.md`](docs/CONTRACT.md) | Required project shape |
| [`docs/GATES.md`](docs/GATES.md) | Gate list and enforcement scope |
| [`docs/VOICE.md`](docs/VOICE.md) | Writing rules |
| [`docs/DESIGN.md`](docs/DESIGN.md) | Design standard for visual work |
| [`docs/AUDIT-ACCEPTED.md`](docs/AUDIT-ACCEPTED.md) | Audit findings the owner accepted |
| [`docs/SYSTEM-MAP.md`](docs/SYSTEM-MAP.md) | Map of each folder and the tests that guard it |
| [`docs/BACKLOG.md`](docs/BACKLOG.md) | Review marker for the GitHub Project backlog |
| [`docs/SHARING.md`](docs/SHARING.md) | Whether the repository can be shared |
| [`skills/INDEX.md`](skills/INDEX.md) | Skill catalog |

## License

MIT, in [`LICENSE`](LICENSE).
