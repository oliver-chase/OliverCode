# Changelog

Each section is one release, written by hand in the release commit (`docs/VERSIONING.md`).

## 3.1.0 - 2026-12-16

This release makes the test suite faster, fixes the iCloud sync check and lets the fresh reader see each new test function. It is a MINOR release: nothing is removed and no command changes.

### Faster tests

Eight test files drop about 330 spare candidate tests and empty test classes are removed too. The eight files now run in about 89 seconds, down from about 220.

### iCloud sync check

Documents and Desktop count as synced only when iCloud manages them.

### New-test list for the reader

The fresh reader's brief lists each new test function that a diff adds.

## 3.0.0 - 2026-12-15

This release streamlines the command set around `drain`, consolidates status and health, and simplifies fleet management. Nine commands are removed with upgrade notes for each. The focus shifts to headless story work and clearer owner decisions.

### Drain for headless work

`olivercode drain REPO` now handles all headless story work. It picks stories in priority order, runs each in a fresh session in its own worktree, validates the commit, lands it, logs the story and closes it. `olivercode stop` and `olivercode resume` control drain runs by repo. `olivercode where` shows what is building and what has landed, and `olivercode watch` monitors a drain run's progress. This consolidates `olivercode run`, `olivercode dispatch` and the story queueing from `olivercode queue`.

### Fresh reader review

A fresh reviewer session checks medium and larger changes against the story and the builder's rules before the commit lands. Reviewers run in the same worktree as the builder left it, with no cost between rounds.

### Owner queue and decisions

`olivercode owner` lists decisions and open questions that only the owner can answer. It replaces `olivercode decisions` and shows the same exact words the owner used to record each decision. `olivercode update`, `olivercode health` and `olivercode maintain` print only the decisions the owner must make, each with a recommendation.

### Validation and status

`bash scripts/validate.sh` now runs all validation checks in one pass, including what used to be `olivercode docs-check`. `olivercode health` checks the installation and each repo in the fleet, and no longer needs a separate `olivercode conform` run. The status band shows each drain run by repo and its latest status.

### Board and backlog

`olivercode board fit` manages each story's Related links where files overlap. `olivercode backlog-setup` sets the board up once; there is no `olivercode board sync`, `olivercode board groom` or `olivercode gated`.

### Fleet and policy

`olivercode discover --register` finds repos and adds them to the fleet in one step. The initialization is now part of `olivercode bootstrap` and `olivercode sync-hooks`, which no longer need a separate `olivercode init-fleet` or `olivercode fleet-sync` run first.

### Version and release

The owner sets the version by hand in the release commit, using `docs/VERSIONING.md` as the guide. `olivercode promote` cuts the release; there is no `olivercode version-cut` command.

### Removed commands

| Command | What it did | Upgrade |
|---------|-----------|---------|
| `olivercode run` | Run headless on a single task | Use `olivercode drain REPO` to work all stories in one repo |
| `olivercode dispatch` | Dispatch headless on board stories | Use `olivercode drain REPO` to work all stories in one repo |
| `olivercode queue` | Queue stories for work | Use `olivercode drain REPO --hours H` for heads down work, or `olivercode stop` and `olivercode resume` to pause and restart a run |
| `olivercode decisions` | Show the owner's decisions | Use `olivercode owner` to see decisions and open questions |
| `olivercode docs-check` | Check documentation | Use `bash scripts/validate.sh` which now runs all checks including docs |
| `olivercode version-cut` | Cut a version | The owner sets the version by hand in the release commit, using `docs/VERSIONING.md` as the guide |
| `olivercode gated` | Manage the board with gates | There is no `olivercode gated`; `olivercode board fit` handles Related links |
| `olivercode init-fleet` | Initialize a fleet | Use `olivercode bootstrap` and `olivercode discover --register` |
| `olivercode fleet-sync` | Sync fleet repos | Use `olivercode sync-hooks` to sync hooks in all registered repos |

## 2.0.0 - 2026-11-23

This release covers 15 to 23 November. One entry per capability describes what it does now.

### Commit gates
Every commit passes the secret, PII, owner-identifier and story-reference gates; the voice gate warns but never blocks, and `olivercode commit-check` runs the message gates on a draft before the commit. The hooks are written in `core/hooks/` and built by `scripts/build-hooks.py`.

### Hook guards
Session guards check each tool call for placement, policy, memory, model, reset, archived content and GitHub use. Each guard has a test file in `tests/`, and every denial and hook run is logged.

### Limits and versions
`docs/LIMITS.json` holds one ceiling for the repo's tracked line count, and a warning appears if the count exceeds it. `VERSION` and this changelog move by hand in the release commit (`docs/VERSIONING.md`).

### Validation queue
`scripts/validate.sh` runs its checks through a queue, records how long each takes and reuses results already validated for the same tree, so a repeat run and a push cost little.

### Landing
`olivercode land` puts a story on main from its own worktree. Push approval, saved work in progress and the main-checkout guard protect unlanded work, and an update keeps local learning and user state.

### Owner queue
Steps only the owner can take, recorded decisions and activity from outside authors reach one queue that `olivercode owner` shows.

### Headless runner
`olivercode drain REPO` works a repo's queued stories in agent loops in isolated worktrees, starting builders while the machine has room. A fresh reader reviews each result, and the run lands the commit or reports why it is blocked. `olivercode drain REPO --hours H` runs a heads down pass for a set time, `--cap` sets its dollar limit, and `olivercode watch` shows each run's progress.

### Board and story queue
`olivercode board` keeps the backlog current from one shared local copy of the board, and `olivercode board fit` adds a Related line for each open story whose Files area overlaps a new story body. Story writes wait in a queue while GitHub is busy and go out when it frees. Automatic filers write candidates for the owner to promote, and the intake and repair jobs file stories.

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
