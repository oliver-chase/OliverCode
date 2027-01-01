# Changelog

Each section is one release, written by hand in the release commit (`docs/VERSIONING.md`).

## 3.4.0 - 2027-01-01

A stricter audit, safer guards and a smaller, tidier engine. Upgrade: run `olivercode update`.

### One audit command

An audit takes a target and a focus and runs one command, in a chat and in an unattended run. It reads every file, judges the system as a whole, and every finding passes a fresh checker before it is filed. Findings that need your decision are held for you. An audit closes only when every step ran, and it keeps every finding until it has a story or a reason.

### A steadier screens audit

The screens audit reaches every screen, waits for late controls, stops on time and reports only real faults. It names what its limits skipped, and names Chrome when Chrome is missing.

### Guards protect more of your work

A checkout, restore or clean that would erase uncommitted work is refused, and so is a push that would overwrite a remote commit the clone has not fetched. A commit that adds code needing OliverCode is refused with the fix. The privacy gates now read a repo's own hook files, and validation checks every tracked file for personal ones, so a hook file holding a home path or an owner name is blocked at its next commit.

### Fixes are checked before they land

A builder reproduces a fault before it repairs it. A story closes only on a commit whose subject ends in its number, and every story a run files passes the same check as one filed in chat.

### Less to maintain

Install, health and maintenance do each job once, daily maintenance prints only a step that needs a decision, and each shared rule lives in one place. A repo OliverCode set up pushes on a computer that has no OliverCode. The tests also pass on a machine that keeps Maven in a system folder.

## 3.3.1 - 2026-12-31

An audit that opens your app and presses every button, findings that cannot be dropped, and unattended runs that keep moving. Upgrade: run `olivercode update` from any earlier version. On the first public version, from July 2026, the first run stops with an error, and a second run finishes the update. To use the screens audit in a repo with an app, set `screenApp` in its backlog config to the command that starts the app on made-up data.

### Audit the screens

Say "audit the screens" and OliverCode starts the app on made-up data, presses every control once and records what each one did. It types into every field, leaves the screen each way and restarts the app, and names any text or saved data that was lost. It measures each screen at five widths in light and dark, and lists the font sizes, repeated parts, pop-ups and any control the keyboard cannot reach. It also makes a save fail, cuts the connection and opens damaged, empty and very large data, and names each failure the app hides. It prints a table of what is wrong before it files anything. A full audit runs the same step.

### A finding stays open until it is settled

`olivercode found add` records a finding when it is stated, and `found done` closes it with a story number or a reason. A session is reminded of its open findings before it ends, and an unattended build saves what it finds outside its own story.

### Waiting stories stay put

A story filed to wait carries the `held-in-backlog` label, and no run builds it until the label is removed.

### Unattended runs recover sooner

A finished repo is looked at again every 10 minutes while another repo builds. A story stopped by a machine fault returns to Ready once a newer commit lands, unless another hold stands. A story claimed again in the same run keeps its builder.

### An update repairs the repos you included

With `repairIncluded` on, `olivercode update` syncs the hooks of every repo you included. Before this release the sync failed on each one and left its old hooks in place.

## 3.3.0 - 2026-12-31

Safer unattended builds, quieter defaults and fewer stalled runs. Upgrade: run `olivercode update`. If you rely on the model, contrast comment or loose file rules, turn them on with `sonnetSubagents`, `contrastComments` and `watchRoots` in `olivercode.local.json`.

### Builds cannot read your tokens

A builder's commands start without your shell's tokens and keys. Story checks and Measure commands run sealed, a sealed run cannot write shell startup files, git config or OliverCode's code, and a change to session settings starts a real session before it lands.

### Personal rules are off until you turn them on

The model, contrast comment and loose file rules now start off. Daily maintenance changes no repo setting or description unless `dailyRepoChanges` is on.

### Unattended runs need less from you

A heads down run is autonomous by default and holds the default spend cap unless you pass `--no-cap`; `--ask` leaves open items for you. A held or idle story adds no line to your list, questions about closed stories are dropped, and a yes applies the rewrite you were shown. A story stopped by a machine fault returns to Ready after OliverCode updates.

### Validation keeps moving

A quiet validation gives up its turn so other repos keep building. A fix session sees how far a timed-out validation got, a builder sees its sandbox check result before validation, and a build with an uncommitted merge stops early. A merge of the default branch commits when its files already passed there. A day of long waits for a validation turn reaches you once.

### Fewer refused stories

A story can use any technology, only a story that needs Discovery gets the role read, and each repo's Scope test applies before a story is filed. Fixtures are ordinary test inputs. A story that changes more than code gets its full validation before review.

### Browser and hook checks

