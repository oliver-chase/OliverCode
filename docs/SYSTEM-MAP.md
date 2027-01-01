# System map

Written by each whole-repo audit from the readers' job rows (`skills/audit/references/system.md`, "The system map"). One row per job, with every file that does it.

| Job | What it does | Places | Guarded by |
|---|---|---|---|
| Secret scanning | Stops a secret at commit and push and redacts it in reports | core/hooks/secret-patterns.sh, core/hooks/gates/secrets.sh, core/hooks/pre-push.sh, scripts/qa/probe-secret-gate.sh, skills/audit/scripts/portability.py, scripts/lib/owner_queue.py, scripts/lib/cmd_status.py | tests/test_gate_secrets.py, tests/test_precommit_gates.py, tests/test_owner_queue.py |
| Personal data and owner names | Keeps owner identifiers, addresses and other repos' names out of commits, and refuses new code that needs OliverCode (needs-olivercode, runs-olivercode) | core/hooks/gates/pii.sh, core/hooks/gates/repo-local.sh, core/hooks/gates/owner-identifiers.sh, core/hooks/pii-rows.sh, scripts/qa/leak_scan.py, scripts/lib/repo_name_guard.py, scripts/lib/engine_only.py, scripts/lib/fleet_name_check.py, skills/audit/scripts/portability.py | tests/test_owner_identifiers.py, tests/test_precommit_gates.py, skills/audit/scripts/test_portability.py, tests/test_leak_scan.py, tests/test_repo_name_guard.py, tests/test_engine_only.py, tests/test_fleet_name_check.py |
| Commit message check | Requires a story reference, a standard co-author line and the voice | core/hooks/gates/commit-msg.sh, scripts/lib/cmd_commit_check.py, scripts/build-hooks.py | tests/test_commit_msg.py |
| Hook assembly and deployment | Builds each hook from its sources and keeps every repo's copy current | scripts/build-hooks.py, core/hooks, scripts/lib/repo_gates.py, scripts/lib/cmd_fleet.py, scripts/lib/backlog_setup.py, scripts/lib/repo_repair.py, scripts/lib/health_standards.py | tests/test_build_hooks.py, tests/test_launcher_sync_hooks.py, tests/test_hook_install_health.py, tests/test_repo_hooks_path.py |
| Push and branch protection | Refuses unsafe, forced or unvalidated pushes and destructive resets | core/hooks/pre-push.sh, scripts/lib/policy.py, scripts/hooks/policy_guard.py, scripts/hooks/reset_guard.py, scripts/lib/validated.py | tests/test_pre_push.py, tests/test_validated_push.py, tests/test_reset_guard.py, tests/test_policy.py |
| Shell command reading | Splits a command line into words and targets for every guard | scripts/lib/policy.py, scripts/lib/main_checkout.py, scripts/lib/placement_gate.py, scripts/hooks/commit_guard.py, scripts/hooks/gh_guard.py, scripts/hooks/gh_watch.py, scripts/hooks/watch_guard.py, scripts/hooks/memory_guard.py, scripts/hooks/placement_guard.py, scripts/hooks/reset_guard.py, scripts/hooks/archived_guard.py, scripts/hooks/pretool_guard.py | tests/test_policy.py, tests/test_commit_guard.py, tests/test_watch_guard.py, tests/test_memory_guard.py, tests/test_pretool_guard.py, tests/test_reset_guard.py, tests/test_archived.py, tests/test_placement.py, tests/test_main_checkout.py, tests/test_gh_budget.py |
| Tool-call guards | Runs every permission, model, helper and gate-skip guard once per call, under the newest Python every hook loads under (~/.olivercode/bin/python3, set by install and session start) | scripts/hooks/pretool_guard.py, scripts/hooks/model_guard.py, scripts/hooks/archived_guard.py, scripts/lib/policy.py, scripts/lib/claude_settings.py | tests/test_pretool_guard.py, tests/test_model_guard.py, tests/test_helper_guard.py, tests/test_commit_guard.py, tests/test_archived.py |
| Early stop and work saving | Stops a turn that ends early and saves uncommitted work | scripts/hooks/early-stop-guard.py, scripts/hooks/wip_save.py, scripts/lib/wip.py, scripts/lib/cmd_found.py | tests/test_early_stop_guard.py, tests/test_wip.py |
| Session notes and hints | Reports stale state at session start and spend at each prompt | scripts/hooks/session_check.py, scripts/hooks/status_hint.py, scripts/lib/usage_sessions.py | tests/test_session_check.py, tests/test_status_hint.py |
| Transcript reading | Reads owner messages and turns from a session transcript | scripts/hooks/model_guard.py, scripts/hooks/pretool_guard.py, scripts/hooks/early-stop-guard.py, scripts/hooks/status_hint.py, scripts/lib/usage_sessions.py | tests/test_usage_sessions.py |
| Builder loop | Runs build and fix rounds with resume, model and spend rules | scripts/lib/agent_loop.py, scripts/lib/cmd_drain.py, scripts/lib/drain_story.py, scripts/lib/model.py, scripts/lib/run_scope.py | tests/test_agent_loop.py, tests/test_drain.py, tests/test_model.py, tests/test_run_scope.py |
| Stage standard | Says once what the builder, reader and audit follow, and refuses in the same words | scripts/lib/standard.py, scripts/lib/cmd_land.py, scripts/lib/land_gate.py, scripts/lib/drain_story.py | tests/test_land.py, tests/test_drain_story.py |
| Fresh reader | Reviews a diff and reuses a pass | scripts/lib/agent_loop.py, scripts/lib/standard.py, scripts/lib/drain_io.py | tests/test_agent_loop.py, tests/test_drain.py |
| Model and review routing | Picks the model and review depth by size, priority and files | scripts/lib/agent_loop.py, scripts/lib/intake.py | tests/test_agent_loop.py |
| Builder brief | Builds the builder's instructions from the story, comments and excerpts, and opens with the earlier stops of a story that stopped without progress and asks for other ways to meet its scenarios | scripts/lib/brief.py, scripts/lib/claims.py | tests/test_brief.py |
| Drain and heads down | Picks, batches, restarts and closes stories unattended, retrying a stalled story with other ways first, and reaching the owner only when none is left, landing a commit that meets the rest and filing its one blocked part for the owner | scripts/lib/cmd_drain.py, scripts/lib/cmd_headsdown.py, scripts/lib/drain_story.py, scripts/lib/drain_io.py, scripts/lib/run_lock.py, scripts/lib/settle_stopped.py, scripts/lib/settle_groom.py, scripts/lib/spend_record.py, scripts/lib/cmd_status.py | tests/test_drain.py, tests/test_drain_io.py, tests/test_drain_story.py, tests/test_headsdown.py, tests/test_settle_stopped.py, tests/test_run_lock.py |
| Claims | Holds a story for one session | scripts/lib/claims.py, scripts/lib/story_state.py, scripts/lib/cmd_drain.py, skills/backlog/scripts/log_action.py, scripts/lib/drain_io.py | tests/test_claims.py, tests/test_brief.py |
| Landing and promote | Squashes, validates, pushes and releases a change | scripts/lib/cmd_land.py, scripts/lib/drain_io.py, scripts/lib/land_gate.py | tests/test_land.py |
| Worktrees and placement | Opens story and throwaway worktrees in their folders and cleans them up | scripts/lib/cmd_land.py, scripts/lib/land_steps.py, scripts/lib/drain_io.py, scripts/lib/settle_stopped.py, scripts/lib/cmd_repo.py, scripts/lib/placement.py, scripts/lib/placement_gate.py, scripts/lib/gitfiles.py, scripts/lib/storage.py | tests/test_land.py, tests/test_placement.py, tests/test_remote_branches.py |
| Validation | Runs the repo's checks in parallel, picks local tests, limits turns and seals a run from the owner's sign-ins | scripts/validate.sh, scripts/lib/validate_gates.py, scripts/lib/smoke_runner.py, scripts/run-tests.sh, scripts/lib/validated.py, scripts/lib/repo_checks.py, scripts/lib/layer_check.py, scripts/lib/quality_checks.py, scripts/lib/agent_loop.py, scripts/lib/model.py | tests/test_validate_gates.py, tests/test_validate_checks.py, tests/test_layer_check.py, tests/test_run_tests_snapshot.py, tests/test_smoke_gate_runs_skill_tests.py, tests/test_model.py |
| Load, spend and usage limits | Holds builders for load, memory, disk, dollars and rate limits | scripts/lib/agent_loop.py, scripts/lib/drain_io.py, scripts/lib/cmd_headsdown.py, scripts/lib/cmd_drain.py, scripts/lib/health_machine.py, scripts/lib/storage.py, scripts/lib/gh_budget.py | tests/test_agent_loop.py, tests/test_drain.py, tests/test_gh_budget.py |
| GitHub budget and write queue | Caps calls and writes, logs cost and replays held writes | scripts/lib/gh_budget.py, scripts/lib/gh_cost.py, scripts/lib/cmd_ghreplay.py, scripts/lib/policy.py, scripts/hooks/gh_guard.py, scripts/hooks/gh_watch.py, skills/backlog/scripts/batch_project.py, scripts/lib/cmd_repo.py | tests/test_gh_budget.py, tests/test_claims.py |
| Story intake and reading | Sizes, ranks, fits and files stories and reads open ones | scripts/lib/intake.py, scripts/lib/open_issues.py, scripts/lib/drain_io.py | tests/test_intake.py, tests/test_open_issues.py |
| Story format and filing | Checks story and epic text before it is filed | skills/backlog/scripts/check_story_format.py, skills/backlog/references/story-template.md, scripts/lib/intake.py, scripts/lib/cmd_land.py, skills/audit/scripts/findings.py | tests/test_intake.py, skills/backlog/scripts/test_story_format.py, skills/audit/scripts/test_findings.py |
| Close and done means live | Closes a story only when the change is committed and running, and reads back a closed story's Measure once its window passes | skills/backlog/scripts/complete_story.py, skills/backlog/scripts/live_check.py, scripts/lib/drain_io.py, scripts/lib/maintain.py | skills/backlog/scripts/test_complete_story.py, skills/backlog/scripts/test_live_check.py |
| Board setup and hygiene | Creates the Project, caches reads and reports drift and gaps | scripts/lib/backlog_setup.py, scripts/lib/board_api.py, scripts/lib/board_mirror.py, skills/backlog/scripts/batch_project.py, skills/backlog/scripts/board_rest.py, skills/backlog/scripts/check_board_hygiene.py, skills/backlog/scripts/board_grooming.py, skills/backlog/scripts/check_kanban_baseline.py, shared/kanban-baseline.json | tests/test_backlog_setup.py, tests/test_board_mirror.py, skills/backlog/scripts/test_batch_project.py, skills/backlog/scripts/test_board_hygiene.py, skills/backlog/scripts/test_board_rest.py, skills/backlog/scripts/test_kanban_baseline.py |
| Who may write and be heard | Writes only with push access and ignores outsiders | skills/backlog/scripts/log_action.py, scripts/lib/outsiders.py, scripts/lib/maintain.py, scripts/lib/backlog_setup.py | tests/test_outsiders.py, skills/backlog/scripts/test_log_action.py |
| Owner queue | Holds decisions for the owner and closes answered ones | scripts/lib/owner_queue.py, scripts/lib/cmd_owner.py, scripts/lib/maintain.py, scripts/lib/settle_stopped.py, scripts/lib/cmd_headsdown.py | tests/test_owner_queue.py |
| Bugs and slowdowns | Files a P0 story for red CI on the engine branch, queues a hook crash for the owner, and holds the validation limit and the drain's pace | scripts/lib/maintain.py, scripts/lib/slowdowns.py, scripts/lib/intake.py | tests/test_intake.py |
| Status and reports | Shows progress, speed and token cost | scripts/lib/cmd_status.py, scripts/lib/figures.py, scripts/lib/report_days.py, scripts/lib/usage_sessions.py, core/mods/status-band/hooks/register.tsx | tests/test_status.py, core/mods/status-band/register.test.tsx |
| Health | Checks the machine, repos, chat setup, voice copies and context size | scripts/lib/cmd_health.py, scripts/lib/health_checks.py, scripts/lib/health_chat.py, scripts/lib/health_machine.py, scripts/lib/health_standards.py, scripts/lib/health_topology.py, scripts/lib/context_budget.py | tests/test_health_checks.py, tests/test_context_budget.py, tests/test_voice_copies.py |
| Daily maintenance and upkeep | Fixes machine and repo state, syncs checkouts and trims logs | scripts/lib/maintain.py, scripts/lib/maintain_state.py, scripts/lib/repo_repair.py, scripts/lib/main_checkout.py, scripts/lib/hygiene.py, scripts/lib/storage.py, scripts/lib/failure_log.py, core/hooks/failure-log.sh | tests/test_maintain.py, tests/test_maintain_report.py, tests/test_maintain_synced.py, tests/test_main_checkout.py, tests/test_hygiene.py, tests/test_storage.py, tests/test_failure_log.py |
| Install, update and settings | Installs, updates and removes the launcher, hooks, jobs and settings | scripts/olivercode, scripts/lib/cmd_install.py, scripts/lib/claude_settings.py, scripts/lib/launchd.py, scripts/lib/launcher.py, scripts/lib/update_state.py, scripts/lib/local_config.py, core/agents/audit-reader.md, scripts/qa/rehearse-install.sh, scripts/qa/rehearse-upgrade.sh | tests/test_install.py, tests/test_claude_settings.py, tests/test_launchd_path.py, tests/test_update.py, tests/test_local_config.py, tests/test_clean_clone_install.py |
| Command table and guide | Names each command and walks a new user through them | scripts/lib/cli.py, scripts/lib/cmd_guide.py, scripts/olivercode | tests/test_guide.py, tests/test_launcher_commands.py |
| Setup and onboarding | Takes a new user to a first landed story | docs/SETUP.md, README.md, skills/olivercode-adoption, skills/skill-creation, skills/plan | tests/test_skill_links.py, tests/test_skills_catalog.py |
| Bootstrap and adopted repos | Stamps a repo's standard files, validation and docs check | shared/project-bootstrap-manifest.json, core/templates, scripts/olivercode | tests/test_bootstrap_output.py, tests/test_docs_accuracy.py |
| Rules and documents | Holds the agent rules, voice, design, gates and reference | CLAUDE.md, docs/RULES.md, docs/CONTRACT.md, docs/REFERENCE.md, docs/GATES.md, docs/VOICE.md, scripts/lib/reference_check.py, scripts/lib/rename_check.py | tests/test_docs_accuracy.py, tests/test_reference_check.py, tests/test_rename_check.py |
| Audit | Reads a target, verifies findings, files jobs and checks done | skills/audit | skills/audit/scripts/test_audit.py, skills/audit/scripts/test_audit_ledger.py, skills/audit/scripts/test_change_check.py, skills/audit/scripts/test_check_skill_structure.py, skills/audit/scripts/test_cut_measure.py, skills/audit/scripts/test_done_check.py, skills/audit/scripts/test_findings.py, skills/audit/scripts/test_fleet.py, skills/audit/scripts/test_fleet_check.py, skills/audit/scripts/test_load_guard.py, skills/audit/scripts/test_overlap.py, skills/audit/scripts/test_portability.py, skills/audit/scripts/test_screens.py, skills/audit/scripts/test_sweep.py |
| Bug diagnosis | Walks a hard bug through a loop before code changes | skills/diagnosing-bugs, docs/RULES.md, scripts/lib/drain_story.py | skills/diagnosing-bugs/scripts/test_hitl_loop.py, tests/test_drain_story.py |
| Test isolation | Keeps tests off the owner's real settings, accounts and tools | tests/_support.py | tests/test_harness_isolation.py, tests/test_support_guard.py |

