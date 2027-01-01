# Rules

Each rule has one home here, and every other document points to it by section name. Gates that enforce a rule are listed in `docs/GATES.md`. Words follow `docs/VOICE.md`.

## Framework baseline

OliverCode is the baseline framework for every downstream repo, so it stays small, current and reusable. Every tracked file in framework core is one of these, and a file that is none of them is deleted, merged or moved to the repo that owns it:

- Run: launcher and orchestration entrypoints (`scripts/olivercode`)
- Verify: gates that prove the framework works (`scripts/validate.sh`, `.githooks/pre-commit`, `tests/`)
- Ship: standards and templates that downstream repos inherit (`docs/RULES.md`, `core/templates/project/QUALITY_BASELINE.md`, `shared/project-bootstrap-manifest.json`)
- Support: documents that explain the active surface (`README.md`, `docs/SETUP.md`, `docs/GATES.md`)

A generated report or cache is ignored and never tracked. Downstream repos inherit the baseline through the template and bootstrap path. `docs/CONTRACT.md` lists the requirements and the allowed differences.

- Claude Code is the sole runtime and Anthropic the sole model provider
- `core/templates/project/` is the single template home. Documents and governance scripts ship to downstream repos from there through the bootstrap manifest, and the built hooks ship to each private and adopted repo through `sync-hooks`
- The hooks are written in `core/hooks/` and built into `core/templates/project/`, untracked, by `scripts/build-hooks.py`, which every command that reads them runs first. `.githooks/` links to the built files. Edit the gate files and never a built hook
- Validation is `bash scripts/validate.sh` from the repo root, which wraps `.githooks/pre-commit` and the tests in `tests/`. Downstream repos name their own validation command in their `CLAUDE.md`

## Execution

Every non-trivial change in every repo follows this sequence without being asked. A typo fix needs no spec. The five rules every stage follows, and what each stage does with them, are in `scripts/lib/standard.py`.

1. **Measure the gap.** Count what exists, run what runs and read the live code and what calls it
2. **Write the spec** as a story in the repo's board before any code: the failure it prevents, what is in scope and out, and the watch-out
3. **Rank by the cost of being wrong.** Silent data loss first, then a bypassable security boundary, then a loud and recoverable failure, then cost, then ergonomics
4. **Build one spec at a time,** as `python3 scripts/lib/standard.py build` prints
5. **Read the diff** for stale references
6. **Validate** with the repo's own command and read its exit code. A failing run never counts as completion. Before the commit, run `olivercode commit-check FILE_OR_TEXT` on the draft message: it lists every blocking finding of the commit-msg gate and every voice warning at once
7. **Commit and push** with a message that gives the why

A story with a `Rewrite:` line, or whose title or ask says it shrinks or removes code, lands only when it removes more code and test lines than it adds.

QA runs when the owner asks for it, as a separate pass by a separate reader that verifies by running. For a rendered artifact (an HTML page, a UI, a chart), a linter confirms only that the file is well formed, so render it and look at the screenshot and the console.

Working rules that hold in every session:

- A broken, failing or slow system gets the `diagnosing-bugs` loop before any code changes
- Gate and lint findings get one pass: fix every finding, then re-run once
- Read a file before its first edit, and grep for callers before changing a function signature
- A deterministic script beats a model call, and a targeted grep or line range beats a whole-file read
- A count, list or format check that code can verify runs as a command, and, where `sonnetSubagents` is on, delegated work stays on Sonnet unless the owner names another model (#1663)

`olivercode install` merges Claude Code hook entries into `~/.claude/settings.json`, each pointing at this checkout's script. Every entry is deterministic and fails open with a note on stderr, so a hook's own bug never blocks a commit or a session. `olivercode health` fails when one is missing.

- `session_check.py` (`SessionStart`) reports what would fail silently in the folder a session opened, such as gates git skips, a repo outside `repoRoot` or a scheduled job that is not loaded
- `pretool_guard.py` (`PreToolUse`) runs the guards in one process, and a deny wins over an ask. They refuse a commit that skips the gates (`commit_guard.py`), a commit or push in an archived repo (`archived_guard.py`), an edit or commit in a fleet repo's main checkout (`scripts/lib/main_checkout.py`), a clone or worktree outside `repoRoot`, a clone of a repo that belongs to another device (`otherDeviceRepos` and `otherDeviceOwners` in `olivercode.local.json`) and a `gh repo create` for a folder with no origin (`placement_guard.py`) and where `sonnetSubagents` is on, an Agent call on a model other than Sonnet that the owner never named (`model_guard.py`) and a `git reset --hard` in a main checkout or a tree with uncommitted changes (`reset_guard.py`) and a headless builder's run of the validation command or of the repo's test entry point when that run is the full suite or more than a few test files, since the landing runs the suite once (`suite_guard` in `pretool_guard.py`) and a Monitor or background command that follows the run log, a drain's own log, or runs plain `olivercode watch` (`watch_guard.py`), and a loop that waits on `pgrep` with no time limit or attempt count (`ENDLESS` in `watch_guard.py`). A session waits on a drain with `olivercode watch REPO --until-exit` or follows a heads-down run with `python3 -m lib.cmd_headsdown follow`, each as a background command, never a Monitor, since both already print once on their own and a Monitor would only expire and wake the session to restart it for nothing (#3146). In a chat they also refuse a forked helper, a helper start on a busy computer and one past the chat's limit (`docs/GATES.md`, Helper limit). `policy_guard.py` enforces `.olivercode/policy.json`, asks the owner at a push or a mass delete and, where `contrastComments` is on, refuses a Write or Edit that adds a code comment with contrast framing, `gh_guard.py` keeps one shared GitHub budget, and `memory_guard.py` refuses a memory write that states a rule
- `gh_watch.py` (`PostToolUse`) records a GitHub rate limit seen in command output, and `status_hint.py` (`UserPromptSubmit`) names a story the drain handed back, warns of a costly day, names a long chat or a long computer uptime
- `early-stop-guard.py` and `wip_save.py` (`Stop`) send a turn back to work when it promises work it did not do or hands the work back without an attempt (`_handoff_without_attempt` in `early-stop-guard.py`), or ends with a finding of this session still open (a session records each problem it states with `olivercode found add "TEXT"` and closes it with `olivercode found done ID --story N` or `--reason "TEXT"`; a start note names one open over 24 hours), and snapshot uncommitted work into `refs/wip/` at most every 10 minutes (`olivercode wip list|restore`)

The owner works in one thread. `olivercode drain REPO` builds each story in one fresh headless session, with the model that `route` in `scripts/lib/agent_loop.py` picks for it, and the runner validates the commit and lands it. Run the validation command that the repo's `CLAUDE.md` names before the commit, because the gates miss a build or type error.

### Prepared owner steps

A step only the owner can take (a sign-up, a payment, a key, a one-time code) is prepared to its final screen: the agent opens the page in the signed-in browser, fills every field that is not a secret or payment detail, stops where only the secret and submit remain and queues it with `olivercode owner add --decision KIND --tab URL --after TEXT`. When the owner says it is done, `olivercode owner done ID` prints the check to run and the work that waited on it. Agents never type a password, card number or code.

## History rewrite

A rewrite changes the hash of every commit it moves, so it strands whatever names the old hashes. Only the owner runs one, and the owner approves each force-push. Keep the steps in this order, and log the old and new head of each ref on the rewrite's story.

Before the rewrite:

1. Start no drain (`olivercode drain REPO`) on the repo until step 9 is done. A story whose builder entry names a commit on the branch being rewritten gets its close checked in step 8.
2. Land or discard each open `story/N` branch (`git worktree list` shows them). A branch holding commits the rewritten branch lacks would bring the old history back.
3. Record each branch's head and tree: `git rev-parse main` and `git rev-parse main^{tree}`.
4. Rewrite in a clone so the main checkout that every session shares stays unchanged, and run the repo's validation on the rewritten tree.

The rewrite:

5. Check the tree. The rewritten head's tree must equal the tree from step 3. An author-only rewrite keeps the tree, so a passing `olivercode validated check NEW_SHA` still holds. A rewrite that changes file content needs a new passing validation first.
6. Push each rewritten ref with a lease on its old head, one ref at a time: `ALLOW_FORCE_PUSH=1 git push --force-with-lease=main:OLD_SHA origin main`. The pre-push Gate 1 refuses the push without `ALLOW_FORCE_PUSH=1`, and the permission policy asks the owner before any lease push.
7. Check the remote: `git ls-remote origin main` must print NEW_SHA, and its tree must equal step 3's tree.

A GitHub ruleset on the default branch can refuse step 6. Board setup offers one ruleset that refuses a force push or delete of the default branch and asks for no pull request, and health warns when it is gone. Only the owner's account can change one, so the owner switches the rule off for the push and back on after it, and the rewrite's story records both times. A builder never changes a ruleset.

After the rewrite:

8. Close checks read the builder entries. `complete_story.py` refuses a story whose builder entry names a commit that is not on origin's default branch, with "is not on main; push it first". A story still open after a rewrite gets its new hash logged: `python3 skills/backlog/scripts/log_action.py --config CONFIG --story N --role builder --agent-from-commit --commit NEW_SHA --files COUNT --result "..."`. The old entry keeps its old hash, and `log_action.py` cannot replace it, so the owner edits that entry's Commit line on GitHub, or the story waits. An epic whose builder entries name old hashes is checked the same way when it closes.
9. Each computer that holds a clone runs `git fetch origin`, then `git reset --mixed origin/main` on its main, after `git status` shows no uncommitted change. `--mixed` keeps the files, which match the new tree from step 5. A main checkout is shared by every session, and `reset_guard.py` refuses `--hard` in one, so `--mixed` is the form to use there. Each open worktree gets the same fetch and reset once step 2 is done.
10. Commit hashes in old comments and in each close comment's `Live:` line go stale. They stay as written, and the rewrite's story maps each old hash to its new one so a reader can follow it.

## Project structure

These rules apply to every repo under `<fleet-root>/*` (`docs/CONTRACT.md`). Every repo has `README.md`, `CLAUDE.md` (the only agent-rules file), `docs/repo-structure-contract.md`. OliverCode is the one exception: it has no `docs/repo-structure-contract.md`, because `olivercode bootstrap` stamps that file into adopted repos from `shared/project-bootstrap-manifest.json`, and OliverCode keeps its templates under `core/templates/` with no root copy. Its structure is `docs/SYSTEM-MAP.md`. A repo that has adopted the backlog also has a `docs/backlog-config.json` that names its one GitHub Project, which `skills/backlog/SKILL.md` governs. Every commit message carries a story reference such as `(#53)`.

Managed files stay byte-identical across repos where `shared/project-bootstrap-manifest.json` marks them strict. A change is made first in OliverCode and then synced.

## File locations

| If it is a | Save to |
|---|---|
| Project plan or proposal | `<repo>/docs/plans/YYYY-MM-DD-<slug>.md`, dated, one per plan |
| System or architecture document | `<repo>/docs/<TOPIC>.md` |
| Credential or secret | `.env.local` (gitignored). `.env.example` shows variable names and placeholders |
| Voice and tone rules | `OliverCode/docs/VOICE.md`, linked to `~/.claude/VOICE.md` by `olivercode install` and imported by `CLAUDE.md` |
| Any file that is not part of a repo: a copy, test output, scratch, backup or handoff | The Work folder (`workRoot` in `olivercode.local.json`, default `_work` inside the repo root), where sessions open. `olivercode maintain --fix` moves an entry to the Trash after 14 unchanged days, and the oldest first (by the newest file under each) past 40 entries or 500 MB. A report is delivered in the thread, never saved. The placement guard refuses a file written anywhere else under a watch root, the session folder or the iCloud Drive root, and `olivercode health` lists each loose one only in a folder named in `scanOutside` |
| Agent skill | `OliverCode/skills/` for engineering-method and framework-tooling skills, per "Skill placement". Personal and business skills go to `skillsRoot` in `olivercode.local.json`, and product or vendor skills are real untracked directories under `~/.claude/skills/` |
| Runtime artifact or output | A gitignored directory the repo declares in its `docs/repo-structure-contract.md`. It is generated, never hand-edited and never tracked |

OliverCode's `.gitignore` names `.claude-optimization/memory/`, `.claude-optimization/state/`, `scratch/` and `olivercode.local.json`.

Git history and the Trash are the undo. A story copies aside only what git does not hold. It keeps one copy, which replaces any earlier one, and removes that copy once the story lands.

## No icons

Zero emojis, icons or pictographs appear in code, comments, commits, documents or chat. No hook enforces it, so review does.

## Public and private repos

Every repo separates the public tracked surface (code, documents, templates, validators) from the private operator overlay (tokens, `.runtime/`, `.claude-optimization/memory/` and `state/`, scheduler wiring and machine-specific state). A public or shared repo describes the pattern and never an implementation: no project names (use `[project-name]`), no host paths (use `<workspace-root>` and `<fleet-root>`), no personal identifiers or machine-specific configs.

## Framework boundary

OliverCode is the shared orchestration framework: standards (`docs/RULES.md`), skills (`skills/`), project templates (`core/templates/project/`), shared manifests (`shared/`), documents (`docs/`), a thin launcher (`scripts/olivercode`) and the commit hooks (`.githooks/`). A clone works standalone. Product repos live at `<fleet-root>/*`, and product-specific documents and workflows stay in each project repo. OliverCode holds no logs, telemetry or project credentials.

`~/.claude/` is local and per machine. `olivercode install` writes only the `CLAUDE.md`, `VOICE.md` and `DESIGN.md` links, a link per skill, its hook entries, its `permissions.allow` rules and, when the checkout keeps its memory, `autoMemoryEnabled` and, when run in the owner's terminal, its `autoMode` rules in `settings.json`, the install record `.olivercode-install.json` that `uninstall` reads, and a `.pre-olivercode` backup of anything it replaced. When `~/.local/bin` is not on the PATH it also adds one PATH block, which `uninstall` removes; [SETUP, Backing out](SETUP.md#backing-out) names the shell files.

## Skill placement

The `skills/` folder holds engineering-method skills and the framework's own tooling as git-tracked content, indexed in `skills/INDEX.md`. Any other skill there is drift to remove. To add one, create `skills/<name>/SKILL.md`, add its row to `skills/INDEX.md` in the same change and run `scripts/olivercode install`, which links it into `~/.claude/skills/`. `validate.sh` checks the index and `olivercode health` checks the links. `skills/olivercode-adoption` is the one project-level skill, and `.claude/skills/olivercode-adoption` links to it.

## Documents

Every README and document in OliverCode and in each repo it governs follows this layout. `bash scripts/validate.sh` checks internal references and document-to-code consistency.

### The README

A README opens with the repo name and one sentence on what the repo does, gives install commands a reader can run at once, explains how the system works and ends with a documentation table that links every document. The docs check checks the table.

### Files and where they live

Documents live in `docs/`. `olivercode --help` holds the command list, and `docs/SETUP.md` holds the setup steps and the failures a user will hit, listed by symptom. Each concept has one home, and every other mention points to it by name.

### The backlog

A repo whose `CLAUDE.md` names a `backlog-config.json` keeps its open work in that GitHub Project, which the `backlog` skill maintains, and every repo's Project runs the kanban baseline in `shared/kanban-baseline.json`. The board has no pull-request lane. A repo without a config keeps its open items in its own docs/BACKLOG.md.

A session that works in a repo from outside it, such as from a scratch folder, has not loaded that repo's rules. When it first reads or edits a file there, it reads that repo's `CLAUDE.md`, with the line that names its `backlog-config.json`, and follows it before it edits or delegates there. A request that changes files is filed as a story, as the next paragraph says, before any helper agent starts. When the `CLAUDE.md` has no such line, the session says the repo has not adopted the backlog and asks whether to run `olivercode backlog-setup`.

Every owner request that changes files becomes a story before work starts, except a change to one file of 20 changed lines or fewer that adds no behavior, which commits with the number of the open epic it fits. `skills/backlog/references/story-template.md` defines the body and `check_story_format.py` verifies it. A story that replaces or reworks something removes the old version in the same story and keeps every behavior and the detail the work needs, and its `Deletes:` line names what goes. A request that arrives mid-task is filed and queued without reordering the board, unless the owner says "stop", "do this first" or "drop that"; where it goes in a session's own task list is set by `CLAUDE.md`. Each agent that commits logs it on the story.

The runner builds each story in its own worktree under `_worktrees.noindex` in `repoRoot` (`~/Developer/Repos/_worktrees.noindex` with the default layout, a folder Spotlight skips; `maintain --fix` moves an idle worktree there from the older `_worktrees`), on its own branch, in one fresh headless session. The builder commits and stops. The runner runs the repo's validation, lands the commit on the default branch with `olivercode land`, which merges and pushes it, logs the story with `log_action.py` and closes it on that evidence. A repo with an `engineBranch` setting lands on that branch and its stories close there, and reaching main adds an `on-main` label to the issue. A drain start closes the open stories whose cards wait in QA and whose commits are on the engine branch. The one-story rule, that a chat builds no board story by hand, is stated in `CLAUDE.md`; the runner builds a story through `olivercode drain REPO`, and a session the owner works in files the story and starts that command itself in the same turn, with no owner confirm. A session that watches a drain keeps it going unasked: when `watch REPO --until-exit` ends with a story landed and work left, its `Next:` line says to start the drain again, and that session does so. The exception is a drain that reached its spending cap: its `Next:` line says to ask the owner before another drain starts. When a review reopens work, or a reviewer names a rewrite of an open P0 or P1 story, the session files or reopens the story, or makes the rewrite, in that turn. Each such decision gets an independent second reviewer. A heads down run may rewrite a story its drains stopped, at any priority, once a second fresh reviewer agrees that the new body fixes the fault and asks no less, and a `security` story's body waits for the owner. Deleting data, spending money, sending messages and owner-gated work still wait for the owner. Production deploys, payments, credentials and the owner's rules files stay with the owner. A builder names each problem outside its story that it did not fix on a `Found:` line of its report, and the runner saves it on the findings list with the repo and story, finished or stopped. Nothing closes on a builder's own report, and there is no pull request. A story whose work is already met ends with no commit: it closes on that report, through `complete_story.py --report`, only when a fresh reader passes it as run output for every scenario, and otherwise waits in Backlog. For a story in this repo, `complete_story.py` also confirms the installed checkout at `$OC` holds the commits and that the hook entry or launchd job the story changes is active.

Work ends landed or discarded and never parks on a branch. Before a session stops or reports, it lands what passes validation, fixes what fails, and discards what is superseded with its reason on the story. The pre-push hook and the policy guard refuse any other branch.

An epic closes itself. An open epic closes when it has at least one sub-issue, every sub-issue is closed, at least one as completed, and no open story names it. A sub-issue closed another way counts as settled and the close comment names it. An epic with none completed, an outside author or an owner label stays open. The close script checks after each close and the daily job checks every repo whether or not `dailyRepoChanges` is on, so nobody asks and no model is called.

`olivercode backlog-setup` creates or repairs a repo's Project to the baseline.

### Users and maintainers

Every change works for the person who uses it and for the person who maintains its code. Using is the baseline every install gets. An install is a maintainer only when its settings name an `engineBranch`, and maintaining adds to using for the repo that person maintains. A story that changes code, a skill or a scheduled job says in its Fit line what changes for each of the two, names anything that runs only for the maintainer and says how the person it affects learns of a failure, as `skills/backlog/references/story-template.md` sets out. `docs/GATES.md` lists what runs only for a maintainer.

A check that fails because OliverCode lacks support for the user's setup prints through `cli.gap_line`, so every such gap reaches the user the same way: what failed, the local fix, and that an issue in the OliverCode repo fixes it for good. The text never names an install mode or a role.

### CLAUDE.md

`CLAUDE.md` loads into every session, so every word in it is paid on every turn. It holds only the rules a session must follow from any folder, each as a short paragraph or bullet that says what to do and when. The detail behind a rule lives in the document it names. A repo's own `CLAUDE.md` holds only what is true of that repo.

In a `CLAUDE.md`, a bare path means the repo the session is in, and no machine path is hardcoded. The `audit` skill runs only when the owner names it, except that a size question (how a repo could be smaller, judged by meaning) counts as naming it and runs its cut route, which reports first and files only on a yes.

The memory rule's detail is here. A fresh clone has no `$OC/.claude-optimization/memory/` folder and uses Claude Code's own memory. `scripts/hooks/memory_guard.py` refuses any write that puts a rule into the local memory folder, and it refuses every write to auto-memory under `~/.claude/projects/`.