A build cannot add a Chromium launch that would open the macOS keychain, and a document that only describes a launch lands. Health warns when a repo's `pre-commit.local` runs the full validation inside a builder.

### Screen stories carry their drawing

In a repo with a mockup folder, a new story names its drawing, shared parts and what each control does. The runner checks only the screens a story names right after the builder commits, so a wrong screen goes back in minutes.

## 3.2.6 - 2026-12-29

Faster landings and fixes for unattended runs. Upgrade: none; run `olivercode update`.

### Landings run every check

On macOS, a batch landing and the promote check now validate in the resolved temporary folder. A check script could start through the linked folder, do nothing and report a pass

### Faster tests and landings

A named-test check no longer waits for a validation turn, a base that passed in the last hour is not tested again, and a landing whose tests passed but another check failed is refused without a second full run. Health reads every repo's GitHub checks at once, and a drain says when testing takes a third of a build round.

### Failed and passed checks are read in full

A failed pytest or Node validation is named by its failing tests. The reader and fix sessions see the whole output of a passed validation.

### A stopped run is cleaned up

A new drain frees the lock, the claims and the cards a dead run left.

### Fewer stuck stories

A validation that rewrites a file, or a new font or image, no longer refuses a landing. A story waiting on you stays in Backlog, new story worktrees set up correctly, and builders are told how to prove browser checks their sandbox cannot run. The report for the last hours counts only real runs.

### Safer builds

A validation on macOS cannot read or change your sign-ins. A landing refuses an edited expected-result file the story did not name, and the commit check finds secrets in binary-like files. An update moves a leftover 2.0 fleet repo into backups and keeps its open items. A web app's small Mac window files pass the story check, and the test suite passes when run by hand on a Mac.

## 3.2.5 - 2026-12-29

Quieter chats and clearer failures. Upgrade: none; run `olivercode update`.

### The run report comes when you ask

A new chat no longer opens with a run report or a daily summary. Ask for it, or run `olivercode report --run` for the last run or `olivercode report --since HOURS` for a period.

### Failures and documentation

A failed Node validation is named by its failing tests. The README covers heads-down runs, what stays with the owner, usage and cost, and the six skills. An audit test no longer reads a real local configuration.

### The reader on checks and data files

A passed named check's listing now shows its exit code, says it is what the story wants and says the runner already ran it, so a passed absence check is never reported as failing. The reader accepts unread data files: a `.json`, `.jsonl`, `.csv` or `.tsv` file left unread no longer holds a story by itself when it is in the diff; unread code still holds.

## 3.2.4 - 2026-12-28

Fixes for unattended builds. Upgrade: none; run `olivercode update`.

### Builds stay within the repo and finish

The story check and the runner refuse files outside the repo's recorded technology. A builder runs only the tests that cover its change, and a long prompt reaches the session on its input, so a large change no longer fails with "Argument list too long".

## 3.2.3 - 2026-12-28

Fixes for unattended runs that stalled or gave up early. Upgrade: none; run `olivercode update`.

### A run keeps going until its work is done

A run started with a goal has no spending cap unless you name one. A repo you stop and resume during a run is built again by that run, and a story handed back with saved work is built once more before its repo is given up.

### A run fits the computer

A run starts only as many drains as the computer can build, works urgent and blocked stories first, and tells you after 30 minutes with nothing landed. Servers a build leaves running are ended with it.

### A failed check is easier to recover from

A repeated failure gets one stronger round and then a second reviewer before anything is asked of you. Failures are compared by test name and message, check images reach the next round, and a probe with no verdict is retried.

### Filing and setup

A chat files a story only after a role read names its title. Repair stories name the files they change, and a checkout behind origin files none. Claude hooks run on the newest Python that loads every hook.

## 3.2.2 - 2026-12-27

Fixes for stories that parked after a failed check. Upgrade: none; run `olivercode update`.

### A failed check names the failing test

The builder is shown each failing Python or Node test and its first error lines ahead of the end of the output.

## 3.2.1 - 2026-12-27

Fixes for installs that slow down as history grows. Upgrade: none; run `olivercode update`.

### Status stays cheap

`olivercode where` reads the run log once, the status strip asks once at a time, and every session shares one saved answer, so requests no longer pile up.

### Messages and maintenance stay cheap

The note added to each message walks saved sessions at most every five minutes and reads only new transcript lines. Maintenance reads transcripts once for all old days.

### Build-up is noticed and cleared

Health fails a slow status answer, and `maintain --fix` stops status requests older than five minutes and removes repository bundles already on origin.

### Smaller changes

The README now gives the overview, with the commands in docs/SETUP.md. The upgrade rehearsal works with Python 3.9.

## 3.2.0 - 2026-12-26

