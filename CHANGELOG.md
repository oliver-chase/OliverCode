# Changelog

Each section is one release, written by hand in the release commit (`docs/VERSIONING.md`).

## 2.0.0 - 2026-11-23

This release covers 15 to 23 November. One entry per capability describes what it does now.

### Commit gates
Every commit passes the secret, PII, owner-identifier, story-reference and voice gates, and `olivercode commit-check` runs the message gate on a draft before the commit. The hooks are written in `core/hooks/` and built by `scripts/build-hooks.py`.

### Hook guards
Session guards check each tool call for placement, policy, memory, model, reset, archived content and GitHub use. Each guard has an eval file with passing and failing cases, and every denial and hook run is logged.

### Limits and versions
`docs/LIMITS.json` holds one limit per file kind, and a file over its limit raises a warning. `VERSION` and this changelog move by hand in the release commit (`docs/VERSIONING.md`).

### Validation queue
`scripts/validate.sh` runs its checks through a queue, records how long each takes and reuses results already validated for the same tree, so a repeat run and a push cost little.

### Landing
`olivercode land` puts a story on main from its own worktree. Push approval, saved work in progress and the main-checkout guard protect unlanded work, and an update keeps local learning and user state.

### Owner queue
Steps only the owner can take, recorded decisions and activity from outside authors reach one queue that `olivercode owner` shows.

### Headless runner
`olivercode drain REPO` works a repo's queued stories in agent loops in isolated worktrees, starting builders while the machine has room. A fresh reader reviews each result, and the run lands the commit or reports why it is blocked. `olivercode drain REPO --hours H` runs a heads down pass for a set time, `--cap` sets its dollar limit, and `olivercode watch` shows each run's progress.

### Board and story outbox
`olivercode board` keeps the backlog current from one shared local copy of the board, and `olivercode board fit` adds a Related line for each open story whose Files area overlaps a new story body. Story writes wait in an outbox while GitHub is busy and go out when it frees, and automatic filers write candidates for the owner to promote, so no scheduled job or hook files a story directly.

### Lessons and owner rules
Lessons are captured, checked for coverage and flagged when a rule has no gate. Owner rules carry the gate or skill that enforces them and decide what the queue accepts.

### Audit and backlog skills
The audit skill reads findings, modes and ledgers and checks the docs against the code. The backlog skill counts open stories, checks each story for its evidence and sweeps the board for gaps.

### Install and private split
`olivercode install` links the rules and skills into `~/.claude` and adds the hooks, and `olivercode sync-hooks` converges the hooks of the private and adopted repos. Owner data stays in a private home, and the commit gates' PII and owner-identifier checks keep the engine free of it.

### Health and schedules
`olivercode health` checks each machine's Claude Code hooks, skill links, voice copies, repo standards, remotes and file sizes. `olivercode maintain` repairs what is safe, and `olivercode maintain --schedule` runs it daily. `olivercode watch` shows the last landings.

### Launcher and CI
`scripts/olivercode` registers every command, and framework CI runs the checks on each push.

### Docs
`README.md`, `CLAUDE.md` and the documents under `docs/` describe the system as it now stands, with the rules in `docs/RULES.md`, the gates in `docs/GATES.md` and the versions in `docs/VERSIONING.md`.