## How a request travels

```mermaid
flowchart LR
    Chat[Chat request] --> Backlog[backlog: story filed on the board]
    Backlog --> Drain[olivercode drain: picks the story, opens a worktree]
    Drain --> Build[Builder session: changes every place]
    Build --> Read[Fresh reader: checks the diff]
    Read --> Land[olivercode land: gates, validation, push]
    Land --> Done[Story closed, change live]
    Gates[Commit and tool guards] -.-> Build
    Gates -.-> Land
    Health[olivercode health and maintain] -.-> Drain
    Audit[audit: maps jobs, files rewrites] --> Backlog
```

## Features

| Feature | What it does and how to use it |
|---|---|
| Backlog | Turns a request into a story with Gherkin criteria on the repo's board. Say what you want in chat |
| Drain and heads down | Works open stories in priority order unattended, retrying a stalled story with a brief that asks for other ways first, and reaching the owner only when none is left. Say "heads down" or run `olivercode drain REPO` |
| Builder and reader | A fresh session builds each story. A fresh reader reads the diff of a story on a larger model or a risky file, and a small routine story lands on its validation and gates with no reader. Runs inside a drain |
| Landing | Validates, squashes and pushes a change, then closes its story. `olivercode land` |
| Commit and tool guards | Refuse secrets, personal data, unsafe commands and pushes. Always on once `olivercode install` has run |
| Health and maintenance | Checks the machine and each adopted repo and repairs setup gaps. `olivercode health`, `olivercode maintain --fix` |
| Audit | Reads a repo end to end and files one rewrite for each scattered job. Ask for an audit by name, or ask a size question (how a repo could be smaller), which runs its cut route, or say "audit the screens" to press every control of the app and read the table of what is wrong before anything is filed |
| Status | Shows what is building, what landed, what needs you and the spend. Say "where are we" or run `olivercode where` |
| Setup | Installs OliverCode and adopts a repo. `olivercode install`, `olivercode bootstrap REPO` |

## Saved state

The module `saved_state.py` in the basics layer holds the registry of saved files (`FILES`), and the calls `read`, `write` and `append`, built on the lock and the temp-file write in `failure_log`. A name not in `FILES` is refused.

This table is partial: it names three of the 63 rows of `saved_state.FILES` in `scripts/lib/saved_state.py`, the full list, with each file's form, writer, version, limit and whether it loses work.

| File | Form | Writers | Readers | Limit | Loses work |
|---|---|---|---|---|---|
| `audits/OWNER__REPO/AUDIT-FINDINGS.json`, `runs/` | object, folder | `findings.save` (write through the lock and the temp file); `drain_story.py` writes `runs/`, whose old records age out | `findings`, `audit_ledger`, `done_check` | `runs/` 30 days | Yes |
| `audits/sessions/*.json` | folder | `audit` | `audit` | 30 days | No |
