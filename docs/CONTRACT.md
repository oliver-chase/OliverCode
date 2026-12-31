# Contract

A conforming repo matches every requirement below, and nothing else about it is constrained. Each requirement guards a failure that can lose work, leak data or break a gate, and has one entry with its check and the command that fixes a miss. Words follow `docs/VOICE.md`, and `docs/RULES.md` holds the reasoning behind each requirement.

The Check column says who checks each requirement: `olivercode health` or a person.

Health checks its requirements on every adopted repo, which holds `QUALITY_BASELINE.md` and sits under `repoRoot` or in `privateRepos`. A repo without that file gets one information line and no failure. On OliverCode itself, health checks `hooks` and `permission-policy`, and it checks `sleep-setting` and `unfinished-work-snapshot` once for the machine. Each missed requirement of a repo prints one line with the repo, the requirement and the fix command. Health reads what each repo holds now, so a past commit or a closed story is never a gap, and it changes no file, commit or story.

## What must match

| Id | Requirement | Check | Fix |
|---|---|---|---|
| `ignore` | The repo's `.gitignore` makes git ignore an env file, a `.pem`, a `.key` and a `.secrets` file, by whatever pattern | `olivercode health` | Run the command health prints, which adds the missing lines |
| `validation` | One validation command, `bash scripts/validate.sh` from the repo root (or `npm run validate` or `npm run check`), named in the repo's `CLAUDE.md` ("Execution" in `docs/RULES.md`) | `olivercode health` | `olivercode bootstrap <repo>` for a repo with no command, or the command health prints, which names it in `CLAUDE.md` |
| `headless-validation` | A repo's `pre-commit.local` hook that runs the validation command reads `OLIVERCODE_HEADLESS`, so a builder's commit skips the full run while the shared gates still run; a warning, not a failure | `olivercode health`, which warns and names the hook | Guard the line that runs the validation command with `[ "${OLIVERCODE_HEADLESS:-0}" = 1 ] \|\|` |
| `engine-only` | An engine checkout (a repo that ships `scripts/lib/engine_only.py`) holds no personal file: no machine config, filled-in registry, memory, story, queue item or file naming one of your repos is tracked, and the whole-checkout scan (`OLIVERCODE_SCAN_TREE=1` in `validate.sh`) reads tracked files only | a person, who reads the result of the engine-only check in OliverCode's validation | Remove the listed file from the tracked files, or remove the other repo's name from it, then commit |
| `sleep-setting` | No `pmset -g` system sleep timer would stop a session on this Mac; the check runs once, on the engine checkout, and skips off macOS | `olivercode health`, which warns on macOS | In System Settings, open Battery or Energy and turn off sleep on power adapter and display sleep, or run `caffeinate -dimsu` before leaving |
| `board` | The board runs the kanban baseline in `shared/kanban-baseline.json`, and every request is a story with Gherkin criteria under an epic ("The backlog" in `docs/RULES.md`) | `olivercode health`, which reads the Project's fields with `gh` and skips while GitHub is on hold or a read fails | `olivercode backlog-setup <repo> --apply` |
| `issues` | No issue, open or closed, or issue comment of the OliverCode repo names one of your repos in its title, body or comment, so the public board never leaks one; `python3 scripts/lib/repo_name_guard.py --scan-issues` lists the numbers that name one | a person, who reads the issues and comments through `gh api` | Reword the title, body or comment of each named issue so it says another repo, then read the issue again |
| `hooks` | The commit gates in `docs/GATES.md` run on every commit, with `core.hooksPath` set to `.githooks`, and each commit hook matches origin/main (a deleted, edited or stale hook fails) | `olivercode health` | `olivercode sync-hooks`, or for OliverCode `git config core.hooksPath .githooks` |
| `permission-policy` | The repo has `.olivercode/policy.json`, the list of what a session may do without asking | `olivercode health` | `olivercode policy init <repo>` |
| `unfinished-work-snapshot` | The Claude settings on this machine run `wip_save.py`, which saves work not yet landed; the check runs once, on the engine checkout | `olivercode health` | `olivercode install` |
| `managed-files` | Managed files stay byte-identical to the templates the bootstrap manifest marks strict ("Project structure" in `docs/RULES.md`) | `olivercode health` | `olivercode bootstrap <repo>` |
| `branches` | origin holds only its default branch, so a stray branch is found within a day ("The backlog" in `docs/RULES.md`) | `olivercode health`, which reads origin with `git ls-remote` and skips when origin cannot be reached | `olivercode clean --apply` for closed stories' and merged `refresh-*` branches, `olivercode maintain --fix` bundles and removes a branch or worktree it proves landed; ask the owner only about unproven ones, which may hold unlanded commits |
| `delete-on-merge` | GitHub deletes a pull request's branch when it merges | `olivercode health`, which reads the repo's setting with `gh api` and skips while GitHub is on hold or a read fails | `olivercode maintain --fix` with `dailyRepoChanges` on, `olivercode backlog-setup --apply` or `gh repo edit OWNER/REPO --delete-branch-on-merge` |
| `system-map` | A repo with code a person runs holds, in `docs/SYSTEM-MAP.md`, a mermaid diagram of how it connects and a `## Features` table of what each feature does and how to use it. A repo of only content or settings needs neither | a person, through the audit and the reader; `olivercode health` prints one information line and never fails it | The builder writes both when a story changes a feature there, and setup writes them or names them as still to write |

