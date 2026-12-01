# Setup

How to take a clone or fork of OliverCode and make it govern your own repos, how to restore that setup on a blank machine, what the `olivercode` commands do beyond their help line and what to do when something fails. The steps are written for the agent doing the work with a human approving.

Point existing rules at a shared home and keep them. Anything you cannot map to an OliverCode concept stays where it is.

For the plain-language picture of how the parts fit, read the README section "How it works, in plain terms" before this document.

You do not have to read this. Open the repo in Claude Code and say "Set this up for me". The `olivercode-adoption` skill ships project-level, so it is available on a fresh clone and drives every step below.

## Step 0: prove the clone is sound

You need Python 3.12 or newer, git, the GitHub CLI (`gh`) and the Claude Code CLI (`claude`), installed and signed in. `olivercode` in these docs stands for `python3 scripts/olivercode` run from the checkout, or `$OC/scripts/olivercode` from anywhere. Step 2's install links `olivercode` into `~/.local/bin` and adds that folder to the PATH of new zsh and bash shells, so a bare `olivercode` works after you open a new terminal.

Clone into `~/Developer/Repos`, outside `~/Documents`, `~/Desktop` and any iCloud Drive, Dropbox, OneDrive or Google Drive folder, because a sync service evicts working files when the disk fills.

```bash
mkdir -p ~/Developer/Repos && cd ~/Developer/Repos
git clone <your-fork> OliverCode && cd OliverCode
python3 scripts/olivercode --help
scripts/olivercode health
```

Each command must exit 0 on a clean clone with no configuration. If one does not, stop and report it to the maintainer of the clone. Maintainer-only: `bash scripts/validate.sh` and `bash scripts/qa/rehearse-install.sh` (which rehearses the install in a sandbox with a throwaway HOME) check the OliverCode checkout itself, so a user does not run them and the checkout stays as it was cloned.

## Step 1: inventory before you touch anything

```bash
ls ~/.claude/                                   # what already exists
cat ~/.claude/CLAUDE.md 2>/dev/null             # existing global rules, if any
ls -la ~/.claude/skills/ 2>/dev/null            # existing skills, real dirs vs symlinks
scripts/olivercode discover --root ~/dev --root ~/work   # read-only, one --root per folder
```

`discover` reports each repo's agent-rules file and `core.hooksPath`, then reports what `~/.claude` holds. It changes nothing. An existing setup usually surfaces three things:

- **Rules files not named `CLAUDE.md`.** `AGENTS.md` and `.cursorrules` do not auto-load in Claude Code, and Step 4 merges them in
- **Repos with `hooksPath=unset`.** They have no gates at all, silently
- **Real directories in `~/.claude/skills/`.** `install` never touches them and reports how many it left alone

## Step 2: back up, then install activation

`install` backs up an existing `~/.claude/CLAUDE.md` to `CLAUDE.md.pre-olivercode` itself and never deletes anything in `~/.claude/skills/`. Make your own restore point for that folder:

```bash
cp -R ~/.claude/skills ~/.claude/skills.pre-olivercode 2>/dev/null || true
scripts/olivercode install     # symlinks CLAUDE.md, VOICE.md, DESIGN.md + skills, merges the hook entries
scripts/olivercode health
```

`health` checks that every symlink resolves into this checkout. Keep the backups until everything is verified.

The first `install` on a machine ends with a short introduction to how work runs, the four first steps and the "Using it well" habits: say "set up OliverCode" in Claude Code, find your repos with `discover`, run `health`, file your first story. A repeat install prints one line that points to `olivercode guide`, which opens with the same explanation as the README's "How work runs" section. An install that brings a command, skill or mode the install record lacks prints a "New in this OliverCode" section naming each one with its guide line, once, and a first install prints none. A status question in a session is answered from the status digest by `status_hint.py` with no model turn: a message that is only a status question is blocked and its digest lines are shown as the reason, and a message that also asks for work goes through with those lines as context. Start a message with `ask:` to send a status question to the model anyway. `install` adds that hook, and `health` fails until it is in place.

Before the install step writes `permissions.allow`, run `scripts/olivercode install --show-allow` and show the user its output. Each line names one rule, whether it is already present, and what it permits. One yes from the user lets `install` write the missing ones beside their own rules, and `olivercode health` fails when any is missing later. A saved `addAllowRules` false in `olivercode.local.json` keeps `install` from adding them, and rules an earlier install added stay until you remove them.

`install` also sets `"autoMemoryEnabled": false` in `~/.claude/settings.json` when the checkout holds its memory folder (the gitignored one the rules load from), because sessions already load that memory and Claude Code's auto memory would only add instructions. It prints a `[SET]` line saying so. It writes nothing when you have set the key yourself, and it holds back when auto memory already sits in a `~/.claude/projects/*/memory` folder, naming how many. To turn auto memory back on, set `"autoMemoryEnabled": true` in that file. `uninstall` removes the setting only when install added it.

`install` also sets `"autoCompactWindow": 283000` in the same file, so Claude Code summarizes a long chat in place near 250,000 tokens. Each later step then sends far less, you need no new chat, and it happens in a chat you follow over Remote Control too. The cost: each summary is a model call that takes time and tokens, and it drops detail, so a chat may read a file again. Near 250,000 tokens a step is projected at $0.039 to $0.043 at published API rates; that projection is not yet measured on chats summarized there. `install` prints a `[SET]` line, moves a window it set on an earlier install to the new number, and writes nothing when a window, a per-model window or `CLAUDE_CODE_AUTO_COMPACT_WINDOW` is already set, or auto-compaction is off, naming what it found in a `[KEPT]` line. A lower window kept this way is named with both numbers and its fix: delete the `autoCompactWindow` line, then run `install`. To turn early summaries off, set `"autoCompactWindow": 1000000` in that file, which leaves a chat to run near its model's own limit; a deleted key is set again by the next `install`. `"autoCompactEnabled": false` stops all automatic summaries. `uninstall` removes the value only while it is the one install set. While your settings hold that value, a chat is asked to hand off at 300,000 tokens and held at 350,000. Without it, the limits are 200,000 and 250,000. A chat already running may need a restart.

