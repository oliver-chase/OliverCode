# Gates

A failed gate blocks the commit. This review (#2835) judges each commit, push and landing gate below by what it has actually caught: counts come from `~/.olivercode/failures.log`, real catches only (test-fixture repos such as `tmp*` scratch checkouts and the professional-skill-suite harness excluded), over the one window the log covers on this machine, 2026-12-09T22:23Z to 2026-12-11T03:15Z. A chat-time guard such as Helper limit or Permission policy guards a tool call, not a commit, push or landing event, so it sits outside this review. Nothing below is removed; the owner picks next.

The gates guard against honest mistakes and careless agents. A commit that rewrites the hooks in the same commit is out of scope, because git runs the hook from the working tree, and `olivercode health` catches a changed hook afterwards.

## Validation

`bash scripts/validate.sh` runs every active check from the repo root:

- With no argument it runs the pre-commit gates, reference integrity (`scripts/lib/reference_check.py`), the docs check, the size warning (`olivercode limits check`, which never fails the run), the bloat and code quality checks, and the tests
- Outside CI a low-risk change runs only the test files that name what it changed (`olivercode validated touching`). Every test runs for a removed file, an added line that deletes files or handles a secret, a change to validation, landing, hooks, install, maintain, shell or config files, code no test names, or `OLIVERCODE_FULL_SUITE=1`. CI always runs every test
- `--tree` is the same as no argument, because the pre-commit gates always scan every tracked file; any other unknown option exits 2 and records nothing
- `--gate NAME` runs one gate alone, where `NAME` is one of the commit gates listed below
- `--check-repo <dir>` runs the bloat and code quality checks on another checkout
- `bash scripts/run-tests.sh` runs the test suite from a clean clone of HEAD under a temporary HOME. On record (#2835): bloat, code quality, references, docs and the size warning run only from `validate.sh` (`bash scripts/validate.sh --gate NAME`), and `build-hooks.py` wires `failure-log.sh`/`GATE_NAME` into the pre-commit, pre-push and commit-msg hooks only, so none of these five ever writes a row to `~/.olivercode/failures.log` — the same no-record gap this review names for Update, Live run and Daily record below. Judged on cost and what each guards instead, each run alone on this checkout: bloat (`repo_checks.py bloat()`, 38 lines of the shared 302-line file, archive-style directories, 0.2s) keep; code quality (`repo_checks.py quality()`, 27 lines of the same file, TypeScript size and Python syntax, 1.0s) keep; references (`reference_check.py`, 225 lines, broken markdown links and repo paths, 0.2s) keep; docs (`docs_check.py`, 125 lines, docs drift against code, 0.05s) keep; size warning (`limits.py`, 118 lines, never fails the run, 0.6s) keep — each costs under a second and together they are the only landing-time check on code the commit gates never scan.

### Throughput and the one entry point

`bash scripts/validate.sh` is the one entry point. A validation that a drain, `olivercode land` or `olivercode promote` starts, in any repo, first takes one of the computer's turns: as many as `validationTurns` in `docs/REFERENCE.md` allows. With every turn held it prints one line and waits. Its time limit and recorded seconds, and `promote`'s timing, start when it holds a turn, and a landing that waited first fetches and rebases, outside its 600-second retry budget. A turn is free when its run ends or its holder is killed. A validation takes none, and runs at once, inside another validation, when the OliverCode home cannot be written, or when a person or a builder session starts the repo's own command, and neither the audit's done check nor health takes one. `maxBuilders` limits how many builds run together, the running validations share their test processes, and `olivercode land`, the builders, the audit's done check and health all start validation through it.

A landing the weakened-test gate refuses, or a no-commit report with no `Run output:` line for a scenario, goes back to the builder once with the refusal and the ways out (restore the assertion, or end the reply with the named `Removes` line, which the drain adds to the story body), and the story stays In Progress for that round. A second refusal moves it to Backlog.

- The gates that share no state (pre-commit, bloat, code quality, references, docs, size limits, smoke tests) run in parallel, at most `OLIVERCODE_VALIDATE_GATES` at once (default: the cores the outside load leaves free, at least 1), each holding a test slot. A `=== validate: gate ... ===` line prints as each gate starts and as it finishes with its seconds, and `olivercode land` shows the same lines while its full log fills. Their output replays in the order above with the same `=== validate: ... ===` lines, and any failing gate fails the run with that gate's exit code. The smoke tests run each test module in its own process, `OLIVERCODE_VALIDATE_JOBS` at a time. Unset, that is the core count less the larger of the processes other validations hold and the outside load rounded down, which is the 1-minute load less the CPU of OliverCode's own test runs (read once, at the run's start, #2420, #2433), bounded by the available memory in whole GB divided by 0.5 GB, never under 2 on more than one core with no other validation running, and the core count less those other processes and the load when memory cannot be read. The 0.5 GB is the largest measured peak of one test process with its children plus a margin, floored for suites with larger processes. Other validations' processes come off the core count only, so a reading that holds their memory is not counted twice. Each running test unit holds a locked slot file in the OliverCode home, which its runner takes before the unit and gives back after it, and which is free again when the runner ends or is killed. So a runner that starts while others run takes only what they leave of the cores and the memory in GB, waits while they hold every core, and takes at least 1 when a core is left. Validation gates hold slots in the same pool and lend theirs to the runner they start. A run that holds a validation turn is a landing's: while other runs' slots keep it short, they take no new one. While units wait, it counts again and starts more at once, up to what a runner starting then would take, counting each of its own processes at 0.5 GB already out of the available memory. It stops no running unit to give a process back. It splits long modules for the most processes the computer could give it, keeps a number you set from start to end, and prints the number with what set it at its start and each time it rises
- A run keeps a time budget of `OLIVERCODE_VALIDATE_TIMEOUT` seconds (default 5 minutes, set from measured runs with headroom and scaled up to twice by the machine's load per core, and set at twice the base whatever the load when memory or another validation would bound the test processes as the run starts). Past it, the run stops the gates still running and fails with exit 124 and a line that names each one, its seconds and the load, with the command that reruns that gate alone

Hook drift fails validation: OliverCode's hook, the public template and the private template run the same gates, each gate's body lives once in `core/hooks/gates/`, and `scripts/build-hooks.py` assembles the four hooks (two pre-commit templates, pre-push and commit-msg) from one ordered gate list. The built hooks are untracked, and install, bootstrap, sync-hooks and `validate.sh` build them before reading them.

Hook enforcement fails open: a repo with an unset or broken `core.hooksPath` runs no gates and prints nothing. `olivercode health` fails for OliverCode and each adopted repo (`docs/CONTRACT.md`) whose `core.hooksPath` is unset or wrong, unless the repo records an exception. Its line names the fix: `git -C <repo> config core.hooksPath .githooks` for OliverCode, and `olivercode sync-hooks REPO --commit --story N` for an adopted repo, which syncs that repo alone.

`.github/workflows/framework-ci.yml` runs `validate.sh` (health checks the machine, so CI skips it) and the install rehearsal on every push to main or staging and on every pull request into main, so `olivercode promote` finds a passing check on staging's head before it fast-forwards main to it. `validate.sh` includes `tests/test_drain_canary.py` through the smoke tests, so each run drives a fake story through the drain. The local commands and this workflow both check a change.

## Commit gates

| Gate | What it blocks | OliverCode and adopted repos | Private variant |
|------|---------------|:---:|:---:|
| Secrets | API keys, tokens, JWTs and private keys in any staged file. A placeholder passes by its value, such as `EXAMPLE` or a run of `x`, or on a line that carries `secret-scan: allow` | 1 | 1 |
| PII | Host paths, email addresses and personal data in staged code and config. Tests and mocks are scanned, with example addresses and fake home folders allowed. `*.env.example`, `.gitignore`, `docs/PII-GATE.json` and `.githooks/*` are skipped, and a repo lists files that must hold a pattern under `exempt` in `docs/PII-GATE.json`, each with a reason. A personal commit identity, and a known personal address in any file, block as "Personal addresses" says | 2 | — |
| Owner identifiers | A staged file that names an identifier the gate derives from git and config, described below. Markdown and tests are scanned. It names the file and line, and skips where nothing can be derived | 3 | 2 |
| Archive files | Backup and temporary files with extensions `.bak`, `.tmp`, `.swp`, `.swo` or trailing `~`, typically editor artifacts that should not be committed. The same gate blocks a staged `.py`, `.sh`, `.ts` or `.tsx` file whose added lines name a story as `#N` in a comment or docstring, run wider than `lineWidth`, or sit in a function longer than twice `functionLines` with no `Long function:` story line or `longFunctions` record that allows it (past `functionLines` it only prints a note), all read from `docs/LIMITS.json`; code already in the file passes | 4 | 3 |

`sync-hooks` deploys the hooks to every repo in `privateRepos` in `olivercode.local.json` and every adopted repo, a checkout under `repoRoot` that holds `QUALITY_BASELINE.md`, and sets their `core.hooksPath`. A repo in `privateRepos` gets `core/templates/project/pre-commit-private`. An adopted repo outside that list gets the variant its GitHub visibility names, and the public one when `gh` cannot read it. It writes nothing in a repo with its own hooks path, one `otherDeviceRepos` or `otherDeviceOwners` names or one GitHub archived, and names each as skipped. It does not touch OliverCode's own hook, which `install`, `bootstrap` and `validate.sh` build. `install` sets `core.hooksPath` in the OliverCode checkout when it is unset. On record: Secrets (`secrets.sh`, 41 lines, 1.6s run alone over this tree's 310 text files) caught 1 real row (642 more in the window are test fixtures exercising the pattern); PII (`pii.sh`, 112 lines, 0.8s) caught 4; Owner identifiers (`owner-identifiers.sh`, 120 lines, 0.4s) caught 1, ever, the thinnest record of the four; Archive files (`archive-files.sh`, 44 lines, under 0.01s) caught 77, and its lean-baseline half logs separately as "Code style" with 90 more. Keep all four — each runs in the one shared pass, so none costs anything to keep beyond what the others already pay for, and a leaked secret, address or identifier cannot be recovered once pushed.

The private variant drops the PII gate because a private repo holds personal data by design. `build-hooks.py` generates the four templates; OliverCode's own hooks link to them, and it never builds a variant repo's hook.

A gate reads its config (`docs/PII-GATE.json`, `docs/IDENTIFIER-GATE.json`) from HEAD, so a commit that edits the config does not exempt itself. Bootstrap writes the public variant, which runs the PII gate, when it cannot read a repo's visibility.

### Personal addresses

A public repo keeps its owner's personal address out of commits and files. An address is personal when its domain has a dot, the safe pattern (`SAFE_EMAIL` in `skills/audit/scripts/portability.py`, such as a noreply or test address) misses it and no `publicAddresses` entry covers it. It is yours when it equals `user.email` or the name beside it equals `user.name`. The comparisons ignore case.

| Check | Where | What it refuses |
|-------|-------|-----------------|
| Commit identity | PII gate, never in a tree scan | A personal committer address, and a personal author address that is yours |
| Known addresses in files | PII gate and tree scan | A staged text file that holds a personal address found in an author or committer field of `git log --all`, or in `user.email`. Only `docs/PII-GATE.json` is skipped, no exemption applies and the output names the file and line numbers, never the address |
| Unpublished commits | Pre-push, beside the public `pre-commit` only | A commit that no remote-tracking ref or remote commit holds and that carries your personal author or committer address |

`publicAddresses` in `docs/PII-GATE.json` lists the work or contact addresses published on purpose, each an exact address or an `@domain` entry. It is read from HEAD, so commit it first under a noreply address. It lifts these three checks only, so a file that holds such an address still needs `exempt` for the PII pattern.

Limits:

- A merge, a rebase, a cherry-pick and `git commit-tree` are checked at push
- `git push --no-verify`, a merge made on GitHub, a clone without the hooks and the tagger of an annotated tag run no identity check. GitHub's email privacy settings cover its own merges
- A personal address passes as another person's when it differs from `user.email` and its name differs from `user.name`
- No check rewrites a commit. A push to a bare URL from a clone with no remote-tracking refs reads the whole history
- A personal address new to the repo can still sit in an exempt file
- Anyone who can commit can add a `publicAddresses` entry, which shows in the diff. The owner identifier gate still reads that list, so an exact entry that names the owner also needs its `localData` entry
- A repo whose visibility could not be read has the public hook until `olivercode sync-hooks` reads it

### Portability

Every variant's repo-local step, ahead of `pre-commit.local`, runs `skills/audit/scripts/portability.py --staged` when the index holds a `SKILL.md`. It scans, as the index holds it, each skill that holds an added or changed file, and refuses the commit with each finding and its fix. `portability.py --help` lists the finding kinds. Validation runs the hook over the whole tree, so it scans every skill the repo tracks, except under tests, fixtures, node_modules, .venv, __pycache__ and dot folders. An OliverCode checkout runs its own copy of the scan and any other repo the installed audit skill's. With no python3 or no copy that has `--staged`, the hook prints that portability was not checked and passes.

- Opt out: `portable: "false"` under `metadata:` in the frontmatter of a `SKILL.md`. It counts when HEAD holds the line too, when HEAD does not hold the skill, or when the commit's only change to that skill adds it, so commit the line alone and the other changes after it. Each commit that scans an opted-out skill prints it
- Accepted rows: `Accepted: <kind> <file> - <reason>` in `docs/AUDIT-ACCEPTED.md` drops a finding. It is read from HEAD, so commit the row before the finding

Limits:

- A commit that only deletes files from a skill is caught by validation, because the hook lists added and changed files
- An absolute link, or one that leaves its skill folder, is not followed
- `git commit --no-verify` skips it until the next validation, and a computer without the audit skill, such as another repo's CI runner, checks nothing
- A repo with its own hooks, and one whose hooks `sync-hooks` keeps, gets the check when you add `python3 "$HOME/.claude/skills/audit/scripts/portability.py" --staged` to the executable `pre-commit.local` file its hook runs, where it reads the staged list on stdin, or pipe `git -c core.quotepath=off ls-files` into that command in the repo's validation. No hook check has to go. On record: `portability.py`, 400 lines, 0.3s run alone over the whole tree; logged together with the audit sweep and the engine-only check as "Repo-local gates", 89 real catches, the busiest named commit gate after Code style. Keep — folding three checks into one pass is for simplicity, not speed: portability costs 0.3s and engine-only about 4s, but audit sweep alone measured 45s over the whole tree (below), so the shared name hides which of the three is actually slow

### Kept hooks

`sync-hooks`, the hook sync `update` starts and `olivercode bootstrap` compare a repo's hook files with the new ones before they write. A repo that would lose a check keeps its hooks, and each `[KEPT]` line names the check and the file to delete to accept the loss:

- A check is a `GATE_NAME` line in the hook, or a marker for a check with no name of its own: the size baseline cap (`SIZE-RAISE-1`)
- A hook file the shared source did not build, or a `pre-commit` or `commit-msg` that names no check, is kept because its checks cannot be listed. A leftover `pre-commit-private`, which a sync deletes, is compared too
- When `core.hooksPath` is unset or names another folder, each hook git runs from there counts, because a sync moves the path to `.githooks`. A repo with its own relative hooks folder is skipped as above

In a kept repo `sync-hooks` writes and commits nothing, the test runner and `validate.sh` included. `bootstrap` writes no hook file and stamps the other files. `health` still reports the repo as out of date.

Both commands, and the daily repair, also keep work made by hand. Each such path is named:

- A hook file or shipped test runner copy that differs from the incoming copy and holds uncommitted work, or is a link, keeps the whole repo in `sync-hooks`. In `bootstrap` such a hook keeps every hook. Leaving the file keeps the edit. Deleting a link or an untracked file, or restoring any other file's committed copy, discards it
- `sync-hooks` leaves a runner copy that matches no shipped version, a link to one included, and still syncs the hooks. With `--commit` they stay uncommitted while that copy holds uncommitted work
- `bootstrap` leaves a strict file that differs from the current copy when it matches no shipped version, holds uncommitted work or is a link. A hook is shipped when an OliverCode commit held it or its hook sources build it, and a kept hook keeps every hook. Deleting the file takes the current copy
- `sync-hooks` still replaces a committed hook edit that keeps every check
- Nothing is written through a link that leaves the repo
- `bootstrap` writes no `scripts/validate.sh` where an npm script already validates the repo

To keep a check, move it into `pre-commit.local` in `.githooks/` or list it in `docs/SUITE-CHECKS.json` (see "Repo-local hook"), then delete the named file. Both run at commit, so a commit message or push check cannot move there. To accept a loss, delete each named file and run the command again, with or without `--commit`. A check that kept its name and now checks less is not seen unless a marker names it, and `backlog-setup` writes `commit-msg` without this comparison.

### Owner identifiers

The gate builds its identifiers from `git log` authors (the full author name as one phrase, plus each email local part), from the owner segment of the `origin` remote, and from the string values of account, shop, store, handle, username, owner, brand and seller keys in the files that `configGlobs` lists. Noreply addresses, bots, Claude, GitHub and Anthropic are ignored. Matching is lowercase on whole words, for identifiers of 5 characters or more.

An org-owned repo shares its org name on purpose, so when `gh` reports the origin owner as an Organization the gate drops the owner segment and reads only the committer's own name and email. The answer is asked once and kept in `.git/oc-owner-type`, and read again only when the owner name changes, so delete `.git/oc-owner-type` after an account changes type. A failed lookup (no `gh`, offline) is not kept and applies the personal rule, so the owner segment blocks as for a personal account.

`docs/IDENTIFIER-GATE.json` holds two lists. `configGlobs` names config files to read and ships empty. `localData` names files that may hold an identifier, each with a reason under `localDataReasons`. Built in as local data are `.secrets/`, `scratch/`, `.githooks/`, `docs/backlog-config.json` and the config file itself.

### Repo-local hook

A repo adds its own blocking checks in an executable `pre-commit.local` file beside the hook in `.githooks/`. `sync-hooks` never writes or overwrites that file. The private hook runs it after its numbered gates with the staged file list on stdin, and a non-zero exit blocks the commit.

A repo can also list checks in `docs/SUITE-CHECKS.json`, as `{"checks": [{"name", "files": [globs], "command"}]}`. Every variant runs each check on the staged files that match its globs.

The `audit sweep` check in that list runs `skills/audit/scripts/sweep.py --gate` on staged code, tests and docs, and refuses the commit when it adds a `unused-def`, `test-only`, `unpassed-param` (a defaulted parameter no call in the repo passes), `one-caller` (a function with one call site that no test names), `orphan`, `oversized` or `similar` row (a function of five lines or more it adds or changes, 70% or more alike to one in another `.py` file), a `no-assert` test (no assertion that can fail, a test whose last assert the commit removes included) or a `duplicate-test` (a test whose body of three statements or more repeats another's). Only rows the commit adds block: a row already at HEAD passes, and so does one that an `Accepted: KIND WHERE - reason` row in `docs/AUDIT-ACCEPTED.md` names. `debt` never blocks. It makes no model call, prints its own seconds as the last line on every run. On record: `sweep.py`, 482 lines, 45.5s measured alone over this tree's 310 matching files — folded into the "Repo-local gates" catch count above (89 total, not separable). Keep — the slowest gate this review measured by far, but a commit scans only its own staged files; the 45s falls on `validate.sh --tree` and landing, not on every commit.

### Commit guard limits

Inside Claude Code, `scripts/hooks/commit_guard.py` refuses `--no-verify` and `-n` in any form git accepts, a `core.hooksPath` override, a commit wrapped in `bash -c` or `eval`, and a `git -c alias.NAME=...` alias that commits with a hook skip. It cannot see a commit run through a shell function defined with the `function` keyword, a variable, `xargs`, `find -exec`, a shell alias, a configured git alias or a pipe into `sh`, where the pre-push secret scan still applies. A `git -c alias.NAME=...` chain deeper than 200 expansions is refused, since the guard cannot follow it to its end. On record: 4 real catches, each a deliberate attempt to skip a gate. Keep — 290 lines for the highest-stakes kind of catch there is.

## Helper limit

In a chat, `helper_guard` in `scripts/hooks/pretool_guard.py` checks each helper start (the Agent tool) and refuses:

- A forked helper (`subagent_type: "fork"`), because it copies the thread and a reviewer gets a brief and never the history
- A start while the 1-minute load is above the core count, naming the load
- A start while the chat already runs its limit of helpers, naming them. The limit is 1, or `maxHelpers` in `olivercode.local.json`

Each chat has its own count. A session OliverCode's runner starts (`OLIVERCODE_HEADLESS`), a build or its review, is not checked. The guard has these limits:

- A helper counts as ended when its transcripts say so, or after 30 minutes with no write, so one that is silent for longer no longer counts
- Resuming a finished helper with `SendMessage` is not checked, though the resumed helper counts
- Agents a workflow starts are not checked or counted
- It fails open on its own error

## Headless downloads

In a headless session (`OLIVERCODE_HEADLESS` set in the hook's own process environment, so a prefix on the command cannot lift it), `scripts/hooks/policy_guard.py` denies a `curl` or `wget` that names a host outside `api.github.com` and the loopback addresses (`localhost`, `127.0.0.0/8` and `::1`). It applies in a repo with or without `.olivercode/policy.json` and in a folder outside any repo, and it reads a download inside `bash -c`, `eval` or a shell heredoc and after `do`, `then`, `if` or `while`. The reason names the host and the allowed ones, and the failure log records it. A chat is not affected.

A host that cannot be read is denied too:

- An address that holds a variable, a command substitution or a pattern. A variable in the path after a readable host passes, and one in the port does not
- An input file or a config file (`-K`, `--config`, wget's `-i`, `-e`, `--input-file`, `--execute` and `--input-metalink`)
- A proxy or an address override (`--proxy`, curl's `-x`, `--preproxy`, the `--socks` options, `--resolve`, `--connect-to`, `--dns-servers`, `--doh-url`, `--unix-socket`, `--alt-svc` and `--ipfs-gateway`)
- A proxy variable such as `https_proxy`, or `HOME`, `CURL_HOME`, `XDG_CONFIG_HOME` or `WGETRC`, assigned anywhere on the line

The rule is a pattern check with these limits:

- It cannot catch a download by an interpreter such as Python or Node, by git, by `gh release download` or `gh run download`, by a package's install script, through an alias or a variable that holds the command name, or by a script the builder writes and then runs
- A command under `xargs` or `find -exec`, inside quoted command substitution, behind a wrapper the guard does not list (such as `stdbuf`), piped or fed by a here-string into a shell, or nested more than two shells deep is not seen
- A package install from a web address downloads from any host
- A redirect from an allowed host is followed, and `api.github.com` serves files from any public repo
- A proxy variable or a config file already in place before the command runs is not read
- The guard fails open when it cannot parse a command

## Permission policy

`scripts/hooks/policy_guard.py` enforces `.olivercode/policy.json`, which `olivercode policy init` writes with these defaults. Every key is optional.

| Key | What it does | Default |
|-----|--------------|---------|
| `commands.allow` | When not empty, a Bash command whose name is not listed is denied | `[]` |
| `commands.deny` | Regexes. A command that matches one is denied | A download piped into a shell (`sh`, `bash`, `dash`, through `sudo`, `env` or a path) or run as `bash <(curl ...)`, and a command that points `core.hooksPath` anywhere but `.githooks` |
| `installs.deny` | Entries `{"manager", "package", "reason"}`, where manager is `pip`, `brew`, `npm` or `*` and package is a glob. A matching install is denied | `[]` |
| `paths.allow` | Globs. An edit outside them is denied | `["**"]` |
| `paths.deny` | Globs. An edit or a Bash write to one is denied | `.git/**`, `.env`, `.env.*`, `.secrets/**`, `.githooks/**`, `.olivercode/**` |
| `triggers.deleteFiles` | The policy asks first before `rm` of a folder or of more files than this number | `10` |
| `triggers.push` | The policy asks first before a push to a remote besides `origin`, or any `--force-with-lease` push | `true` |

The policy denies these with no key:

- A force push (use `--force-with-lease` and ask the owner)
- `git push --no-verify`
- `git push --mirror`, `--all`, `--branches` and `--prune`
- A push that deletes the default branch
- A recursive delete of the root or home folder
- A push of a branch other than the default, which `ALLOW_BRANCH_PUSH=1` in that one command overrides
- In a headless session, a download from another host (see Headless downloads)

## Commit-message gate

Git shows a commit message only to the `commit-msg` hook, so these checks are a hook of their own. The hook runs every check, prints every blocking finding together with a count and refuses once at the end. `olivercode commit-check FILE_OR_TEXT` runs the same checks on a draft message in the current repo, commits nothing, queues no card and logs no refusal, so a builder sees every finding before committing. Every repo that `sync-hooks`, `olivercode bootstrap` or `olivercode backlog-setup` manages gets the same one.

| Gate | What it blocks |
|------|---------------|
| Story reference | A commit whose message has no `#<number>`, such as `(#53)`. A `fixup!`, `squash!`, `amend!` or revert message that names an existing commit is exempt, as is a merge that stages no code and a repo's first commit. The hook blocks when it cannot read the message file |
| Story exists | A reference to a story absent from its repo: `#N` is checked in the repo that `docs/backlog-config.json` names and `owner/repo#N` in the repo it spells out, through `gh api`. It fails open with a warning when `gh` or GitHub is unavailable, and a repo without the config skips it |
| Co-author form | A `Co-Authored-By` line in any other form than `Co-Authored-By: Name <email>`, or a Claude co-author without Anthropic's noreply address. A commit with no co-author line passes |
| Other repo names | In an OliverCode checkout only, a message that names another of the owner's repos, found as a git checkout directly under `repoRoot` or in `privateRepos` in `olivercode.local.json`. The hook says to write "another repo" instead. `log_action.py` and `complete_story.py` refuse the same text before they post, and `python3 scripts/lib/repo_name_guard.py --scan-issues` lists the issues that already name one |
| Closes card | Nothing: a message with `closes #N` moves no card and the story-exists check still reads N. GitHub closes the issue when the commit reaches the default branch |
| Voice (warning) | In a repo that ships `docs/VOICE.md`, a bullet that ends in a period or a contrast phrase such as "rather than" or "instead of" prints a warning. It never blocks and is not counted as a finding |

A repo opts out only when its owner commits a file named `commit-msg.optout` in the folder git reads hooks from. The file counts once HEAD holds it, and every commit it lets through prints that the check is off. On record: 55 real catches logged as "Commit message" for the whole gate; `commit-msg.sh` names one gate for all six checks above, so the catches cannot be split by row. Keep — 199 lines is what keeps every commit tied to a story.

## Pre-push gates

Every repo that `sync-hooks` or `olivercode bootstrap` manages gets one pre-push hook, the same file for every variant. Bootstrap stamps it as a strict file. Only the personal address gate depends on the variant, which it reads from the `pre-commit` beside it.

| Gate | What it blocks |
|------|---------------|
| History rewrite | A push that would rewrite an existing remote branch. `ALLOW_FORCE_PUSH=1` allows a deliberate one |
| Secrets | A secret in any commit the push sends, including a merge resolution and a secret added and removed again inside the range |
| WIP subject | A push that sends a commit whose subject starts with WIP. Reword the commit after validating, or save the work with `olivercode wip` |
| Personal address | In a public repo, a push of an unpublished commit that carries your personal address ("Personal addresses") |
| Validated on record | A push to the default branch, `main` or `master`, whose tree has no passing full validation under 7 days old (`olivercode validated check`). `OLIVERCODE_ALLOW_UNVALIDATED_PUSH=1` overrides it |

The secret patterns live once in `core/hooks/secret-patterns.sh`, and `scripts/build-hooks.py` builds them into both the commit gate and the push hook. The pre-push hook also refuses a push of any branch other than the default (`ALLOW_BRANCH_PUSH=1` overrides one command). On record: `core/hooks/pre-push.sh`, 184 lines; 0 catches logged over the review window; `pre-push.sh` names no per-gate GATE_NAME, so even a catch would log only as "hook", and no "hook" row appears in the log at all. Keep — measured alone against this branch's 3 unpushed commits it ran in 0.14s, and this is the last stop before main for mistakes the gates above are built to catch first.

## Writes in your own repo

Bug intake, the daily repair story, `olivercode land`, `drain`, the heads down run's backlog groom and stopped-story judging, `log_action.py`, `complete_story.py` and the daily epic check post an issue or a comment only in a repo the checkout's origin names and your account can push to. Otherwise one line says why and nothing is sent, and the same holds while that access cannot be read. `log_action.py --repo` with no `--config` checks push access only. An issue or comment written by hand or with `gh` is not checked.

## Engine-only check

The engine-only check, `scripts/lib/engine_only.py`, keeps an OliverCode clone free of personal files. The commit gate runs it through `docs/SUITE-CHECKS.json` and refuses a staged config, memory file, story, queue item or file that names another of the owner's repos in owner/name form (a bare word that equals a repo name passes), with a message that points at a private repo. Validation runs the same check on the whole checkout and fails with the file and the fix. On record: folded into the "Repo-local gates" count above, not separable. Keep — 67 lines, and the only thing stopping a personal config or story from leaking into a public clone

## Rename check

A rename story carries a line `Renames: OLD -> NEW` in its body. `complete_story.py` refuses to close it while OLD still appears in a tracked line of scripts, docs, tests, launchd plists, and it lists each file and line. A line that says "alias", "formerly", "renamed from", "was renamed" or "previously named", and any history file, are skipped. The check lives in `scripts/lib/rename_check.py`. On record: 54 lines, 0.04s run alone over this repo's tracked files; not logged — it runs at story close, not at commit. Keep — narrow and cheap, the only guard against a half-finished rename landing.


## Before a release

A maintainer releases with `olivercode promote`, which fast-forwards main to staging's head. Before a release the maintainer runs each check below, and promote runs only the checks marked yes. The others depend on the maintainer reading this list and running each one.

| Check | How to run it | Promote runs it | On record | Verdict |
|-------|---------------|:---:|---|---|
| Removed capability | Read each commit since the last release that removes a command, file, gate or config key, and name its replacement | — | not logged, a read-the-history step | Keep — the only check for a silent capability loss, though nothing proves it ran each time |
| Validation | `bash scripts/validate.sh` | yes | folds in every gate above | Keep — promote requires it; it is the whole suite re-run at the boundary |
| Install rehearsal | `bash scripts/qa/rehearse-install.sh`. CI runs it on staging's head, and promote requires CI to pass | yes (through CI) | `rehearse-install.sh`, 280 lines; CI-gated, not in failures.log | Keep — catches an install-breaking change before a user hits it |
| Upgrade rehearsal | `bash scripts/qa/rehearse-upgrade.sh REPO REF`, where REPO is a clone with origin/main fetched and REF is staging's head. It tests the update a main user runs | yes | `rehearse-upgrade.sh`, 108 lines; CI-gated | Keep — the same reasoning, for a user already on an install |
| Update | Run `olivercode update` on a user install and on a maintainer install, and confirm each finishes with no error | — | not logged, manual | Keep for now, flagged weakest — nothing proves a maintainer ran it |
| Live run | Run `olivercode drain REPO`, `olivercode land` and `olivercode watch REPO` on a real story | — | not logged, manual | Keep for now, flagged weakest — same gap |
| Daily record | Seven daily rows in a row with the suite passing and no OliverCode health failure or warning | — | not logged anywhere in code | Keep for now, flagged weakest — a scoreboard with no record of its own |

If a check in this list stops working or is missing, file a P0 story for it. That story holds the release until it lands.

`olivercode promote` moves nothing unless all of these hold: no drain is running in the repo, CI has passed on staging's head, the upgrade rehearsal passes, and one validation of staging's head passes in 300 seconds or less, a wait for a turn not counted. A refusal leaves main, staging and every story label as they were. Judged the same way (#2835): Update, Live run and Daily record share one gap — nothing in the codebase logs whether they ran or what they caught, so that absence is itself the finding for the owner to weigh. The test areas carry the same review: each is listed below with its test lines and what it protects, counted from the files `docs/SYSTEM-MAP.md` already names as each area's guard, and nothing here is removed until the owner picks one. Hooks & gates, 1699 lines (`test_build_hooks.py`, `test_precommit_gates.py`, `test_pre_push.py`, `test_commit_msg.py`, `test_gate_secrets.py`, `test_owner_identifiers.py`), protects the built pre-commit, pre-push and commit-msg hooks and every gate body (secrets, PII, owner identifiers, archive files, commit message) assembling and blocking what they claim. Templates & bootstrap, 1264 lines, protects bootstrap writing every adopted-repo file, sync-hooks deploying the right variant, and the repo hooks path and structure contract. Root, docs and .olivercode, 1030 lines, protects local config loading, the size-ceiling command, docs staying accurate against code, and this repo's own policy.json and hook-install health. scripts (launcher, build, validate), 437 lines, protects the launcher's commands, hook assembly, validate.sh's own gate dispatch and the clean-clone test snapshot. scripts/hooks, the Claude Code guards, 990 lines, protects the PreToolUse guards, commit_guard, archived, early-stop, watch and session-check, refusing what they claim and nothing else. scripts/lib, the engine, 8167 lines, protects the drain, the builder loop, land and promote, health checks and maintenance, the largest area by far. scripts/qa, 247 lines, protects the identifier leak scan, a sandboxed install and the upgrade rehearsal. skills/audit/scripts, 2787 lines, protects sweep's findings, the cut measures, the fleet and portability checks and the ledgers. skills/backlog/scripts, 2715 lines, protects the board's field writes, the hygiene sweep, the baseline and format checks, and story close with its live check. skills/diagnosing-bugs/scripts, 68 lines, protects the shell walker's secret redaction in a manual repro.
