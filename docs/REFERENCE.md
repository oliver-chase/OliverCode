# Reference

See [CONTRACT.md](CONTRACT.md) for what a conforming repo must match.

## Folder structure

`sync-hooks` and `health` look for your private repos at the paths `privateRepos` names. `sync-hooks` also walks `repoRoot`, or the folder that holds OliverCode when it is unset, for adopted repos, and leaves out `_worktrees.noindex`, `_archive` and every other `_` folder.

When your repos share a parent that is not OliverCode's, set `repoRoot` and name each private repo under `privateRepos`.

Machine paths go in `olivercode.local.json` at the OliverCode root, which is gitignored. Copy `olivercode.local.example.json` and fill in:

- `privateRepos`: private repos that get the private hook variant and a hook check
- `skillsRoot`: the folder for personal skills, which the skill checks read
- `repoRoot`: the one folder that holds every repo. The example leaves it unset (`null`), and unset it is the folder that holds OliverCode. Any folder outside the synced ones works, such as `~/Developer/Repos`. Worktrees go in `_worktrees.noindex`, which Spotlight skips, and backups in `_archive` under it. It must sit outside every synced folder
- `schedules.retiredNames`: names that a scheduled task must no longer mention, which `olivercode health` enforces
- `schedules.labelPrefixes`: the launchd label prefixes that `olivercode health` treats as yours
- `timeZone`: the zone times print in, such as `Europe/London`. Unset, or `local`, times show this computer's zone
- `engineBranch`: the branch of OliverCode a maintainer's stories start from and land on. Unset, the install is a user's install
- `otherDeviceRepos` and `otherDeviceOwners`: repo names and GitHub accounts that belong to another of your devices. Every fleet walk skips the repos, `olivercode health` fails for a checkout of either under `repoRoot` and names the fix, and the clone guard refuses to clone them. No agent creates a GitHub repo from a folder that has no origin: it reports the folder to the owner, and [Step 4](SETUP.md#step-4-set-up-each-repo) creates one by name only after their yes
- `watchRoots` and `allowOutside`: the folders `olivercode place` scans for strays, and checkouts allowed to stay elsewhere
- `maxBuilders`: how many builder sessions drain runs at once across every repo on this machine. Unset, it is half the cores or the memory in GB less 4, whichever is smaller, never below 1. A drain starts at no more than 4 and rises up to that figure, which is 4 on an 8-core 8 GB Mac and 12 on a 24-core 64 GB one. It rises and drops as `validationTurns` does. A drain that holds no builder starts one within the limit, however busy the computer is. It adds one more only when 2 minutes have passed since its last start, the 1-minute load is at most the core count and macOS memory pressure reads below warning. Pressure that cannot be read counts as normal. A drain stops no running builder for load or memory
- `validationTurns`: how many validations run at once on this machine. Unset, it starts at 1, up to the smaller of the cores divided by 3 and the GB of memory divided by 5 (a saved `maxBuilders` caps it lower). It and `maxBuilders` rise one step after 2 minutes of room, which includes the load less OliverCode's own CPU being at most the core count, and drop one step when memory pressure rises, under half the hour's GitHub points are left, or the load passes the core count with none of OliverCode's own processes among the three busiest. Load never takes a limit under a saved value, each drain starts from the saved values, and a limit named in `fixedLimits` never moves. `olivercode health` prints an [INFO] line to raise a fixed one after 20 minutes of waiting in 7 days with room, or lower it when the load or the hour's GitHub points say so
- `dailyCapDollars`: once a day, a prompt in a chat gets one warning line when the sessions on this computer, chats, helpers and builds, have recorded more than this many US dollars at API prices since local midnight, which is not a bill and stops nothing. Unset, it is 100
- `maxHelpers`: how many helpers one chat runs at once. See `docs/GATES.md`, Helper limit
- `dailyRepoChanges`: off by default, so the daily job fast-forwards and commits in no adopted repo and files no story. Finished epics still close. Set it to `true` to turn on what "What daily maintenance changes when you turn it on" lists
- `clearToolCaches`: the tool caches the daily job may clear, any of `"npm"`, `"pip"` and `"brew"`, such as `["npm", "brew"]`. It ships empty, so no cache is cleared, because your other work shares them. See "What daily maintenance removes and reports"
- `voiceFile`: the owner's own voice file, which `install` links as `~/.claude/VOICE.md` in place of `docs/VOICE.md`
- `designFile`: your own design file, which `install` links as `~/.claude/DESIGN.md` in place of `docs/DESIGN.md`. `install` keeps a `~/.claude/VOICE.md` or `DESIGN.md` you already have and prints `[KEPT]`

`OLIVERCODE_SKILLS_ROOT` overrides `skillsRoot`. A layout the scripts cannot resolve degrades to WARN and skips, and a WARN is no coverage. If `sync-hooks` reports every repo as skipped, `privateRepos` or `repoRoot` is wrong.

## What daily maintenance changes when you turn it on

What `dailyRepoChanges` turns on, and what runs either way, is in `docs/CONTRACT.md`, "What repairs itself".

## What daily maintenance repairs

`olivercode maintain --fix` makes these repairs. Without `--fix` it names what it would change and changes nothing.

- **links**: a dangling `~/.claude` rule or skill link is re-pointed by `install`
- **worktrees**: the record of a worktree with no folder is pruned, and an idle worktree in the older `_worktrees` folder moves to `_worktrees.noindex`
- **branches**: a merged local branch is deleted with `git branch -d`. A branch of a closed story, parked 14 days, is snapshotted to `refs/olivercode/snapshots/` and then deleted, but only under a `maintain-branches` standing rule
- **tidy**: a merged or landed clean worktree is removed, and an origin branch whose changes main holds is deleted. A worktree with uncommitted or unmerged commits stays for you
- **icloud**: git files that iCloud evicted are downloaded
- **copies**: a byte-identical numbered sync copy is deleted, and an older one moves to `_archive/stray-copies`. A newer copy stays for you
- **gitsync**: a plain `.git` folder inside a synced `repoRoot` moves to `.git.nosync`, with `.git` linked back to it
- **hookspath**: an absolute `core.hooksPath` is reset to `.githooks`
- **retiredjob**: the launchd job of a removed command is unloaded and its plist deleted
- **state**: lock files that no process holds are removed, and logs over the size limit are cut
- **run folders**: folders a crashed run left are removed
- **checkout**: a clean OliverCode checkout is fast-forwarded to `origin/main`

## What daily maintenance removes and reports

Beside its other repairs, `olivercode maintain --fix` handles what OliverCode's runs leave on the disk. Without `--fix` it names what it could remove, with the count and size, and removes none. An entry a process holds open or works in stays, as does a link, and when that check fails nothing is removed and the report says why.

- **Removed: land logs.** `land-REPO-STORY.log` and `landSTORY.log` in the `land` folder of the OliverCode home, unchanged for 14 days. A story comment can name a log that is gone. A removed log's `.lock` file goes with it unless a land holds it. Other names stay
- **Removed: base worktrees.** A detached `REPO-base-` worktree in `_worktrees.noindex`, on a commit an origin branch holds and unchanged for 3 days, which git removes without force. One with any change, untracked file or local file, such as an env file, stays and is listed
- **Reported only.** The folder and size of each of these that exists: package and tool caches, your cache folders, Claude Code scratchpads, chat transcripts, chat side notes, the log backups in the OliverCode home and the Python cache folders under `repoRoot`. A folder that cannot be read in full reads `unknown`. No line that gives a size counts as a failure or adds to your owner queue, the lines of a run without `--fix` included, and a run with no failure writes them only to `maintenance.log`
- **Cleared only when chosen.** Name a tool in `clearToolCaches` in `olivercode.local.json`. When its cache is over 2 GB, `--fix` runs that tool's own command, `npm cache clean --force`, `python3 -m pip cache purge` or `brew cleanup`, and reports the size before and after. It reads each tool's default cache folder. It runs none while a drain, land, validation or test run is in progress, or when the processes cannot be listed. A package install running at the same time is not detected. `brew cleanup` also removes old installed versions and keeps recent downloads, and a cleared cache is downloaded again at its next use

## What a headless run costs

Every `claude -p` call that OliverCode starts runs with an empty strict MCP config, so no connector loads, and with Read, Edit, Write, Bash, Grep and Glob allowed. Each round of `drain` appends one JSON line to `run-log.jsonl` in the OliverCode home folder with the story, round, model, input, output, cache read and cache write tokens, the cost when Claude Code reports it, the time the row was written, and the CLI's stop reason and stderr tail for a round that did not finish cleanly.

Its `kind` is `build`, `read`, or `overhead` for any other call a run logs: bug intake, the second reviewer's judgement, and the call that adds a Files area, logged as `story-N-files`. Its `session` is the Claude Code session id, and a row without one, such as an older row, is of an unknown session. A resumed session reports its total cost, so its row records that total minus the cost the stopped row logged for the session. It records the reported figure when the stopped row has no cost or the report is lower. Sum that file by story to see what a story cost.

Every row names the commit of the OliverCode checkout that wrote it. At 256 KB the file rolls to `run-log.jsonl.1`, and the backup it replaces moves to `backups/` in the same folder, where nothing deletes it.

Each daily `maintain --fix` also adds one row with each health failure and warning. On a maintainer's install it adds the tested commit and the suite's exit code and test count to that row. A user's install runs no test, and its row holds no suite result.

Each validation `drain` starts, the base branch's and a batch's one included, and each one `promote` starts adds one row marked `"check": "validation"` with the story of a `story/N` branch, the repo slug, the end time, the seconds it waited for a validation turn (`waited`), the seconds it then ran (`seconds`), the exit code and the 1-minute load read at the end. From the test runner's own lines it adds the number of tests, the first (`processes`) and highest (`processes_most`) number of test processes and what set the first, and a failed run adds its failing line, cut to 300 characters. A figure that cannot be read is left out.

Each run `olivercode land` makes adds the same row, and a landing that reuses a recorded pass adds none. A builder's own test runs and a validation script started by hand get no row.

A story gets one fresh reader after its validation passes when it is M or larger, is P0, is labeled `design` or `security`, has a `Removes tests:` line, or touches a safety file. The safety files are `cmd_land.py`, `land_gate.py`, `cmd_drain.py`, `drain_io.py`, `drain_story.py`, `agent_loop.py`, `log_action.py`, `complete_story.py`, `live_check.py`, anything under `core/hooks` or `scripts/hooks`, and `policy.py`, `main_checkout.py`, `placement.py`, `placement_gate.py`, `repo_gates.py`, `repo_state.py`, `gh_budget.py` and `gh_cost.py` under `scripts/lib`. The runner checks both the Files area and the files the build's commits change, while the builder's brief names the reader from the story alone.

A finding sends the story back: one short fix session gets the story, the diff and the finding, and the reader reads the commit again. A changed validation failure earns another fix session. The builder stops when two rounds in a row change nothing in the worktree, which moves the story to Backlog and queues it for you, when two rounds in a row fail validation with the same failing tests or output, or when the story's spend, carried across drains, reaches $12. A second findings verdict from the reader in the same build, in any wording, holds the story. Nothing is pushed, the branch stays in its worktree, the story goes back to Ready and one comment on it names both the earlier and the latest finding. A reader that cannot run holds nothing.

Claude Code has no flag that loads only the skills a story names. `--disable-slash-commands` drops every skill and saved only about 1,000 tokens of a 42,000-token start in a measured run, so the headless runner loads skills as an interactive session does. The start size is mostly the global rules files and tool definitions.

Each headless session starts with the project's settings only by default: `claude -p` gets `--setting-sources project,local`, and the owner's `~/.claude/settings.json` contributes only OliverCode's own hook entries, so the commit gates and the pretool guards still run. The run refuses to start when those entries are missing. Set `OLIVERCODE_PROJECT_SETTINGS=0` to load the owner's current setup instead. Each headless session also skips the repo placement scan at start.

## How a headless builder finishes a story


One run holds a repo at a time, whichever thread or terminal starts it. `drain` takes a lock for the repo in `runs/OWNER__REPO.json` in the OliverCode home, which records the process, who started it, since when, the stories building, the queued stories and the last heartbeat, written every minute. A second `drain REPO` for a repo whose lock is live starts no builder and adds nothing, because the holder reads the board on every pass. The command prints who holds the run, since when, and what it is building. A lock whose process is gone, or which has not reported for 30 minutes, is dead: the next run takes it over, says so, releases the dead run's claims and resumes the queue from the board. Runs in different repos hold different locks. `drain REPO --parallel N` is one run, so its builders are the only builders in that repo. While a run is active, a desktop session that starts or resumes in the repo is told the story in flight and that requests are filed as stories and join the queue.

`drain` finishes each story with the `work_story` code. The builder works in a worktree that `olivercode worktree add` prepares, so hooks and the virtualenv exist before its first commit. When the loop's validation passes, the story is landed with `olivercode land`, commented, closed and its card queued to Complete. The builder's brief says it commits by explicit path and stops, and it never validates, lands, logs or closes.

Before each of the loop's validations the runner fetches origin's default branch and rebases the story's commits onto it, squashing first a branch that holds a merge commit, so the landing reuses the pass unless that branch moved since. A failed fetch, uncommitted changes, a detached HEAD or a failed rebase leaves the branch and the files as they were. When the rebase failed because the two branches conflict, no validation or reader runs: the builder gets the conflicting files and is told to merge that branch in, resolve them and commit. This counts as a failed validation, and a story that ends stuck or at its spend backstop on a conflict waits in Backlog with a comment that names the files.

In the other cases validation runs and the landing decides. A story counts as landed when a commit that names it is on origin's default branch, which the runner checks in the main checkout, so a story whose worktree is already gone is reported landed with exit 0. A story is closed only on that evidence, with one exception: when the builder made no commit and changed no file, a fresh reader judges its report. A report it passes as run output for every scenario closes the story, and otherwise the story waits in Backlog with the unproven scenarios named. On any other outcome the story stays open, a comment names the reason, its card returns to Ready and the claim is released. A validation that runs past its hour runs once more first, and a second timeout fails the round and goes back to the model.

When a drain's check finds origin's default branch failing validation, it builds only P0 stories and files one under the `errorEpic`, with its card at Ready, P0 and Size S, that carries the failing line and the output's fix commands, with home folders, email addresses and secrets left out. No story is filed while an open one by the repo's own people carries that line, and a story that does gets its fix rounds when its validation fails on it. When none can be filed, the drain says why and carries on.

A story whose earlier session stopped keeps its branch story/N. A second `drain` reuses that branch: it attaches the worktree when it is missing, keeps the commits and uncommitted changes, rebases onto origin's default branch when that is clean (a conflict leaves the branch as it was, and the brief says to merge that branch in, resolve and commit) and tells the new session in its brief to read `git status` and `git log` first.

A session that stops on the turn cap (30 turns) or the 900-second round limit is resumed once on the same Claude Code session before the round counts as failed. Any other non-zero exit is reported with the CLI's own stop reason and the tail of its stderr, in the run log and in the story comment.

## Disk space and leftovers

A drain reads the free space on the disk that holds the repo's worktrees each time it picks stories. A read that fails counts as room. Under 10 GB, it first runs its removals, once a run, and while still short it starts no builder, even with none held, and stops no running one. A builder starts again at a pick that finds 10 GB or more. With nothing building or landing the run ends, and its log, run-end row and closing notification give the free space. A drain that ends on its own and does not restart on new code reads bug intake, then removes what daily `maintain --fix` removes of run folders, temp leftovers, old land logs and base worktrees, under the same rules, and its log says how many went. A failed removal is one log line and changes neither the result nor the exit status. A stopped or crashed drain removes nothing, which leaves it to the daily job, and no drain runs a tool cache command. Outside a drain nothing watches free space.

## Repeated blockers

`olivercode maintain --fix` reads the failure log with no model call. A gate and reason that appear 3 or more times, from a guard the tree still has, are reported with the latest time. It files nothing, and a blocker seen twice is not reported. A guard or session start check that raises and fails open writes gate `hook-crash` with the exception, which bug intake reads: it runs per repo (the drained repo), takes a drain crash, a fatal stop, a refused close, red CI on the repo's engine branch and a hook crash, has a fresh reader check each signature once, and files a story for a bug or regression in that repo under the `errorEpic` of its own `docs/backlog-config.json`. A fault in OliverCode's own code files in the origin of the user's OliverCode checkout under that checkout's `errorEpic`. A repo with no backlog config files nothing and the run says which file is missing. Gate blocks never file a story. All of this runs for a maintainer, whose settings name an `engineBranch`. A user's install reads and files nothing in an OliverCode checkout, reads no hook crash, worker crash or landing queue crash, files no bug whose root cause is in OliverCode's code, and runs no clean-clone suite.

Slow validation story, part of bug intake for each repo with a backlog config, at a drain's end: when each of a repo's newest 3 counted drain validations ran past its budget, one speed story is filed under the `errorEpic` with its card at Ready, P1, Size S and, where the backlog config defines Work type, Story, within the daily filing limit. The budget is the backlog config's `validationBudgetSeconds` when set, else 1.25 times the repo's usual time on this computer rounded up to 10 seconds and kept between 60 and 300, else 300. The usual time is the lower of its record in `bug-seen.json` and the median of the newest 10 counted validations, once 10 are counted, so it only tightens. The story names the budget and where it came from, the 3 times, up to 5 slowest test modules from the saved timings or none recorded, and an older test runner copy.

It asks for those parts to run faster with times recorded before and after and every test and assertion kept, closing does not require reaching the budget, and it has no Files area line, so the drain names its files. A repo gets one per budget: none is filed once `bug-seen.json` records it, while an open issue carries its signature, or while the slowdown check has an open story it filed or named for the repo's test run. Later rises stay with the slowdown check. A closed speed story is known only to the computer that filed it.

Each such run prints one line with the repo, the shortest of the 3 times, the budget and the slowest module. With no `errorEpic`, a spent daily limit or an unreadable GitHub, nothing is filed, that line goes to stderr with the reason, and a later run tries again. A validation's time is its landing row's seconds, which leave out a build's wait for a turn, and a validation with a reader of its story, or another landing of the repo, between it and its landing is not counted; a chat build is never counted, so a repo built by hand is never reported. It reads the run log with no model call and starts no session.

Slowdown check, part of bug intake for each repo with a backlog config: a rise in a size's stage minutes or tokens per story, a fall in its first-time passes or a rise in the repo's clean test run, as bug intake confirms it over every kept run-log row of the repo's owner and name, goes to one fresh reader after the failures, within the same reading and filing limits. The reader gets the figures, both sets of stories with their landed commits, changed-line counts, models, stop reasons and OliverCode commits, and for a test run every commit landed across both sets and the slowest saved test modules.

A regression is filed as one P1 story in Ready under the `errorEpic`. A story filed, or an open story that covers the cause and gets the figures as a comment, is named in one owner queue line with the figures. A regression that cannot be filed gets the line with the proposed fix and the reason, and is not filed later. An explained rise gets no story and no line, and `bug-seen.json` keeps the reason. The next typed prompt in an interactive OliverCode chat says an open line once. A rise is read once and reopens no story. When the newest 15 figures are back under 1.25 times the earlier figure kept at that reading, or for first-time passes under 15 points below it, bug intake closes the line and a later rise is read again. With no verdict, or when GitHub or git cannot be read, nothing is recorded and a later run reads it again.

A confirmed rise in a scheduled task's tokens per run, read after the repo's, goes to one fresh reader with both sets of runs, their tokens and models and the task's `SKILL.md` text. A task names no repo, so no story is made: a regression gets one owner queue line with both figures and the proposed fix, an explained rise keeps its reason, and the rise is read once across all repos until it recovers the same way, over the newest 10 runs. With no confirmed rise it makes no model call.