## What repairs itself

The setting `dailyRepoChanges` in `olivercode.local.json` is off by default, and then the report names what daily maintenance would have done and the setting. Set to `true`, it turns on the fast-forward of each clean adopted repo, delete branch after merge and an empty description on GitHub, the local commits that repair setup files, hook files and the test runner copy (below), and the repair story filed for a repo's setup gaps. A `hooks` or `validation` health failure gets that story even while it is off, since filing it changes no file, and a further one when no open story holds the failure. While it is off, none of those lines counts as a failure, so a run with no failure writes them only to `maintenance.log`. Local repairs, the fast-forward of a clean OliverCode checkout among them, and the closing of finished epics run either way, and so does the epic check after a story closes.

Daily maintenance first fast-forwards a clean checkout of each adopted repo. It stays where it is, with no setup, hook or runner commit, when the incoming commits would drop a named check from a file under `.githooks`, remove such a file, take away its executable bit, make it a link or change it so that it cannot be compared. A removed `pre-commit-private` is compared with the incoming `pre-commit`. The report names each loss and the `git -C PATH pull --ff-only` command that accepts it.

`olivercode clean`, which daily maintenance also runs, keeps the worktree that holds the running OliverCode code or the target of `~/.claude/CLAUDE.md`, whatever its state.

Daily maintenance (`olivercode maintain --fix`) repairs three gaps in each adopted repo except OliverCode itself, and commits the repaired files alone, citing the repo's repair story:

- `managed-files`: a missing or edited file fails. A file equal to an earlier shipped copy only warns, since the template moved on and nobody edited it. A file that matches no shipped copy stays and the report names it, since it may hold a check the repo runs
- `permission-policy`: a missing `.olivercode/policy.json` gets the default policy
- `ignore`: the missing lines are added to `.gitignore`

It repairs only a checkout level with its remote's default branch, and changes nothing in a repo where a file it would change holds uncommitted work, while an earlier repair commit is not pushed, or with no repair story to cite. When the repo's own gates refuse the commit, the files are put back. It never pushes, so the commit waits on this computer, and the checkout cannot fast-forward once its remote moves until that commit is sent. A recorded exception is not repaired. None of these three gaps adds an owner queue line. Every other gap is fixed with the command in the table.

## What may differ

- Language and toolchain, because the validation command wraps whatever the repo uses
- The product itself, including its code, its runtime files and its README
- The gate count, as `docs/GATES.md` sets for adopted, private and OliverCode repos

## Exceptions

A repo that must differ from a requirement records the exception in its own `docs/repo-structure-contract.md`, under the heading "Contract exceptions". Each entry is one line, `- <id>: <reason>. Expires YYYY-MM-DD`, where `<id>` is a requirement id from the table. Until that date has passed, `olivercode health` prints a missed requirement it checks on a repo as an exception and does not fail it. After that, or when the line is not in this form, the requirement fails. The owner reviews each reason, and each exception to a requirement a person checks.