`olivercode health` reads your local transcripts for summary markers and context sizes only. After `install` set the window, it says whether a chat has been summarized since, and warns with a count of the chats that passed 300,000 tokens with no summary. Subagents and headless runs are not counted, and the headless runs OliverCode starts without your user settings do not read the window. Health skips this check once anything else sets the window. A window under 283,000 that your settings set warns with both numbers, that long chats are summarized more often, and the same fix: delete the `autoCompactWindow` line, then run `install`.

A new chat starts with its system prompt, the rules and memory it loads, and the tool definitions of every connected server, and those fill it before you type. `olivercode health` takes the median first call of the chats from the last 7 days. Past 40% of the auto-compact point (the window your settings set, else the one `install` set), it warns with that median, the point, and the tool servers the chat connects, named only: your user-level servers and the folder's own in `~/.claude.json`, and its `.mcp.json`. To turn one off for a chat, run `/mcp` in that chat and disable it there. Health changes no setting. A chat summarized within its first 20 calls is counted in the same line.

## Step 3: merge your global rules in

Sort your old `~/.claude/CLAUDE.md` into `~/.claude/rules/` (rules for every project, which Claude Code loads in each session), each repo's own `CLAUDE.md` (repo rules) and a skill (personal or business rules). Write each rules file under `~/.claude/rules/` as a new file, and never overwrite or remove one that is there. The OliverCode checkout does not change: none of its files are edited. Anything you cannot classify stays and is flagged for the human. Every path in a rules file must resolve from anywhere, so use `$OC/...` for OliverCode's files.

## Step 4: set up each repo

Take one repo the user confirmed through these in order, then the next, and do the same for any later repo. `<repo>` is its folder under `repoRoot` ("Folder structure"). `install` asks nothing and makes no repo. Your own stories for your other repos belong in those repos, and this repo's issues stay on the engine.

### 4.1 Origin

```bash
git -C <repo> remote get-url origin
```

A folder with no origin gets a GitHub repo after the user chooses private or public and says yes. Create it by name, because the guard refuses an agent that creates one from a folder:

```bash
git -C <repo> init -b main                       # only for a folder git does not track yet
gh repo create <owner>/<name> --private          # or --public
git -C <repo> remote add origin https://github.com/<owner>/<name>.git
```

### 4.2 Rules

Start from `core/templates/project/CLAUDE.md`, keep only what is specific to the repo and verify every pointer with `ls`. Merge an `AGENTS.md`, `.cursorrules` or similar file into `CLAUDE.md`. If another tool still reads the original, keep it as a one-line pointer to `CLAUDE.md`, and otherwise delete it in the same commit. Never leave both files carrying live rules.

### 4.3 Bootstrap

`bootstrap` stamps the full project template declared in `shared/project-bootstrap-manifest.json` (quality baseline, structure contract and supporting scripts), so a repo matches the standard on day one. Look before you write:

```bash
olivercode bootstrap <repo> --dry-run    # prints NEW/OVERWRITE per file, writes nothing
olivercode bootstrap <repo>
```

The manifest gives every file a mode: `presence` files are created only if absent, `strict` files are overwritten to stay byte-identical with the source unless they hold work made by hand (`docs/GATES.md`, "Kept hooks"). Read the OVERWRITE lines first, because that list is exactly what you agree to lose.