This release removes commands, checks and report parts that nothing needed, and `olivercode promote` no longer waits for an audit. It is a MAJOR-level release by `docs/VERSIONING.md`, numbered 3.2.0 by the owner's choice. Each removal below says what to do instead.

### Release without an audit

`olivercode promote` no longer refuses for files the audit has not read, and prints no audit line. Every other refusal stays. The audit skill and its ledger are unchanged. Upgrade: none; run promote when the other checks pass.

### Removed commands

`olivercode discover` is gone: `olivercode repos` now warns about `AGENTS.md` and `.cursorrules` files in a repo it includes. `olivercode gap` is gone: its line now points to an issue in the OliverCode repo, and a saved temporary record is named with its undo command. The `--weight` and `--routes` flags of `check_skill_structure.py` are gone with the skill weight report. Upgrade: drop any script that calls them.

### Removed checks and report parts

`olivercode report --days N` keeps the day figures but no longer prints each repo's speed and cost block or the "Last used" section, and the `used.json` file is no longer written. Maintenance no longer checks for synced folders, old stashes or dead weight, and the daily clean-clone test run is gone. Health no longer prints chat-start telemetry, validation-turn advice, the repo-kind guess or the oversized-file check. Upgrade: delete `used.json` if you want; a leftover owner line of a removed step still closes.

### Bug filing and audit output

Model-drafted bug filing is replaced by two lines: `maintain --fix` files one P0 story for red CI on the engine branch that no open story carries, and reports hook crashes of the last day as one owner line. The audit's `report --brief` and the dated run records under `audits/<owner>__<repo>/runs/` are gone, and the verifier's rules now sit in the audit skill's Read step. Upgrade: read the audit report itself.

### Smaller changes

A heads down run no longer files stage 0 of old oversized stories, scheduled tasks keep only the missing start folder check, and the code audit reads `.mjs` and `.cjs` files. Many duplicate tests and long docstrings were cut.

## 3.1.0 - 2026-12-16

This release adds a read of goal-level asks before their stories are written, gives files outside any repo one Work folder, tightens what a story and a build must prove, and makes the test suite faster. It is a MINOR release: no command, skill, gate or config key is removed or renamed. One change acts on your files: `olivercode maintain --fix` now moves old Work folder entries to the Trash.

### A read before the story

An ask that names a goal, spans several jobs or raises a design question gets one read-only agent's review before its story is written. You get a decision brief with the options, a recommendation and how success will be measured, and OliverCode reads that measure back after the story closes. A product brief template holds each repo's goal and data sources. Plans now state what exists today, the options and the measure.

### Audits and cuts

The audit checks whether each job reaches its outcome, reports strategic findings and files stories from that read, and a later pass can add to its plan. The cut pass screens changed test files and flags wrappers with one caller. Monthly maintenance asks for a cut when a repo has more than twice as many test lines as code lines.

### One Work folder

Files that belong to no repo go in one Work folder, set by `workRoot` at install, and a guard refuses loose files elsewhere. `olivercode maintain --fix` moves an entry to the Trash after 14 unchanged days, and the oldest entries first once the folder passes 40 entries or 500 MB.

### Maintenance cleanup

Maintenance files finished plans for deletion, sizes loose findings, and bundles then removes a stash, branch or worktree it can prove has landed. It keeps other people's proven branches, trashes files on systems other than macOS and finds local files inside ignored folders.

### Stricter stories

A new story's named checks must run and state a fixed value, and a story cannot ask its builder to run the whole test suite. A story of the read kind needs a Discovery brief with a measure.

### Safer builds and landing

A build stops when a named check keeps failing the value it states. A blocked build lands only after validation, its named checks and a fresh reader pass, and never when it was stuck, capped, timed out or out of turns. The builder's brief includes the source of the named tests, and a file with an uncommitted change cannot be marked as read. `olivercode promote` refuses when changes have landed since `CHANGELOG.md` was last edited, and lists them.

### Owner approvals

`olivercode owner done` takes `--allow-skip FILE` to approve one test skip for one story, typed at a terminal. The command help and reference now cover it and `olivercode gap`.

### Drains and reporting

`olivercode where` shows a heads down run's repos, spend and cap, and counts every waiting story. `drain --stop` counts a finishing run as running, and a new cap cannot be set while a run is going. The daily report shows builder tokens per completed story and how often builds hit the turn limit.

### Health and sync

Health warns before the Claude login expires. A sync continues past a repo that fails, and the upgrade rehearsal reports every failure in one run.

### iCloud sync check

Documents and Desktop count as synced only when iCloud manages them.

### Faster tests

Eight test files drop about 330 spare tests and now run in about 89 seconds, down from about 220. The fresh reader's brief lists each new test function a diff adds.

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