It also writes the default permission policy where the repo has none, and a run that writes ends by naming the steps left (#1802).

On a public repo, both runs end with its comment limit and privacy advice, and say when they could not check. Neither changes a GitHub setting. The `olivercode-adoption` skill offers a limit and sets one only after your yes (#1675).

`<repo>/scripts/smoke_runner.py` is OliverCode's parallel test runner. To use it, call `python3 scripts/smoke_runner.py` from the repo's `scripts/validate.sh`. It runs each `tests/test_*.py` and `skills/*/scripts/test_*.py` module in its own process, from that module's folder and without the machine's global or system git config, so a test that imports code from elsewhere in the repo needs that folder on `sys.path` or `PYTHONPATH`. It prints each failing module in full and exits 1. A run that finds no test module exits 1 and names the folders it searched. To run other folders in place of the defaults, pass them after the repo root, as `python3 scripts/smoke_runner.py . tests/unit skills/x/scripts`; each module in them keeps its own log and timing under a name that includes its folder path. To run only some modules, name their files, as `python3 scripts/smoke_runner.py . tests/test_a.py`; such a run can also import from the repo root, and it keeps the other modules' timings. A module still running after 120 seconds is named with its running time, again every 120 seconds, and left running. Each repository keeps its own timings in the OliverCode home, which the run never creates. `sync-hooks` replaces the file only when it is an earlier version of OliverCode's copy, which it finds in OliverCode's git history at `scripts/lib/smoke_runner.py`. A copy that matches no earlier version, or a history git cannot read, is left as it is and the sync names it (#1645). So make changes in OliverCode, and an edit in the repo stays.

### 4.4 Validation command

Confirm the repo's real validation command with the user, since `discover` does not report it. The runner runs `scripts/validate.sh`, else an npm script, so call any other command from `scripts/validate.sh`. Name the command and `docs/backlog-config.json` in the repo's `CLAUDE.md`, then run it from the repo, such as `bash scripts/validate.sh`, until it passes.

### 4.5 Board

```bash
gh auth login && gh auth refresh -s project      # the user signs in, once per machine
olivercode backlog-setup <repo>                  # dry run
olivercode backlog-setup <repo> --apply
```

The OliverCode checkout gets no board.

### 4.6 Commit and push

With the default branch checked out, file a setup story on the repo's board and commit the setup files alone:

```bash
git -C <repo> status --short
git -C <repo> add -- <setup files>
git -C <repo> commit -m "Set up OliverCode (#N)" -m "No test: setup files written by OliverCode" -- <setup files>
git -C <repo> push -u origin HEAD
```

### 4.7 Probe

```bash
cd <repo> && bash "$OC/scripts/qa/probe-secret-gate.sh"    # writes a fake secret, commits, expects a block
```

If the probe commit succeeds, your hooks are not installed, so check `core.hooksPath` ("Troubleshooting"). Written hook files prove nothing alone, and the probe confirms that git runs them. `docs/GATES.md` says when hook enforcement fails open.

### 4.8 Repo fixes

`olivercode health` names each standard the repo misses under "Repo standards", with its fix. The `olivercode-adoption` skill ("Fix failing repo standards") gives the order. Push the fix commits.

`sync-hooks` covers each repo in `privateRepos` and each adopted repo: a checkout under `repoRoot` that holds `QUALITY_BASELINE.md`, which `bootstrap` writes (4.3). An adopted repo needs no list entry. A listed repo gets the private hooks, and any other gets the variant its GitHub visibility names, public when `gh` cannot read it. `install` already set `core.hooksPath` in OliverCode, and `health` checks that it still holds. A repo reported as `[SKIP]` is one it did not govern, because it holds no `QUALITY_BASELINE.md`, runs its own hooks path, belongs to another device or is missing, and an archived one prints `skip`. The exit code does not show them, so read that list. `--commit --story REF` commits the files it changed and pushes nothing, so past commits and stories stay as they are. In each repo it covers, it also updates a `<repo>/scripts/smoke_runner.py` the repo holds to OliverCode's copy when the copy is an earlier shipped version, and it writes none into a repo without one. The daily `maintain --fix` runs the same update for each adopted repo when no check would go: the hook files and the runner copy are each committed alone, citing that repo's repair story, and nothing is pushed. It changes nothing in a repo with uncommitted hook work, one whose visibility cannot be read or one with its own hooks folder, and the report names each check that would go (#1645).

### 4.9 Health

```bash
olivercode health
```

The repo is set up when health reports no failure for it, and `olivercode guide` then counts it as connected. Close the setup story.

### 4.10 privateRepos

To list a private repo, name it under `privateRepos` in `olivercode.local.json`, only after its setup commit is on origin. Its main checkout then takes landed work only: changes are made in a worktree and landed with `olivercode land`.

### 4.11 First story

Ask what to build and file it on the board as Ready, with a Size of S or M and a `Files area:` line. A dispatch builds it and pushes to the repo's default branch:

```bash
cd <repo> && olivercode dispatch N
```

## Step 5: reconcile

Confirm anything you moved exists at its new home, tell the human what you could not classify and why, and remove the `.pre-olivercode` backups only after the human confirms. Maintainer-only: `bash scripts/validate.sh` runs OliverCode's own checks on the checkout.

## Keep the machine awake

Sessions stop when the Mac sleeps. `olivercode health` prints one warning when `pmset -g` shows a system sleep timer above zero. To clear it, open System Settings, then Battery or Energy, and turn off sleep on power adapter, or run `caffeinate -dimsu` in a terminal before leaving.

## Staying current

A steady copy tracks the `stable` tag, which the owner moves by hand to the last commit proven in daily use: `git fetch --tags --force && git checkout stable`. `VERSION` holds the current version (`docs/VERSIONING.md`), and `olivercode health` prints how many commits the checkout is behind its upstream.

`olivercode update` pulls this checkout's tracking branch fast-forward only, re-runs install and re-syncs the hooks in `privateRepos`. A steady copy on the stable tag has no branch to pull, so update checks out the commit the tag names instead and prints the old and new versions. It writes nothing in an adopted repo outside that list, and names each one whose hooks or `<repo>/scripts/smoke_runner.py` differ with `olivercode sync-hooks`, which syncs it. A fleet folder from an earlier release, the one `fleetRegistry` names or else `~/.olivercode/fleet`, that has a GitHub origin gets one line with `gh repo archive <owner>/<name>`; update changes nothing there, so run that command yourself to archive it. The line prints on each update until the origin is gone. A change to a tracked file, a rebase in progress or a diverged checkout is refused before anything changes, and the refusal prints a fix that needs no push. An untracked or ignored file blocks it only when the release adds a file at the same path. When the checkout's install code, hook registrations or shipped skills change and install has not finished on them, as after the daily job fast-forwards it, a new chat shows one line that says to run `olivercode update`. Each install and update adds a row to `~/.olivercode/run-log.jsonl` with its exit code and, on a failure, the step that failed. On a fork the tracking branch is your own `origin`. Maintainer-only: merging upstream changes into a fork, which changes the checkout:

```bash
git remote add upstream <the repo you forked from>   # once
git fetch upstream && git merge upstream/main        # resolve conflicts deliberately
bash scripts/qa/rehearse-install.sh && scripts/olivercode sync-hooks
```

Your own state lives outside the tracked files, so an update never touches it. Settings such as the audit mode sit in the git-ignored `olivercode.local.json`, and a key you never set takes the default a release ships. Other state sits under `~/.olivercode`. `backlog-setup` writes each of your repos' board to the config that repo's `CLAUDE.md` names, else `docs/backlog-config.json`. A `docs/backlog-config.local.json` you create by hand is git-ignored and overrides that file.

### Installed checkout stays level with origin

The installed checkout only ever fast-forwards. A job or an owner step that makes a commit there makes it in a worktree of origin/main and lands it with `olivercode land WORKTREE STORY`. The daily version cut (`olivercode version-cut --commit`) works this way: it cuts the version in a worktree and hands the commit to `olivercode land` (#785). `olivercode version cut` runs the same cut on demand. The cut holds a lock while it lands, so a `land` for another story waits until the cut ends, and the land's retry loop repeats the fetch, rebase, validation and push while main moves, for up to ten minutes. A push the permission classifier denies reaches the owner queue once with the exact command (#789).

A checkout that already holds a commit origin lacks is named by `olivercode health`, by the SessionStart check, and by the refusals from `olivercode update` and `complete_story.py`. Each names the commits with their authors and prints one command, which moves those commits to a local branch and leaves the checkout level with origin/main. That command needs no write access to origin. `update` and `complete_story.py` change nothing until it has run, and a commit that belongs on origin/main goes there through `olivercode land`.

## Backing out

```bash
scripts/olivercode uninstall                          # removes everything install put on this machine
```

`uninstall` removes what install wrote in `~/.claude`, the launchd jobs and the launcher. It unsets `core.hooksPath` in OliverCode, each private repo and each adopted repo under `repoRoot` where sync-hooks set it to `.githooks`, and prints each repo's name; any other value stays and uninstall says it kept it. It moves the OliverCode home (`~/.olivercode`, the run log, the owner queue and the saved decisions, which are old records) to the Trash, where it can still be restored. It keeps everything of yours in `~/.claude` and lists any backup it could not restore.

The checkout itself is yours to delete. OliverCode writes no system config. When `~/.local/bin` is not on your PATH, install adds one PATH block to `~/.zshenv`, `~/.bashrc` and the first bash login file that exists (or `~/.bash_profile`), and `uninstall` removes it. Files `bootstrap` stamped into a repo belong to that repo.

## Folder structure

`sync-hooks` and `health` look for your private repos at the paths `privateRepos` names. `sync-hooks` also walks `repoRoot`, or the folder that holds OliverCode when it is unset, for adopted repos, and leaves out `_worktrees`, `_archive` and every other `_` folder.

When your repos share a parent that is not OliverCode's, set `repoRoot` and name each private repo under `privateRepos`.

Machine paths go in `olivercode.local.json` at the OliverCode root, which is gitignored. Copy `olivercode.local.example.json` and fill in:

- `privateRepos`: private repos that get the private hook variant and a hook check
- `skillsRoot`: the folder for personal skills, which the skill checks read
- `repoRoot`: the one folder that holds every repo, `~/Developer/Repos` in the example. Any folder outside the synced ones works. Worktrees go in `_worktrees` and backups in `_archive` under it. It must sit outside every synced folder
- `schedules.retiredNames`: names that a scheduled task must no longer mention, which `olivercode health` enforces
- `timeZone`: the zone times print in. Unless it names a zone, such as `Europe/London`, or `local` for this computer's zone, times show New York time
- `otherDeviceRepos` and `otherDeviceOwners`: repo names and GitHub accounts that belong to another of your devices. Every fleet walk skips the repos, `olivercode health` fails for a checkout of either under `repoRoot` and names the fix, and the clone guard refuses to clone them. No agent creates a GitHub repo from a folder that has no origin: it reports the folder to the owner, and Step 4 creates one by name only after their yes
- `watchRoots` and `allowOutside`: the folders `olivercode place` scans for strays, and checkouts allowed to stay elsewhere
- `liveCopies`: each path a running bot reads, mapped to its agent copy. `install` fails when OliverCode runs from a live path and name the agent copy to use
- `maxBuilders`: how many builder sessions drain and dispatch run at once across every repo on this machine. Unset, it is half the cores or the memory in GB less 4, whichever is smaller, never below 1 or above 4, which is 4 on an 8-core 8 GB Mac. A drain that holds no builder starts one within the limit, however busy the computer is. It adds one more only when 2 minutes have passed since its last start, the 1-minute load is at most the core count and macOS memory pressure reads below warning. Pressure that cannot be read counts as normal. A drain stops no running builder for load or memory, and `dispatch` reads neither
- `dailyCapDollars`: once a day, a prompt in a chat gets one warning line when the sessions on this computer, chats, helpers and builds, have recorded more than this many US dollars at API prices since local midnight, which is not a bill and stops nothing. Unset, it is 100
- `maxHelpers`: how many helpers one chat runs at once. Unset, it is 1. See `docs/GATES.md`, Helper limit
- `clearToolCaches`: the tool caches the daily job may clear, any of `"npm"`, `"pip"` and `"brew"`, such as `["npm", "brew"]`. It ships empty, so no cache is cleared, because your other work shares them. See "What daily maintenance removes and reports"
- `auditMode`: `full` or `gated`. Unset, the audit stops at its report and filed issues, and `python3 skills/audit/scripts/audit_mode.py set full|gated` stores the opt-in to fix them too
- `voiceFile`: the owner's own voice file, which `install` links as `~/.claude/VOICE.md` in place of `docs/VOICE.md`
- `designFile`: your own design file, which `install` links as `~/.claude/DESIGN.md` in place of `docs/DESIGN.md`. `install` keeps a `~/.claude/VOICE.md` or `DESIGN.md` you already have and prints `[KEPT]`

`OLIVERCODE_SKILLS_ROOT` overrides `skillsRoot`. A layout the scripts cannot resolve degrades to WARN and skips, and a WARN is no coverage. If `sync-hooks` reports every repo as skipped, `privateRepos` or `repoRoot` is wrong.

## What daily maintenance removes and reports

Beside its other repairs, `olivercode maintain --fix` handles what OliverCode's runs leave on the disk. Without `--fix` it names what it could remove, with the count and size, and removes none. An entry a process holds open or works in stays, as does a link, and when that check fails nothing is removed and the report says why.

- **Removed: land logs.** `land-REPO-STORY.log` and `landSTORY.log` in the `land` folder of the OliverCode home, unchanged for 14 days. A story comment can name a log that is gone. Lock files and other names stay
- **Removed: base worktrees.** A detached `REPO-base-` worktree in `_worktrees`, on a commit an origin branch holds and unchanged for 3 days, which git removes without force. One with any change, untracked file or local file, such as an env file, stays and is listed
- **Reported only.** The folder and size of each of these that exists: package and tool caches, your cache folders, Claude Code scratchpads, chat transcripts, chat side notes, the log backups in the OliverCode home and the Python cache folders under `repoRoot`. A folder that cannot be read in full reads `unknown`. No line that gives a size counts as a failure or adds to your owner queue, the lines of a run without `--fix` included, and a run with no failure writes them only to `maintenance.log`
- **Cleared only when chosen.** Name a tool in `clearToolCaches` in `olivercode.local.json`. When its cache is over 2 GB, `--fix` runs that tool's own command, `npm cache clean --force`, `python3 -m pip cache purge` or `brew cleanup`, and reports the size before and after. It reads each tool's default cache folder. It runs none while a drain, dispatch, land, validation or test run is in progress, or when the processes cannot be listed. A package install running at the same time is not detected. `brew cleanup` also removes old installed versions and keeps recent downloads, and a cleared cache is downloaded again at its next use

## What a headless run costs

Every `claude -p` call that OliverCode starts runs with an empty strict MCP config, so no connector loads, and with Read, Edit, Write, Bash, Grep and Glob allowed. Each round of `dispatch` and `drain` appends one JSON line to `run-log.jsonl` in the OliverCode home folder with the story, round, model, input, output, cache read and cache write tokens, the cost when Claude Code reports it, the time the row was written, and the CLI's stop reason and stderr tail for a round that did not finish cleanly. Its `kind` is `build`, `read`, or `overhead` for any other call a run logs: bug intake, the second reviewer's judgement, and the call that adds a Files area, logged as `story-N-files`. Its `session` is the Claude Code session id, and a row without one, such as an older row, is of an unknown session. The first round of a session also carries `start_tokens`, the context size of the session's first call: its input, cache read and cache write tokens, read from the first assistant line of the session transcript and no later line. The session total stays under `cache_write`, and no line writes a total under `start_tokens`. A resumed session reports its total cost, so its row records that total minus the cost the stopped row logged for the session. It records the reported figure when the stopped row has no cost or the report is lower. Sum that file by story to see what a story cost. Every row names the commit of the OliverCode checkout that wrote it. At 256 KB the file rolls to `run-log.jsonl.1`, and the backup it replaces moves to `backups/` in the same folder, where nothing deletes it. Each daily `maintain --fix` also adds one row with each health failure and warning. On a maintainer's install it adds the tested commit and the suite's exit code and test count to that row. A user's install runs no test, and its row holds no suite result. Each validation `dispatch` or `drain` starts, the base branch's and a batch's one included, and each one `promote` starts adds one row marked `"check": "validation"` with the story of a `story/N` branch, the repo slug, the end time, the seconds it waited for a validation turn (`waited`), the seconds it then ran (`seconds`), the exit code and the 1-minute load read at the end. From the test runner's own lines it adds the number of tests, the first (`processes`) and highest (`processes_most`) number of test processes and what set the first, and a failed run adds its failing line, cut to 300 characters. A figure that cannot be read is left out. Each run `olivercode land` makes adds the same row, and a landing that reuses a recorded pass adds none. A builder's own test runs and a validation script started by hand get no row.

A story gets one fresh reader after its validation passes when it is M or larger, is P0, is labeled `design` or `security`, has a `Removes tests:` line, or touches a safety file. The safety files are `cmd_land.py`, `cmd_drain.py`, `agent_loop.py`, `log_action.py`, `complete_story.py`, anything under `core/hooks` or `scripts/hooks`, and `policy.py`, `main_checkout.py`, `placement.py`, `repo_gates.py`, `repo_state.py` and `gh_budget.py` under `scripts/lib`. The runner checks both the Files area and the files the build's commits change, while the builder's brief names the reader from the story alone. A finding sends the story back: one short fix session gets the story, the diff and the finding, and the reader reads the commit again. A changed validation failure earns another fix session. The builder stops when two rounds in a row change nothing in the worktree, which moves the story to Backlog and queues it for you, when two rounds in a row fail validation with the same failing tests or output, or when the story's spend, carried across drains, reaches $12. A second findings verdict from the reader in the same build, in any wording, holds the story. Nothing is pushed, the branch stays in its worktree, the story goes back to Ready and one comment on it names both the earlier and the latest finding. A reader that cannot run holds nothing.

Claude Code has no flag that loads only the skills a story names. `--disable-slash-commands` drops every skill and saved only about 1,000 tokens of a 42,000-token start in a measured run, so the headless runner loads skills as an interactive session does. The start size is mostly the global rules files and tool definitions.

Each headless session starts with the project's settings only by default: `claude -p` gets `--setting-sources project,local`, and the owner's `~/.claude/settings.json` contributes only OliverCode's own hook entries, so the commit gates and the pretool guards still run. The run refuses to start when those entries are missing. Set `OLIVERCODE_PROJECT_SETTINGS=0` to load the owner's current setup instead. To compare the two, run the same story once each way and compare `start_tokens` by the `settings` field of its run-log lines, which read `project` or `current`. Each headless session also skips the repo placement scan at start.

## Restoring on a new machine

Clone OliverCode and each fleet repo side by side, copy `olivercode.local.example.json` to `olivercode.local.json`, fill in this machine's paths and name each private repo under `privateRepos`. Then run Step 0, Step 2 for `install`, `scripts/olivercode sync-hooks` for enforcement and the 4.7 probe to prove a gate blocks. Steps 1, 3 and the rest of 4 are done, because the rules come back with the clones. Marketplace plugins, application plugins and MCP server authorization need a person. A restore is finished when `health` is HEALTHY and a planted secret is refused by a real commit.

## First-run check (maintainer-only)

`bash scripts/first_run_check.sh` checks a new user's first run against real GitHub. It clones OliverCode's staging branch into an empty HOME, runs install there, then runs backlog-setup and drain on a private sandbox repo, `olivercode-first-run-sandbox`, which the first run creates under the signed-in account and later runs reuse. It needs an origin remote on this checkout and `gh` signed in with the `repo` and `project` scopes, because the new HOME receives that token. It prints a `GAP:` line for each gap and files a Ready P1 story for each one under this checkout's error epic, unless an open story already carries that gap. It exits 0 when it finds no gap, 1 when each gap has a story and 2 when it could not run or a gap has no story.

## Launcher commands

`python3 scripts/olivercode --help` prints every command and its arguments, and `olivercode guide` prints how work runs, the first steps and every command grouped by the job it does, one plain line each. `olivercode guide NAME` says what one command, gate, guard, scheduled job or skill does and where it lives.

In a repo with commit gates, a new interactive session refreshes `status-digest.md` through the session-start hook, with no model call, and prints three lines: the open count, the last story landed and the path to read before acting. A headless builder session gets none of them. The digest holds the open stories in priority order, the last five landed, what waits on the owner and the run log, within 1,500 tokens. Unknown arguments exit non-zero.

When a heads down run ends, it saves one report of every repo it worked to `headsdown/report.md` in the OliverCode home and prints the path in its log, and the next new chat shows you that report once. That chat gets the report's path and is told to read it, put what it reports in its reply and send the file if it has a file-send tool. While a run is in progress, `olivercode handoff read` tells the chat to follow it and do the same with the report when it ends. The report gives what was done, where you are needed, what is still open, speed and cost against the earlier period, and what changed on the computer, and marks what the run did not check as unverified. Its speed and cost part splits the run, and the same length of time before it, for each repo and in total into chats with their subagents, builders, readers, drain overhead and keep-awake, each with its time, tokens and API-price dollars. Builders, readers and overhead are the run log's calls, with the cost the CLI reported. Chats are every other transcript on this computer that ran in a folder of one of those repos, and their dollars are an estimate from the dated rate table in `scripts/lib/usage_sessions.py`, which goes stale when the published prices change. Time adds up each session's gaps between replies of up to 10 minutes. Keep-awake is the held time the run record states, in the total only. It overlaps the sessions' work, so the time of all parts leaves it out. A figure with no record reads unknown, a sum with a missing record reads partial, and chats read unknown for a window that starts before the run log recorded session ids.

Answer a speed or token question with `olivercode status usage [--days N | --hours N]`. It compares the last N days, 7 by default, or the last N hours, with the same length before, from files on this computer only: it changes none and makes no network or model call. Near the top, whatever the period, it names each confirmed rise, from all kept rows, the rolled backups included. For each repo and story size it compares the newest 15 landed drain stories with up to 30 before them, once 30 hold the figure: a rise in building, validating or landing minutes needs a median at least 1.25 times and at least 1 minute above the earlier one, a rise in tokens per story 1.25 times, and a fall in first-time passes 15 points. A story with a session of unknown usage is left out of the token figures. For each repo, over all sizes, it compares drain test runs that no reader or other landing overlapped the same way, with at least 30 seconds above. Each also needs a rank test (Mann-Whitney U) score of 2 or more. A figure held by fewer than 30 reads unknown. The line names the rise and not its cause. It also compares each scheduled task the desktop app records on this computer (#1696): the tokens of its newest 10 finished runs against up to 30 before them, at least 20 of its newest 40 holding tokens, with each run's transcript and subagent transcripts summed and each message counted once. A rise needs a median at least 1.25 times the earlier one and the same score. A run still running or with no recorded usage is left out, and a task with too few, or a computer with no records, reads unknown with why. The status digest holds the three highest-scoring rises. For each period and repo it prints the stories landed, the build and review sessions per story, the share that passed first time, the median minutes building, validating and landing, the input, output, cache read and cache write tokens, the cache read share of input, the reported cost, the stops by reason and the commit gate blocks by gate, and for each story size the stories landed, median minutes by stage, median tokens per story and first-time share. Each period also prints its chat steps, the cost per step at API prices over the priced ones and its summaries, and the cost reads partial when some steps have no price. The row the drain writes when it lands a story holds `test_added`, `test_removed`, `other_added` and `other_removed`: the lines the landing commit added and removed in test files, by the pattern the landing check uses, and in all other files, with binary files left out and a renamed file counting only its changed lines (#1761). From the stories that hold them, each period, release and run report figure also gives the work minutes (building, validating and landing) and the reported cost for each 100 changed lines, added and removed together, as totals divided by totals, with the number of stories counted, then the average lines added and removed per story for test files and other files. Stories with no changed lines, such as those a chat lands itself, and stories claimed before the kept rows are left out and their number is given. The cost is marked partial when a counted story has a session that reports none. Changed lines are a rough measure of work, so one comparison is no trend. A repo has one heading, the repo name of its GitHub origin, for the rows and gate blocks of its main checkout folder, its drain folder and their story and base worktrees; a row that names no origin joins it when another row gives its folder one. The gate blocks of every other folder print as one block for each period, with the folder count and the blocks by gate and no folder name. The same run-log figures follow for each OliverCode release, from all kept rows: a release is the commits on origin/main after one `archive/main-DATE` tag that origin/main holds, up to the next such tag or to its head, and its heading names the closing commit and that commit's date. A story's landing, sessions, tokens, cost and stops count in the release of the commit its landed row names. Commits this checkout holds and origin/main does not print together as not yet on main. Each release also shows its daily checks: how many ran, how many had a failing suite, and the latest test count, health failure count and warning count, or none recorded. A check that ran no suite says so. A row with no commit, a commit this checkout lacks, or a checkout with no origin/main prints as release unknown, and the report reads only this checkout's git. The failure log names no commit, so gate blocks by release are unknown. It then prints the tokens of every Claude Code session on this computer, each message counted once, beside the runner's, with no message text and no folder or project name. It ends with the date and result of the latest daily check, install and update. A figure with no data reads unknown, a period that starts before the kept rows names the first date covered, and an unreadable log or transcript exits 1.

Under the confirmed rises, `status usage` also compares your repos with each other (#1732), whatever the period, from each repo's newest 15 figures in all kept rows. For each repo it prints the median time to land and cost per story for each size, and the median validation time, each with its count. Only stories the drain built and landed count. Time to land is the building, validating and landing seconds of a story that records all three. Cost per story is the reported cost of all of a story's sessions, as an API-price equivalent, and a story with a session that reports no cost is left out. Validation time uses the clean drain test runs, over all sizes. A repo needs at least 10 figures, and one with fewer is left out with the number it holds. Each repo is compared with the repo whose median is lowest for that measure and size. It is far slower, or for cost it costs far more, when its median is at least 2 times that median, at least 5 minutes (time to land), 60 seconds (validation time) or $0.25 (cost per story) above it, and its rank score against that repo's figures is 2 or more. One line then names both repos, the measure, the size, both medians, both counts and the dates covered. Repos differ in size of code and kind of tests, so the line names a gap and no cause. Stories built in a chat are not compared, and work on another computer is not included. The figures and the comparison stay on this computer: no issue, comment or status digest holds the comparison, and nothing is made for sending.

- `version-cut` reads the commits on main for one day, picks MAJOR, MINOR or PATCH from `docs/VERSIONING.md`, sets `VERSION` and writes that version's `CHANGELOG.md` section. `--commit` commits the two files with `OLIVERCODE_VERSION_CUT=1`, which the `version-files` gate requires
- `docs-check` fails when a command in the launcher table is named in neither `README.md` nor this file, when the gates table in `docs/GATES.md` and `core/hooks/gates/` differ, when `skills/INDEX.md` and `skills/` differ, or when `README.md` and `docs/` do not link each other. `validate.sh` runs it, and `bootstrap` ships it to fleet repos
- `backlog-setup` works from `shared/kanban-baseline.json`: it reuses or creates the repo's Project, adds the missing Status lanes and fields, writes `docs/backlog-config.json`, creates the `owner-action` and `program` labels, sets `errorEpic` to the repo's error epic (its own issue titled "Epic: Errors and repairs", or a new one when the account can push; a hand-made open epic is named, not replaced) and installs the commit-msg hook. It saves every item's field values to `backlog-backups/` in the repo's git directory first, and exits non-zero when the counts per option differ afterwards
- `dispatch N` checks the claim and the machine's builder limit, posts the claim and builds the story in one fresh headless session, and the runner validates, lands and closes it through the same code `drain` uses. `drain REPO` works a repo's open stories in priority order the same way, adding builders by the `maxBuilders` rules above, up to the machine-wide limit less what other repos' runs are building, and only stories whose files areas do not overlap run together. `drain REPO --parallel N` holds up to N for that run, by the same load and memory rules. Each landing rebases onto the commits that landed before it
- `land WORKTREE STORY` rebases the worktree on origin/main, runs `scripts/validate.sh` up to twice unless the runner already recorded a pass for the same tree (the log names the record it used, #910), pushes `HEAD:main` (retrying while main moves, see "A land resumes and retries"), fast-forwards a clean main checkout and deletes the worktree and its branches. Work that does not land stays in its worktree, and the log names why
- `limits check` prints the tracked line count against the one ceiling number in `docs/LIMITS.json` (test files are not counted, wherever they sit, and their line total prints below it with no ceiling of its own) and exits 0 always. A count over the ceiling prints a warning and blocks nothing, and `validate.sh` and `land` never edit the file. Edit the number by hand to accept growth
- `board fit` and `gh-limit` run without a model call, `maintain` calls one only for bug intake, to read a new failure or a newly confirmed slowdown, and `gh-limit` and `maintain` each take `--schedule` where `--help` shows it. On a Mac, `olivercode install` loads the daily `maintain` job and the `gh-limit` replay job, and lists when each runs and what it changes or deletes. `olivercode health` and the session-start check name a job that is not loaded, with what stops without it and the command that loads it. On another system, install says that no job was scheduled and what to run by hand. `gh-limit clear` lifts the shared GitHub rate-limit hold
- `owner` keeps the owner's steps in `~/.olivercode/`
- `install` links `docs/VOICE.md` and `docs/DESIGN.md` into `~/.claude`, links each skill, merges the hook entries listed in `docs/RULES.md` ("Execution") into `~/.claude/settings.json` and sets `core.hooksPath` to `.githooks` here when unset. Any other file at a target path moves to `<name>.pre-olivercode` and is printed. `uninstall` reverses exactly that
- `validated record|check SHA` keeps the passing full validations that the pre-push hook requires before a push to main

### The olivercode command on PATH

Install links `olivercode` into `~/.local/bin` and adds that folder to the PATH of new zsh and bash shells. `olivercode health` reports a missing link or a PATH that lacks the folder.

### A land resumes and retries

`olivercode land` can be run again after it was killed. When main moves on every one of the first four attempts it keeps rebasing, validating and pushing with a short pause for up to ten minutes, and a rebase conflict or a failed validation ends it earlier. A land that runs out of time reports `RESULT main-kept-moving`. A second land for a story that is already running refuses and names the running land's log. Each log is named `land-REPO-N.log`, so two repos landing the same story number never share one.

### Board workflows are set at install

Filing a story adds its card through `batch_project.py`, and closing it with the `backlog` skill or the runner sets Status to Complete, so those need no web toggles. An issue opened or closed elsewhere, such as one a commit closes, is covered by either of these:

- The two built-in GitHub workflows, "Item closed" and "Auto-add to project". They are optional, GitHub has no API to turn them on, and `olivercode backlog-setup --apply` prints the steps
- A board sweep (ask for "board hygiene"), which reports each card that is missing or has the wrong Status and changes it only after you approve

### The deploy template

`core/templates/deploy/deploy.yml.tmpl` is the one reusable workflow for production deploys from CI. It sits outside `.github/workflows` and `bootstrap` does not stamp it, so it runs nowhere until the owner copies it into a repo as deploy.yml in its workflows folder, replaces the `__TOKEN__` placeholders (validation, deploy and rollback commands, live address, expected text, deploy secret name) and adds the deploy key as a secret of the repo's `production` environment. On each push to main it runs the repo's validation, deploys, checks the live address, and on a failed check runs the rollback and files a P0 issue. The owner approves each repo's workflow and key once, and a deploy by hand still needs the owner's message.

## How a headless builder finishes a story


One run holds a repo at a time, whichever thread or terminal starts it. `drain` and `dispatch N` take a lock for the repo in `runs/OWNER__REPO.json` in the OliverCode home, which records the process, who started it, since when, the stories building, the queued stories and the last heartbeat, written every minute. A second `drain REPO` or `dispatch N` for a repo whose lock is live starts no builder. A dispatched story is appended to the holder's queue, a drain adds nothing because the holder reads the board on every pass, and the command prints who holds the run, since when, what it is building and the path of the status page. A lock whose process is gone, or which has not reported for 30 minutes, is dead: the next run takes it over, says so, releases the dead run's claims and resumes the queue from the board. Runs in different repos hold different locks. `drain REPO --parallel N` is one run, so its builders are the only builders in that repo. While a run is active, a desktop session that starts or resumes in the repo is told the story in flight and that requests are filed as stories and join the queue, and `olivercode status` prints the holder.

`drain` and `dispatch N` share one finish, the same `work_story` code. The builder works in a worktree that `olivercode worktree add` prepares, so hooks and the virtualenv exist before its first commit. When the loop's validation passes, the story is landed with `olivercode land`, commented, closed and its card queued to Complete. Both commands send the builder the same brief: it commits by explicit path and stops, and it never validates, lands, logs or closes. Before each of the loop's validations the runner fetches origin's default branch and rebases the story's commits onto it, squashing first a branch that holds a merge commit, so the landing reuses the pass unless that branch moved since (#1689). A failed fetch, uncommitted changes, a detached HEAD or a failed rebase leaves the branch and the files as they were. When the rebase failed because the two branches conflict, no validation or reader runs: the builder gets the conflicting files and is told to merge that branch in, resolve them and commit (#1715). This counts as a failed validation, and a story that ends stuck or at its spend backstop on a conflict waits in Backlog with a comment that names the files. In the other cases validation runs and the landing decides. A story counts as landed when a commit that names it is on origin's default branch, which the runner checks in the main checkout, so a story whose worktree is already gone is reported landed with exit 0. A story is closed only on that evidence, with one exception: when the builder made no commit and changed no file, a fresh reader judges its report. A report it passes as run output for every scenario closes the story, and otherwise the story waits in Backlog with the unproven scenarios named. On any other outcome the story stays open, a comment names the reason, its card returns to Ready and the claim is released. A validation that runs past its hour runs once more first, and a second timeout fails the round and goes back to the model.

When a drain's check finds origin's default branch failing validation, it builds only P0 stories and files one under the `errorEpic`, with its card at Ready, P0 and Size S, that carries the failing line and the output's fix commands, with home folders, email addresses and secrets left out. No story is filed while an open one by the repo's own people carries that line, and a story that does gets its fix rounds when its validation fails on it. When none can be filed, the drain says why and carries on (#1787).

A story whose earlier session stopped keeps its branch story/N. A second `dispatch N` or `drain` reuses that branch: it attaches the worktree when it is missing, keeps the commits and uncommitted changes, rebases onto origin's default branch when that is clean (a conflict leaves the branch as it was, and the brief says to merge that branch in, resolve and commit) and tells the new session in its brief to read `git status` and `git log` first.

A session that stops on the turn cap (30 turns) or the 900-second round limit is resumed once on the same Claude Code session before the round counts as failed. Any other non-zero exit is reported with the CLI's own stop reason and the tail of its stderr, in the run log and in the story comment.

## Troubleshooting

### Commits are passing gates that should have blocked them

Git runs hooks only when `core.hooksPath` resolves to a directory holding an executable `pre-commit`. If that config is unset, points at a missing directory or names a non-executable file, git runs no hooks and prints nothing, so every commit succeeds.

```bash
git config --get core.hooksPath      # expect: .githooks
scripts/olivercode health            # FAILs with the exact reason if OliverCode or an adopted repo is in that state
scripts/olivercode sync-hooks        # repairs it in each private and adopted repo
```

For OliverCode, `health` names the fix, `git -C <checkout> config core.hooksPath .githooks`. `sync-hooks` does not walk OliverCode.

Use the relative `.githooks` and never an absolute path, because an absolute one breaks silently when the repo moves.

### Hooks report drift after a gate edit

`health` compares each adopted repo's live hook against the templates built from `core/hooks/`, so every adopted repo diverges after a gate change until `scripts/olivercode sync-hooks` or `update` re-syncs it. An adopted repo outside `privateRepos` is re-synced by `sync-hooks` alone. OliverCode's own hook is rebuilt by `install` and `validate.sh` alone, so `sync-hooks` does not rebuild it.

### `validate.sh` fails with "not a git repository"

`validate.sh` runs `.githooks/pre-commit`, which calls `git diff --cached`, so it needs a real `.git`. An extracted archive without `git init` fails this way, and that is expected.

### Commits from sync-hooks and backlog-setup

`sync-hooks --commit --story REF` and `backlog-setup --apply --commit --story REF` each land every change in one repo as one commit through the helper in `scripts/lib/gitfiles.py`, which never pushes and never skips the repo's hooks.

### `run-tests.sh` ends with an import error on a module name

`scripts/run-tests.sh` runs every test module in its own process through `scripts/lib/smoke_runner.py`, as `validate.sh` does, so two modules that share a name, such as `test_sweep` in `tests/` and in `skills/audit/scripts/`, no longer collide. `tests/test_run_tests_snapshot.py` covers it. `tests/test_drain_canary.py` is one of those modules, so every full validation sends a fake story through the real drain, landing and close (#1118, #1273).
