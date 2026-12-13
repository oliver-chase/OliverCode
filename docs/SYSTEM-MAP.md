# System map

Written by each whole-repo audit from the readers' job rows (`skills/audit/references/system.md`, "The system map"). One row per job, with every file that does it.

| Job | What it does | Places | Guarded by |
|---|---|---|---|
| Secret scanning | Stops a secret at commit and push and redacts it in reports | core/hooks/secret-patterns.sh, core/hooks/gates/secrets.sh, core/hooks/pre-push.sh, scripts/qa/probe-secret-gate.sh, skills/audit/scripts/portability.py, scripts/lib/cmd_owner.py, scripts/lib/cmd_status.py | tests/test_gate_secrets.py, tests/test_precommit_gates.py, tests/test_owner_queue.py |
| Personal data and owner names | Keeps owner identifiers, addresses and other repos' names out of commits | core/hooks/gates/pii.sh, core/hooks/gates/owner-identifiers.sh, core/hooks/pii-rows.sh, scripts/qa/leak_scan.py, scripts/lib/repo_name_guard.py, scripts/lib/engine_only.py, scripts/lib/fleet_name_check.py, skills/audit/scripts/portability.py | tests/test_owner_identifiers.py, tests/test_leak_scan.py, tests/test_repo_name_guard.py, tests/test_engine_only.py, tests/test_fleet_name_check.py |
| Commit message check | Requires a story reference, a standard co-author line and the voice | core/hooks/gates/commit-msg.sh, scripts/lib/cmd_commit_check.py, scripts/build-hooks.py | tests/test_commit_msg.py |
| Hook assembly and deployment | Builds each hook from its sources and keeps every repo's copy current | scripts/build-hooks.py, core/hooks, scripts/lib/repo_gates.py, scripts/lib/cmd_fleet.py, scripts/lib/backlog_setup.py, scripts/lib/repo_repair.py, scripts/lib/health_standards.py | tests/test_build_hooks.py, tests/test_launcher_sync_hooks.py, tests/test_hook_install_health.py, tests/test_repo_hooks_path.py |
| Push and branch protection | Refuses unsafe, forced or unvalidated pushes and destructive resets | core/hooks/pre-push.sh, scripts/lib/policy.py, scripts/hooks/policy_guard.py, scripts/hooks/reset_guard.py, scripts/lib/validated.py | tests/test_pre_push.py, tests/test_validated_push.py, tests/test_reset_guard.py, tests/test_policy.py |
| Shell command reading | Splits a command line into words and targets for every guard | scripts/lib/policy.py, scripts/lib/main_checkout.py, scripts/lib/placement_gate.py, scripts/hooks/commit_guard.py, scripts/hooks/gh_guard.py, scripts/hooks/gh_watch.py, scripts/hooks/watch_guard.py, scripts/hooks/memory_guard.py, scripts/hooks/placement_guard.py, scripts/hooks/reset_guard.py, scripts/hooks/archived_guard.py, scripts/hooks/pretool_guard.py | tests/test_policy.py, tests/test_commit_guard.py, tests/test_watch_guard.py, tests/test_memory_guard.py, tests/test_pretool_guard.py, tests/test_reset_guard.py, tests/test_archived.py, tests/test_placement.py, tests/test_main_checkout.py, tests/test_gh_budget.py |
| Tool-call guards | Runs every permission, model, helper and gate-skip guard once per call | scripts/hooks/pretool_guard.py, scripts/hooks/model_guard.py, scripts/hooks/archived_guard.py, scripts/lib/policy.py, scripts/lib/claude_settings.py | tests/test_pretool_guard.py, tests/test_model_guard.py, tests/test_helper_guard.py, tests/test_commit_guard.py, tests/test_archived.py |
| Early stop and work saving | Stops a turn that ends early and saves uncommitted work | scripts/hooks/early-stop-guard.py, scripts/hooks/wip_save.py, scripts/lib/wip.py | tests/test_early_stop_guard.py, tests/test_wip.py |
| Session notes and hints | Reports stale state at session start and spend at each prompt | scripts/hooks/session_check.py, scripts/hooks/status_hint.py, scripts/lib/usage_sessions.py, scripts/lib/cmd_owner.py | tests/test_session_check.py, tests/test_status_hint.py |
| Transcript reading | Reads owner messages and turns from a session transcript | scripts/hooks/model_guard.py, scripts/hooks/pretool_guard.py, scripts/hooks/early-stop-guard.py, scripts/hooks/status_hint.py, scripts/lib/usage_sessions.py | tests/test_usage_sessions.py |
| Builder loop | Runs build and fix rounds with resume, model and spend rules | scripts/lib/agent_loop.py, scripts/lib/cmd_drain.py, scripts/lib/drain_story.py, scripts/lib/model.py, scripts/lib/run_scope.py | tests/test_agent_loop.py, tests/test_drain.py, tests/test_model.py, tests/test_run_scope.py |
| Stage standard | Says once what the builder, reader and audit follow, and refuses in the same words | scripts/lib/standard.py, scripts/lib/cmd_land.py, scripts/lib/land_gate.py, scripts/lib/drain_story.py | tests/test_land.py, tests/test_drain_story.py |
| Fresh reader | Reviews a diff and reuses a pass | scripts/lib/agent_loop.py, scripts/lib/standard.py, scripts/lib/drain_io.py | tests/test_agent_loop.py, tests/test_drain.py |
| Model and review routing | Picks the model and review depth by size, priority and files | scripts/lib/agent_loop.py, scripts/lib/cmd_dispatch.py, scripts/lib/intake.py | tests/test_agent_loop.py, tests/test_dispatch.py |
| Builder brief | Builds the builder's instructions from the story, comments and excerpts | scripts/lib/cmd_dispatch.py | tests/test_dispatch.py |
| Drain and heads down | Picks, batches, restarts and closes stories unattended | scripts/lib/cmd_drain.py, scripts/lib/cmd_headsdown.py, scripts/lib/drain_story.py, scripts/lib/drain_io.py, scripts/lib/run_lock.py, scripts/lib/settle_stopped.py, scripts/lib/settle_groom.py, scripts/lib/cmd_status.py | tests/test_drain.py, tests/test_drain_io.py, tests/test_drain_story.py, tests/test_headsdown.py, tests/test_settle_stopped.py, tests/test_run_lock.py |
| Claims | Holds a story for one session | scripts/lib/cmd_dispatch.py, scripts/lib/cmd_drain.py, skills/backlog/scripts/log_action.py, scripts/lib/drain_io.py | tests/test_claims.py, tests/test_dispatch.py |
| Landing and promote | Squashes, validates, pushes and releases a change | scripts/lib/cmd_land.py, scripts/lib/drain_io.py, scripts/lib/land_gate.py | tests/test_land.py |
| Worktrees and placement | Opens story and throwaway worktrees in their folders and cleans them up | scripts/lib/cmd_land.py, scripts/lib/drain_io.py, scripts/lib/settle_stopped.py, scripts/lib/cmd_repo.py, scripts/lib/placement.py, scripts/lib/placement_gate.py, scripts/lib/gitfiles.py, scripts/lib/storage.py | tests/test_land.py, tests/test_placement.py, tests/test_remote_branches.py |
| Validation | Runs the repo's checks in parallel, picks local tests and limits turns | scripts/validate.sh, scripts/lib/validate_gates.py, scripts/lib/smoke_runner.py, scripts/run-tests.sh, scripts/lib/validated.py, scripts/lib/repo_checks.py, scripts/lib/layer_check.py, scripts/lib/quality_checks.py, scripts/lib/agent_loop.py | tests/test_validate_gates.py, tests/test_validate_checks.py, tests/test_layer_check.py, tests/test_run_tests_snapshot.py, tests/test_smoke_gate_runs_skill_tests.py |
| Load, spend and usage limits | Holds builders for load, memory, disk, dollars and rate limits | scripts/lib/agent_loop.py, scripts/lib/drain_io.py, scripts/lib/cmd_headsdown.py, scripts/lib/cmd_drain.py, scripts/lib/health_machine.py, scripts/lib/storage.py, scripts/lib/gh_budget.py | tests/test_agent_loop.py, tests/test_drain.py, tests/test_gh_budget.py |
| GitHub budget and write queue | Caps calls and writes, logs cost and replays held writes | scripts/lib/gh_budget.py, scripts/lib/gh_cost.py, scripts/lib/cmd_ghreplay.py, scripts/hooks/gh_guard.py, scripts/hooks/gh_watch.py, skills/backlog/scripts/batch_project.py, scripts/lib/cmd_repo.py | tests/test_gh_budget.py, tests/test_claims.py |
| Story intake and reading | Sizes, ranks, fits and files stories and reads open ones | scripts/lib/intake.py, scripts/lib/open_issues.py, scripts/lib/cmd_dispatch.py, scripts/lib/drain_io.py, scripts/lib/bug_intake.py | tests/test_intake.py, tests/test_open_issues.py |
| Story format and filing | Checks story and epic text before it is filed | skills/backlog/scripts/check_story_format.py, skills/backlog/references/story-template.md, scripts/lib/intake.py, scripts/lib/bug_intake.py, scripts/lib/cmd_land.py, skills/audit/scripts/findings.py | tests/test_intake.py, skills/backlog/scripts/test_story_format.py, skills/audit/scripts/test_findings.py |
| Close and done means live | Closes a story only when the change is committed and running | skills/backlog/scripts/complete_story.py, skills/backlog/scripts/live_check.py, scripts/lib/drain_io.py, scripts/lib/maintain.py | skills/backlog/scripts/test_complete_story.py, skills/backlog/scripts/test_live_check.py |
| Board setup and hygiene | Creates the Project, caches reads and reports drift and gaps | scripts/lib/backlog_setup.py, scripts/lib/board_api.py, scripts/lib/board_mirror.py, skills/backlog/scripts/batch_project.py, skills/backlog/scripts/board_rest.py, skills/backlog/scripts/check_board_hygiene.py, skills/backlog/scripts/board_grooming.py, skills/backlog/scripts/check_kanban_baseline.py, shared/kanban-baseline.json | tests/test_backlog_setup.py, tests/test_board_mirror.py, skills/backlog/scripts/test_batch_project.py, skills/backlog/scripts/test_board_hygiene.py, skills/backlog/scripts/test_board_rest.py, skills/backlog/scripts/test_kanban_baseline.py |
| Who may write and be heard | Writes only with push access and ignores outsiders | skills/backlog/scripts/log_action.py, scripts/lib/outsiders.py, scripts/lib/maintain.py, scripts/lib/cmd_dispatch.py, scripts/lib/backlog_setup.py | tests/test_outsiders.py, skills/backlog/scripts/test_log_action.py, tests/test_dispatch.py |
| Owner queue | Holds decisions for the owner and closes answered ones | scripts/lib/cmd_owner.py, scripts/lib/maintain.py, scripts/lib/settle_stopped.py, scripts/lib/cmd_headsdown.py, scripts/lib/bug_intake.py | tests/test_owner_queue.py |
| Bugs and slowdowns | Files bugs and slow runs as stories | scripts/lib/bug_intake.py, scripts/lib/bug_speed.py, scripts/lib/slowdowns.py, scripts/lib/intake.py | tests/test_intake.py |
| Status and reports | Shows progress, speed and token cost | scripts/lib/cmd_status.py, scripts/lib/report_days.py, scripts/lib/usage_sessions.py | tests/test_status.py |
| Health | Checks the machine, repos, chat setup, voice copies and context size | scripts/lib/cmd_health.py, scripts/lib/health_checks.py, scripts/lib/health_chat.py, scripts/lib/health_machine.py, scripts/lib/health_standards.py, scripts/lib/health_topology.py, scripts/lib/context_budget.py | tests/test_health_checks.py, tests/test_context_budget.py, tests/test_voice_copies.py |
| Daily maintenance and upkeep | Fixes machine and repo state, syncs checkouts and trims logs | scripts/lib/maintain.py, scripts/lib/maintain_state.py, scripts/lib/repo_repair.py, scripts/lib/main_checkout.py, scripts/lib/hygiene.py, scripts/lib/storage.py, scripts/lib/failure_log.py, core/hooks/failure-log.sh, scripts/lib/schedules.py | tests/test_maintain.py, tests/test_maintain_report.py, tests/test_main_checkout.py, tests/test_hygiene.py, tests/test_storage.py, tests/test_failure_log.py, tests/test_schedules.py |
| Install, update and settings | Installs, updates and removes the launcher, hooks, jobs and settings | scripts/olivercode, scripts/lib/cmd_install.py, scripts/lib/claude_settings.py, scripts/lib/launchd.py, scripts/lib/launcher.py, scripts/lib/update_state.py, scripts/lib/local_config.py, scripts/qa/rehearse-install.sh, scripts/qa/rehearse-upgrade.sh | tests/test_install.py, tests/test_claude_settings.py, tests/test_launchd_path.py, tests/test_update.py, tests/test_local_config.py, tests/test_clean_clone_install.py |
| Command table and guide | Names each command and walks a new user through them | scripts/lib/cli.py, scripts/lib/cmd_guide.py, scripts/olivercode | tests/test_guide.py, tests/test_launcher_commands.py |
| Setup and onboarding | Takes a new user to a first landed story | docs/SETUP.md, README.md, skills/olivercode-adoption, skills/skill-creation, skills/plan | tests/test_skill_links.py, tests/test_skills_catalog.py |
| Bootstrap and adopted repos | Stamps a repo's standard files, validation, docs check and deploy template | shared/project-bootstrap-manifest.json, core/templates, scripts/olivercode | tests/test_bootstrap_output.py, tests/test_docs_accuracy.py |
| Rules and documents | Holds the agent rules, voice, design, gates and reference | CLAUDE.md, docs/RULES.md, docs/CONTRACT.md, docs/REFERENCE.md, docs/GATES.md, docs/VOICE.md, scripts/lib/reference_check.py, scripts/lib/rename_check.py | tests/test_docs_accuracy.py, tests/test_reference_check.py, tests/test_rename_check.py |
| Audit | Reads a target, verifies findings, files jobs and checks done | skills/audit | skills/audit/scripts/test_audit.py, skills/audit/scripts/test_audit_ledger.py, skills/audit/scripts/test_change_check.py, skills/audit/scripts/test_check_skill_structure.py, skills/audit/scripts/test_cut_measure.py, skills/audit/scripts/test_done_check.py, skills/audit/scripts/test_findings.py, skills/audit/scripts/test_fleet.py, skills/audit/scripts/test_fleet_check.py, skills/audit/scripts/test_load_guard.py, skills/audit/scripts/test_overlap.py, skills/audit/scripts/test_portability.py, skills/audit/scripts/test_sweep.py |
| Bug diagnosis | Walks a hard bug through a loop before code changes | skills/diagnosing-bugs, docs/RULES.md, scripts/lib/drain_story.py | skills/diagnosing-bugs/scripts/test_hitl_loop.py, tests/test_drain_story.py |
| Test isolation | Keeps tests off the owner's real settings, accounts and tools | tests/_support.py | tests/test_harness_isolation.py, tests/test_support_guard.py |

## Upward imports

Source: the `baseline` of `docs/LAYERS.json`, read by `scripts/lib/layer_check.py`. One row per entry, 58 in all, in the order the stages run: a guard that imports the builder or daily upkeep first. Each stage is one story at size M or below, and it removes its rows from the baseline. Names are in scripts/lib.

| Stage | Entry | Function | Change |
|---|---|---|---|
| 1 Safety parts: guards that import the builder | health_standards → agent_loop | install_base, file_gaps | Move `default_branch` and `validation_command` to gitfiles.py |
| 1 Safety parts: guards that import the builder | main_checkout → agent_loop | top of file (3 uses) | Move `default_branch` to gitfiles.py, the git home of #3002, and import it there |
| 1 Safety parts: guards that import the builder | placement → agent_loop | _default_ref | Move `default_branch` to gitfiles.py, the git home of #3002, and import it there |
| 1 Safety parts: guards that import the builder | policy → agent_loop | _default_branch | Move `default_branch` to gitfiles.py, the git home of #3002, and import it there |
| 1 Safety parts: guards that import the builder | repo_repair → agent_loop | top of file | Move `default_branch` to gitfiles.py, the git home of #3002, and import it there |
| 1 Safety parts: guards that import the builder | validated → agent_loop | _merge_base | Move `default_branch` to gitfiles.py, the git home of #3002, and import it there |
| 1 Safety parts: guards that import the builder | run_scope → agent_loop | remove | Move `append_run_log` to failure_log.py, then move run_scope to the basics layer |
| 1 Safety parts: guards that import the builder | health_checks → agent_loop | _advise_validation_turns | Move `LIMITS`, `pin_of`, `is_fixed`, `ceiling` and `limit_note` to limits.py and `run_log_rows` to failure_log.py |
| 2 Safety parts: guards that import daily upkeep, update state or dispatch | placement → maintain | clean | Move `swept_repos` to repo_state.py |
| 2 Safety parts: guards that import daily upkeep, update state or dispatch | main_checkout → maintain | stale_refusal | Move `main_checkout_lag` to repo_state.py |
| 2 Safety parts: guards that import daily upkeep, update state or dispatch | repo_repair → maintain | adopted, _fast_forward, _problem | Move `_repos`, `main_checkout_lag` and `Problem` to repo_state.py |
| 2 Safety parts: guards that import daily upkeep, update state or dispatch | main_checkout → update_state | top of file | Move `ahead_commits`, `upstream` and `ahead_fix` to gitfiles.py |
| 2 Safety parts: guards that import daily upkeep, update state or dispatch | validated → cmd_dispatch | only_drain_landings | Move `own_comments` to a new claims.py in the work layer |
| 3 Other guards | health_checks → intake | _check_error_epic | Move `epic_of` to board_api.py |
| 3 Other guards | health_standards → backlog_setup | _github_gaps, _check_standards | Move `kanban` and `origin_owner_name` to board_api.py |
| 3 Other guards | health_standards → cmd_fleet | _check_standards | Move `_repos_under_root` to repo_state.py |
| 3 Other guards | health_standards → cmd_land | _check_release_age | Move `RELEASE_BRANCH` to gitfiles.py |
| 3 Other guards | health_standards → cmd_repo | top of file, _check_standards | Move `wanted` and `repo_visibility` to repo_state.py |
| 3 Other guards | health_standards → launcher | top of file | Move `launcher_problem` to local_config.py |
| 3 Other guards | repo_repair → cmd_fleet | _hooks, check | Move `repair_hooks`, `hook_plan` and `RUNNER` to repo_gates.py |
| 3 Other guards | repo_repair → intake | top of file | Move `epic_of`, `BACKLOG_CONFIG`, `LOCAL_BACKLOG_CONFIG`, `file_story` and `gh_api` to board_api.py |
| 3 Other guards | health_machine → cmd_install | job_lines | Move `install_jobs` and `real_home` to launchd.py |
| 4 Basics | fleet_name_check → placement | top of file | Move `main_checkout`, `config` and `checkouts` to repo_state.py |
| 4 Basics | schedules → placement | check | Move `config` to repo_state.py |
| 4 Basics | model → run_scope | top of file | Move `make_folder` and `run` with run_scope to the basics layer in stage 1; this row then goes |
| 4 Basics | update_state → cmd_fleet | top of file | Move `FROM_UPDATE_ENV` to local_config.py |
| 5 Owner queue | gh_budget → cmd_owner | _to_owner | Move the queue (`add`, `items`, `close`, `close_key`, `open_items`, `mark_gone`, `compact`, `holds_secret`) to a new owner_queue.py in the basics layer; cmd_owner keeps the command |
| 5 Owner queue | agent_loop → cmd_owner | top of file | Import `add` and `close_key` from owner_queue.py |
| 5 Owner queue | bug_intake → cmd_owner | top of file | Import `add` from owner_queue.py |
| 5 Owner queue | bug_speed → cmd_owner | top of file | Import `open_items`, `close` and `add` from owner_queue.py |
| 5 Owner queue | drain_io → cmd_owner | top of file | Import `add` and `close_key` from owner_queue.py |
| 5 Owner queue | maintain → cmd_owner | close_resolved, _owner_step, sync_restart, _queue_decision, _close_gone | Import `items`, `close`, `add`, `holds_secret`, `mark_gone` and `_FIX` from owner_queue.py |
| 5 Owner queue | maintain_state → cmd_owner | top of file | Import `compact` from owner_queue.py |
| 5 Owner queue | settle_stopped → cmd_owner | top of file | Import `items`, `holds_secret`, `open_items`, `close` and `add` from owner_queue.py |
| 6 Status helpers | agent_loop → cmd_status | _window_row, run_loop | Move `PRICE_NOTE` and `stop_kind` to a new status_rows.py in the basics layer; cmd_status keeps the display |
| 6 Status helpers | bug_intake → cmd_status | bugs | Import `safe` from status_rows.py |
| 6 Status helpers | bug_speed → cmd_status | slowdowns, slowdown_task | Import `kept_rows`, `epoch`, `CLEAN_STOPS`, `text` and `safe` from status_rows.py |
| 6 Status helpers | drain_story → cmd_status | at_cap | Import `PRICE_NOTE` from status_rows.py |
| 6 Status helpers | intake → cmd_status | public_text | Import `safe` from status_rows.py |
| 6 Status helpers | report_days → cmd_status | top of file | Import the row helpers it uses from status_rows.py |
| 6 Status helpers | settle_stopped → cmd_status | top of file | Import `epoch` and `board_open` from status_rows.py |
| 6 Status helpers | slowdowns → cmd_status | top of file | Import `minute`, `epoch`, `tag_repos`, `usage_stories`, `STAGES` and `token_words` from status_rows.py |
| 7 Dispatch helpers | backlog_setup → cmd_dispatch | error_epic_step | Move `own_people`, `own_comments`, `comment_section`, `OUTSIDER`, `CHECK_SECTION`, `gh` and the claim functions to claims.py (stage 2); import `own_people` there |
| 7 Dispatch helpers | drain_io → cmd_dispatch | top of file | Import `gh`, the claim functions and `own_comments` from claims.py; move `file_excerpts`, `headless_brief` and `EXCERPT_CHARS` to a new brief.py in the work layer |
| 7 Dispatch helpers | drain_story → cmd_dispatch | top of file | Import `EXCERPT_CHARS` from brief.py |
| 7 Dispatch helpers | intake → cmd_dispatch | fit, file_story | Import `map_rows`, `modules` from brief.py and `batch_project` from board_api.py |
| 7 Dispatch helpers | report_days → cmd_dispatch | top of file | Import `gh` from claims.py |
| 7 Dispatch helpers | settle_groom → cmd_dispatch | top of file | Import `own_people` from claims.py |
| 7 Dispatch helpers | settle_stopped → cmd_dispatch | top of file | Import `own_people`, `OUTSIDER`, `CHECK_SECTION` and `comment_section` from claims.py |
| 8 Drain, heads down and land helpers | backlog_setup → cmd_drain | error_epic_step | Move `is_epic` to intake.py |
| 8 Drain, heads down and land helpers | settle_groom → cmd_drain | top of file | Import `is_epic` from intake.py |
| 8 Drain, heads down and land helpers | settle_stopped → cmd_drain | top of file | Move `skip_reason`, `resolve_repo` and `Io` to drain_io.py and import them there |
| 8 Drain, heads down and land helpers | drain_story → cmd_headsdown | at_cap | Move `read_spend` and `CAP_REACHED` to a new spend_record.py in the work layer |
| 8 Drain, heads down and land helpers | settle_stopped → cmd_headsdown | judge_answer | Import `record_path`, `active` and `read` from spend_record.py |
| 8 Drain, heads down and land helpers | drain_io → cmd_land | top of file | Move `prepare_worktree`, `resume_worktree`, `squash`, `validate_tests`, `story_body`, `grew`, `unplanned`, `stack` and the note constants to a new land_steps.py in the work layer |
| 9 Command modules used by upkeep | maintain → cmd_health | check_health | Call `command_health` through the command table in cli.py, or move the health run to health_report.py |
| 9 Command modules used by upkeep | maintain → cmd_install | check_links, check_retired_jobs | Import `RULE_LINKS`, `REMOVED_JOBS` and `command_install` from launchd.py (moved in stage 3) |
| 9 Command modules used by upkeep | maintain_state → cmd_install | check_state | Import `REMOVED_JOBS` from launchd.py |

## GitHub calls

Source: a search of every `.py` and `.sh` file for a `gh` command run, tests left out. 20 modules run `gh` themselves, one row each below, then the modules that reach it through a wrapper. Names are in scripts/lib unless a folder is given. Each stage is one story at size M or below. Stages 1 to 5 are filed from this table when #3025 closes, by the backlog filing step per "The backlog" in docs/RULES.md, not by this change or by stage 1.

**The door** is `gh_budget.py`, which already holds the cap, the hold, the queue and the report. It gains `run(args, lane, refuse, timeout, input)`, the one `subprocess.run` of `gh`: it counts the call, refuses it while a hold is on, records a write in its lane, and turns a timeout or a missing gh into a failed result. `log_action.gh` and its timeout move into it, and every row below calls it. Shell files call `olivercode gh-limit run -- gh ...`, which runs the same function. `gh_budget` imports `cmd_owner` upward (stage 5 of the upward imports above), so stage 1 waits on that row or moves the queue first.

**The check** is `direct_gh_calls` in `quality_checks.py`, run by `validate_gates.py`. It refuses a `.py` file outside gh_budget.py that puts `"gh"` first in a `subprocess` call, and a `.sh` file that runs `gh` with no `gh-limit run`. Its baseline lists the files below, and each stage removes its own, as `layer_check.py` does. One row in `tests/test_validate_checks.py` proves a new direct call is refused. `scripts/first_run_check.sh` stays on the list for good: it runs `gh` as a new user in a new HOME to test the real tool.

| Stage | Module | Function | Change | Test |
|---|---|---|---|---|
| 1 Door and check | gh_budget | `_rate_fields`, `_run_gh` | Both call `run`; `_rate_fields` is free, so it passes no lane | tests/test_gh_budget.py |
| 1 Door and check | skills/backlog/scripts/log_action | `gh`, `gh_api` | `gh` becomes `gh_budget.run`; `gh_api` keeps its first-write rule and calls it | skills/backlog/scripts/test_log_action.py |
| 1 Door and check | cmd_repo | `gh-limit` command | Add `run -- gh ...` | tests/test_gh_budget.py |
| 1 Door and check | quality_checks, validate_gates | new `direct_gh_calls` | The check and its baseline | tests/test_validate_checks.py |
| 2 Backlog scripts | skills/backlog/scripts/batch_project | `run_gh` | Call `gh_budget.run` with its 120 seconds | skills/backlog/scripts/test_batch_project.py |
| 2 Backlog scripts | skills/backlog/scripts/check_board_hygiene | `run_gh_soft` | Call `gh_budget.run` | skills/backlog/scripts/test_board_hygiene.py |
| 2 Backlog scripts | skills/backlog/scripts/check_kanban_baseline | `read_fields_from_gh` | Call `gh_budget.run`; its `points_refusal` check moves into `run` | skills/backlog/scripts/test_kanban_baseline.py |
| 2 Backlog scripts | skills/backlog/scripts/complete_story | `main`, `log_landed_builder` | Import `gh_api` from log_action as now; no direct call, so the row is the check | skills/backlog/scripts/test_complete_story.py |
| 3 Board and queue wrappers | board_api | `default_runner` | Call `gh_budget.run` and keep the (code, out, err) shape | tests/test_backlog_setup.py |
| 3 Board and queue wrappers | backlog_setup | `_process`, `Api` | No direct call; runs through board_api | tests/test_backlog_setup.py |
| 3 Board and queue wrappers | health_standards | `_github_gaps` | No direct call; its reads use board_api and check_kanban_baseline | tests/test_health_checks.py |
| 3 Board and queue wrappers | cmd_dispatch | `gh` | Call `gh_budget.run(refuse=True)` in place of `log_action.gh` | tests/test_dispatch.py |
| 3 Board and queue wrappers | intake | `gh_api` | Call `gh_budget.run` | tests/test_intake.py |
| 3 Board and queue wrappers | drain_io | `Io.gh`, `Io.api` | Default runner is `cmd_dispatch.gh`; no change after the row above | tests/test_drain_io.py |
| 3 Board and queue wrappers | cmd_land | `_gh`, the `on-main` label | Goes through `intake.gh_api`; no change after the row above | tests/test_land.py |
| 3 Board and queue wrappers | maintain, repo_repair | story filing | Go through `intake.gh_api`; no change after the row above | tests/test_maintain.py |
| 4 One-shot reads | repo_state | `_gh` | Call `gh_budget.run` with 3 seconds | tests/test_remote_branches.py |
| 4 One-shot reads | placement | the open-pull-request check | Call `gh_budget.run`; its `reserve_call` moves into `run` | tests/test_remote_branches.py |
| 4 One-shot reads | cmd_repo | `repo_visibility` | Call `gh_budget.run` | tests/test_health_checks.py |
| 4 One-shot reads | report_days | `_gh_count` | Call `gh_budget.run` | tests/test_status.py |
| 4 One-shot reads | health_checks | the login read | Call `gh_budget.run` | tests/test_health_checks.py |
| 4 One-shot reads | health_topology | `gh auth status` runner | Call `gh_budget.run`; it spends no points, so it takes no lane | tests/test_health_checks.py |
| 4 One-shot reads | cli | `gh_problem` | Call `gh_budget.run`; `gh --version` is local | tests/test_launcher_commands.py |
| 4 One-shot reads | scripts/hooks/status_hint | the done-story title read | Call `gh_budget.run` with its 2 seconds | tests/test_status_hint.py |
| 5 Audit and shell | skills/audit/scripts/done_check | the epic reads | Call `gh_budget.run`, with the repo as its folder | skills/audit/scripts/test_done_check.py |
| 5 Audit and shell | skills/audit/scripts/findings | `_gh` | Call `gh_budget.run`; findings.py is shared, so it imports the module by path as log_action does | skills/audit/scripts/test_findings.py |
| 5 Audit and shell | core/hooks/gates/commit-msg.sh | the issue-exists read | Run `olivercode gh-limit run -- gh api ...` | tests/test_commit_msg.py |
| 5 Audit and shell | core/hooks/gates/owner-identifiers.sh | the owner-type read | Run `olivercode gh-limit run -- gh api ...` | tests/test_owner_identifiers.py |
| Left as is | scripts/first_run_check.sh | the whole script | Exempt in the check, for the reason above | scripts/first_run_check.sh itself |
| Left as is | model | the git credential helper | Git runs `gh`, not OliverCode; git calls belong to #3002 | tests/test_model.py |

## Story states

Source: `cmd_dispatch.py`, `cmd_drain.py`, `drain_io.py`, `drain_story.py`, `settle_stopped.py`, `settle_groom.py` and `cmd_owner.py`, which each hold part of where a story is, and no module owns it. Names are in scripts/lib. No code changes in this stage. Each later stage is one story at size M or below, filed from the stage rows below when #3026 closes, by the backlog filing step per "The backlog" in docs/RULES.md.

**The module** is `story_state.py` in the work layer. It holds the state names, the allowed moves and one function, `move(story, to, who, reason, next)`, which checks the move is allowed and then writes every place the state is saved, so no caller writes a card, a claim, a comment or a stopped row by itself. A move not in the list below is refused and logged. A story's state is read back from those same places, as today, so nothing new is stored.

**The states.**

| State | Meaning | Saved today |
|---|---|---|
| open | Backlog or Ready, no live claim, nothing in flight | The card's Status; the issue is open |
| claimed | One session holds it and no builder has started | `claims.json` (`gh_budget.claims_path`), a `Claim` comment, the card In Progress, a `claimed` run-log row |
| building | A builder runs in `story/N`'s worktree, or restarts once | The claim, the worktree, `running` and `claim_start` in memory |
| checking | A fresh reader judges a report, or a refused commit is back with the builder | The claim; `out["held"]`, `fixed`, `state["refused"]` and `state["fix"]` in memory |
| landing | Committed and queued; validation and the push run | The claim; `waiting` and `committed` in `drain`, a `queued` row |
| close-waits | Landed, and GitHub's write limit holds the close | The claim; `state["waiting"]` in memory only |
| closed | The change is on the default branch and the issue is closed | The issue, the card Done, a `landed` or `closed` row |
| stopped | The run ended the story without landing it | A `stopped` row, the story comment, the card, `state["blocked"]` and `again`, `STOPPED_ENV` for a restarted drain |
| settled | A reader judged a stopped story | `seen` and `judgements` in the run record, a `Judged` comment, the card |
| owner-waits | Only the owner can decide | A line in `owner-queue.jsonl` under a `kind:slug#N` key |

**Stopped carries two fields.** `reason` is one of: `refused-landing`, `reader-held`, `idle` (rounds changed nothing), `policy-ask`, `saved-work`, `crashed`, `usage-limit`, `end-or-cap`, `not-the-story` (a failure it did not cause), `close-refused`, `environment`, `no-validation`. `next` is who acts: `builder` (one more round in this run), `reader` (the settle pass), `owner` (a queue line is open), `limit` (a reset time) or `none`. Today the reason is free text in the comment, which `cmd_status.stop_kind` reads back by pattern, and who acts next is in no field at all: `drain_io.keep_open` chooses Backlog or Ready, and `settle_stopped` infers the rest.

**The moves.**

| From | To | Who makes it | Today in |
|---|---|---|---|
| open | claimed | the drain or a session | `Io.claim` (`cmd_drain.drain`), `log_action --claim` |
| claimed | building | the drain | `work_story` |
| claimed, building | open | the drain, on a halt, a skip or a finish | `Io.release`, `stop_builders` |
| building | checking | the builder's report or a refused commit | `_work_story` (`read_report`, `refused`) |
| checking | building | the drain, once | `_work_story` (`fixed`), `retry` |
| checking | closed | a passing reader | `finish(stage="met")` |
| building, checking | landing | the builder's commit | `enqueue`, `land_batch` |
| landing | closed | the landing queue | `land_and_close`, `finish` |
| landing | close-waits | the write limit | `CloseWaits`, `close_held` |
| close-waits | closed | the drain, at the limit's end | `close_held` |
| building, checking, landing | stopped | the drain | `_stop`, `struggling_stop`, `policy_stopped`, `put_back`, `Io.keep_open`, `settle` |
| stopped | building | the drain, once | `retry`, `state["again"]` |
| stopped | settled | the settle pass | `settle_stopped.settle`, `act` |
| stopped | open | `act`, `split_stopped` or a restart | `Io.set_card`, `settle_groom` |
| stopped, settled | owner-waits | the drain or the settle pass | `Io.queue_owner`, `drain_io.queue`, `act` |
| owner-waits | settled | the owner's answer | `cmd_owner.close`, `settle_stopped.judge_answer` |
| owner-waits | open | the owner, or maintenance once it is not reported | `cmd_owner.close_key`, `maintain` |
| any open state | closed | the owner, by hand | the issue |

A claim is held in `claimed`, `building`, `checking`, `landing` and `close-waits` and ends only on a move to `open`, `closed` or `stopped`, so no exit leaves a story held.

| Stage | File | Function | Change | Test |
|---|---|---|---|---|
| 1 The module | story_state (new) | `STATES`, `MOVES`, `move`, `Stop` | The names, the move list above and the stopped fields; `move` refuses an unlisted move and writes its places in one order | tests/test_drain_story.py |
| 1 The module | drain_io | `Io.stopped`, `Io.keep_open` | `stopped` takes a `Stop` and logs `reason` and `next`; `keep_open` picks Backlog or Ready from `next` | tests/test_drain_io.py |
| 1 The module | cmd_status | `stop_kind`, `STOP_KINDS` | Read the logged `reason` first; the pattern stays for old rows | tests/test_status.py |
| 2 Claims | cmd_dispatch | `read_claim`, `write_claim`, `clear_claim`, `live_claim` | Become the `claimed` reads and writes of `move`; they move to claims.py with the upward stage 2 | tests/test_claims.py |
| 2 Claims | drain_io | `Io.claim`, `Io.release`, `Io.refresh_claims`, `Io.claimed` | `open → claimed` and the exits to `open` go through `move`; a release that cannot post keeps `owed` | tests/test_drain_io.py |
| 2 Claims | cmd_drain | `take_run`, `local_claims`, `releasing`, `stop_builders` | Release through `move`; a halt moves each building story to `open` or `stopped` | tests/test_drain.py |
| 3 Building and checking | drain_story | `_work_story`, `work_story` | Each early return names its move and `Stop`; the `finally` release is the `claimed → open` move | tests/test_drain_story.py |
| 3 Building and checking | drain_story | `_stop`, `struggling_stop`, `policy_stopped`, `put_back`, `held_comment`, `policy_stop_comment` | Build the comment from the `Stop`, and queue the owner only when `next` is `owner` | tests/test_drain_story.py |
| 3 Building and checking | drain_io | `Io.save_work`, `Io.set_card`, `Io.policy_stop`, `policy_stop_in` | `saved-work` and `policy-ask` are reasons; the card write is part of `move` | tests/test_drain_io.py |
| 4 Landing | drain_story | `land_and_close`, `finish`, `close_held`, `land_batch`, `CloseWaits`, `CloseRefused` | `landing → closed`, `close-waits` and `stopped(close-refused)` are moves; `state["waiting"]` is read from `close-waits` | tests/test_drain_story.py |
| 4 Landing | drain_io | `Io.close_by_script`, `Io.landed`, `Io.commits` | The `closed` write is the move's; a close the checkout refuses is `stopped(environment)` | tests/test_drain_io.py |
| 4 Landing | cmd_drain | `settle` (inner), `close_waiting_in_qa`, `enqueue` | The status loop calls `move`; a QA story with its commit moves to `closed` | tests/test_drain.py |
| 5 The drain's lists | cmd_drain | `drain`, `new_state`, `retry`, `waiting_line`, `run_end_reason` | `blocked`, `again`, `refused`, `limited`, `base` and `waiting` are read from states and `Stop.next`, not kept as lists | tests/test_drain.py |
| 5 The drain's lists | cmd_drain | `skip_reason`, `skip_once`, `STOPPED_ENV`, `start_again`, `hand_off` | A skip is a read of the state; the carried stops are `Stop` rows | tests/test_drain.py |
| 5 The drain's lists | cmd_headsdown | `buildable`, `refused_waiting` | Read open stories by state, and a refused close by `Stop.reason`, not by the comment's first words | tests/test_headsdown.py |
| 6 Settling | settle_stopped | `stopped_stories`, `settle`, `left_alone`, `card_check`, `buildable` | Read `stopped` rows with `next == "reader"`; `seen` and `judgements` are the `settled` record | tests/test_settle_stopped.py |
| 6 Settling | settle_stopped | `act`, `split_stopped`, `write_body`, `shared_faults` | Each outcome is a move: `retry`, `rewrite` and `waits` to `open`, `owner` to `owner-waits`, `fault` to `owner-waits` once for all | tests/test_settle_stopped.py |
| 6 Settling | settle_groom | `groom_move`, `groom_block`, `groom_unblock`, `groom_stage`, `ask` | A card or Blocked by change is a move on an `open` story and is refused on a claimed one | tests/test_settle_stopped.py |
| 7 Owner waits | cmd_owner | `add`, `close`, `close_key`, `items`, `open_items`, `mark_gone` | Stay the queue (moved to owner_queue.py by the upward stage 5); `add` for a story comes only from `move` | tests/test_owner_queue.py |
| 7 Owner waits | drain_io | `queue`, `Io.queue_owner` | Call `move(..., "owner-waits")`; one open line per `kind:slug#N` stays | tests/test_owner_queue.py |
| 7 Owner waits | settle_stopped | `answers`, `judge_answer`, `QUESTION_KEY` | The answer is the `owner-waits → settled` move | tests/test_settle_stopped.py |
| 7 Owner waits | maintain | `close_resolved`, `_close_gone`, `_queue_decision` | Close a story's line through `move` when its cause clears | tests/test_owner_queue.py |

Stages 2 and 7 wait on the upward-import stages named in their rows. Every function that writes a card Status, a claim, a stopped row or a story owner line is in a row above.

## Saved state

Source: every path under the OliverCode home (`failure_log.home()`, `OLIVERCODE_HOME` overrides it) that code or a hook writes, read from the code as it is. No code changes in this stage. Each later stage is one story at size M or below, filed from the stage rows below when #3027 closes, by the backlog filing step per "The backlog" in docs/RULES.md.

Today the home has no list of its files. Each writer picks its own name, mode and cut. The only version in saved state is `"version": 1` in a repo's `.olivercode/policy.json`, which is not in the home. `docs/LIMITS.json` caps the home as a whole (`stateEntries` 80, `stateBytes` 50 MB, `stateLogBytes` 256 KB). A file with no cap of its own grows until `maintain --fix` cuts it.

**The module** is `saved_state.py` in the basics layer. It holds `FILES`, one row per file or folder below (name, form, writer, version, cap), and the calls `read`, `write` and `append`, built on the lock, the temp-file write and the private mode in `failure_log`. A name not in `FILES` is refused, and a validation check fails a home path in code that has no row. `failure_log.read_json` becomes a call to `read`.

**Forms.** `object` is one JSON object replaced whole. `rows` is JSON lines appended. `text` is a log appended. `folder` holds one file per key. `owner` is a file the owner writes.

| File | Form | Writers | Readers | Limit today | Losing it loses work |
|---|---|---|---|---|---|
| `owner-queue.jsonl` | rows | `cmd_owner._append` (plain open) | `cmd_owner`, `cmd_status`, `status_hint`, `drain_io`, `settle_stopped`, `cmd_land`, `agent_loop` | none | Yes: a decision the owner has not answered |
| `gh-queue.jsonl` | rows | `gh_budget` (plain `a+` open), `cmd_ghreplay` | `gh_budget`, `cmd_ghreplay` | none | Yes: a GitHub write not yet sent |
| `gh-project-queue.json` | object | `batch_project` (copies a bad file to `.bad`) | `batch_project` | none | Yes: card changes not yet sent |
| `dispatch-claims.json` | object | `cmd_dispatch.write_claim`, `clear_claim`, `drain_io` | `gh_budget.read_claims`, `cmd_dispatch`, `drain_io` | entries past `CLAIM_HOURS` | No: a story may be taken twice until the issue comment is read |
| `drain-owner-told.json` | object | `drain_io` | `drain_io` | none | No: the owner is told twice |
| `gh-limit.json`, `gh-calls.json`, `gh-writes.json`, `gh-points.json` | object | `gh_budget` | `gh_budget` | a window of 60 or 3600 seconds | No: the budget restarts |
| `gh-pending.json`, `gh-cost.jsonl` | object, rows | `gh_cost` | `gh_cost`, `cmd_status` | 24 hours | No |
| `gh-queue-report.txt` | text | `gh_budget` (one write) | `cmd_ghreplay`, the owner | one report | No |
| `board-OWNER-N.json` | object | `board_mirror` | `board_mirror`, `board_api` | stale files removed by `board_mirror` | No: it is a cache |
| `repo-state.json` | object | `repo_state` | `repo_state`, `health_checks` | none | No: re-read from GitHub |
| `run-log.jsonl`, `run-log.jsonl.1` | rows | `agent_loop` | `cmd_status`, `cmd_headsdown`, `slowdowns`, `bug_speed`, `intake`, `status_hint`, `watch_guard`, `maintain_state` | `RUN_LOG_CAP` (32 × `stateLogBytes`), then `roll` | No: the speed and spend history |
| `run-summary.jsonl` | rows | `agent_loop.summarize_runs` | `cmd_status` | rows kept a year | No |
| `logs/*.log` | text | `cmd_drain`, `cmd_headsdown`, `drain_io` | the owner, `cmd_status` | `LOG_CAP` (`stateLogBytes`), then `roll` | No |
| `failures.log`, `health-notes.log` | text | `failure_log.record`; the shell hooks (`core/hooks/failure-log.sh`, the copies in `core/templates/project`) | `failure_log.entries`, `cmd_status`, `health_checks` | `KEEP_LINES` 1000, cut lines go to `backups/` | No |
| `maintenance.log`, `maintain.out`, `gh-replay.out` | text | `maintain`, the launchd jobs | `cmd_status` | `stateLogBytes`; `cut_log` keeps the cut lines nowhere | No |
| `validated.jsonl`, `launcher` | rows, text | `validated.record` | `validated.check`, `core/hooks/pre-push.sh` | 200 lines, 7 days | No: the push is refused until the tree is validated again |
| `validate-slots/`, `validate-timings-NAME-HASH.json` | folder, object | `smoke_runner` | `smoke_runner` | one file per repo | No |
| `limits.json`, `validate-turns/` | object, folder | `agent_loop` | `agent_loop` | none | No: the turn limits are learned again |
| `report-days.json`, `context-words.json`, `clean-clone-suite.json` | object | `report_days`, `context_budget`, `maintain` | the same, `health_checks` | none | No: `context-words.json` keeps a record that only a lower total lowers |
| `bug-seen.json` | object | `bug_intake` | `bug_intake` | `SEEN_DAYS` 90 | Yes: a held bug that is not yet filed |
| `helpers.json`, `wip-last.json`, `update-fetch-attempt` | object, object, text | `pretool_guard`, `wip_save`, `session_check` | the same | 24 hours, none, none | No |
| `auto-compact.json`, `auto-memory.json` | object | `cmd_install`, `health_chat` | `cmd_install` (uninstall), `health_chat`, `claude_settings` | none | Yes: uninstall then cannot tell what install set from what the owner set |
| `marks/` | folder | `status_hint` | `status_hint` | `MARK_DAYS` 30, by `maintain_state` | No |
| `headsdown/run.json`, `end`, `stop`, `groomed.json`, `report.md` | object, text | `cmd_headsdown`, `settle_groom`, `cmd_status` | the same | none | No: the run record is rebuilt from the run log |
| `runs/SLUG.json` | object | `run_lock` | `run_lock`, `maintain` | removed by `maintain` when its run is gone | No |
| `land/land-REPO-N.log`, `*.lock` | text | `cmd_land` | `cmd_land`, `cmd_status` | 14 days, by `storage.prune` | No |
| `wip-restore/` | folder | `wip` | `wip` | `STATE_SECONDS` 30 days | Yes: uncommitted work saved from a session |
| `rescued/` | folder | `placement` (one patch per removed worktree) | the owner | `rescuedDays` | Yes: uncommitted work of a removed worktree |
| `backups/` | folder | `failure_log.cut`, `placement` (bundles), `maintain` (stashes), `cmd_install` | the owner, `maintain_state` | kept on purpose, left out of `stateBytes`, never cleared by `maintain --fix` | Yes: the only copy of a cut line, a branch or an install file |
| `work/` | folder | `placement` (story worktrees) | `placement`, `maintain_state` | removed after `WORK_SECONDS` 7 days unchanged | Yes: uncommitted work in a worktree |
| `audits/OWNER__REPO/AUDIT-FINDINGS.json`, `runs/` | object, folder | `findings.save` (plain `write_text`, no lock), `findings` records | `findings`, `audit_ledger`, `done_check` | `runs/` 30 days | Yes: an audit split across sessions |
| `audits/sessions/*.json` | folder | `audit` | `audit` | `STATE_SECONDS` 30 days | No |
| `fleet/repo-profiles.json`, `skills/` | owner | the owner | `cmd_fleet`, `cmd_install` | none | Yes: the owner's own words and overrides |
| `adopt/` | folder | no code under `scripts`, `skills` or `core` writes it; a session wrote the files there | none | none | Unknown: the files have no owner. A stage names one or removes the folder with the owner |
| `*.lock` beside each file above | folder | `failure_log.locked` | `maintain_state` (removes a free one) | none | No |

**Old state.** Nothing is deleted to read it.
- Every `object` file gets `"v": 1` on its next write, and every `rows` line gets `"v": 1`. A file or line with no `v` is version 0, which is the format today: it is read as it is and written back with `v`. So an update never needs a bulk move.
- A `v` above the one the code knows is read as far as its known keys go and never written: the writer says the file came from a newer version and leaves it. An older checkout cannot overwrite a newer file.
- A file that cannot be parsed is moved to `backups/NAME.bad-TIME` before the read returns empty, as `batch_project` does today for its queue. `failure_log.read_json` today returns `{}` and the next write replaces the file, which is how `dispatch-claims.json` or `gh-limit.json` would be lost silently.
- A `rows` line that cannot be parsed or lacks its key stays in the file. The reader skips it, as `cmd_owner._lines` does, and a cut moves the lines it removes to `backups/`. `cut_log` and `roll` today drop theirs.
- A `folder` entry or `text` log has no version. Its limit is its age or size, and what a cut removes moves to `backups/` when the row says it loses work.
- An `owner` file is read only. No code writes it, and a malformed one is named in `olivercode health`, not repaired.

| Stage | File | Function | Change | Test |
|---|---|---|---|---|
| 1 The list | saved_state (new) | `FILES`, `read`, `write`, `append`, `set_aside` | One row per file above; versioned read and write; an unparsed file goes to `backups/NAME.bad-TIME` first; a `v` above the known one is read and not written | tests/test_failure_log.py |
| 1 The list | failure_log | `read_json`, `write_private`, `locked` | `read_json` calls `read`; no caller keeps its own copy | tests/test_failure_log.py |
| 1 The list | quality_checks, validate_gates | new `home_files` | A home path in code with no `FILES` row fails, with a baseline for the files still unlisted | tests/test_validate_checks.py |
| 2 Files that hold work | cmd_owner | `_append`, `_lines` | `append` with `v` and mode 600; a line it cannot read stays in the file | tests/test_owner_queue.py |
| 2 Files that hold work | gh_budget, cmd_ghreplay | the `QUEUE` append and rewrite | `append` with `v`; the rewrite after a replay keeps unread lines | tests/test_gh_budget.py |
| 2 Files that hold work | batch_project | the `gh-project-queue.json` read | Call `set_aside` in place of its own `.bad` copy | skills/backlog/scripts/test_batch_project.py |
| 2 Files that hold work | cmd_dispatch, gh_budget, drain_io | `write_claim`, `clear_claim`, `read_claims`, `drain-owner-told.json` | `read` and `write`; an unreadable claims file is set aside, not read as no claims | tests/test_claims.py |
| 2 Files that hold work | bug_intake | the `bug-seen.json` read and write | `read` and `write` | tests/test_drain_io.py |
| 3 GitHub state | gh_budget | `_reserve`, the `gh-limit.json` and `gh-points.json` reads and writes | `read` and `write`; a window file is rebuilt when it is old and set aside when it is not parsed | tests/test_gh_budget.py |
| 3 GitHub state | gh_cost | the `gh-pending.json` and `gh-cost.jsonl` reads and writes | `read`, `write`, `append` | tests/test_gh_budget.py |
| 3 GitHub state | gh_budget | the `gh-queue-report.txt` write | A `text` row, written through `write` | tests/test_gh_budget.py |
| 3 GitHub state | board_mirror, repo_state | the `board-OWNER-N.json` and `repo-state.json` reads and writes | `read` and `write` | tests/test_board_mirror.py |
| 4 Logs and records | agent_loop | `roll`, `summarize_runs`, the run-log append, `limits.json` and `validate-turns/` | `append` with `v`; `roll` moves what it drops to `backups/` | tests/test_agent_loop.py |
| 4 Logs and records | maintain_state | `cut_log` | The cut lines move to `backups/`, as `failure_log.cut` does | tests/test_maintain.py |
| 4 Logs and records | cmd_drain, cmd_headsdown, drain_io | the `logs/*.log`, `maintenance.log`, `maintain.out` and `gh-replay.out` writes | `text` rows with `stateLogBytes` as their cap | tests/test_drain_io.py |
| 4 Logs and records | failure_log, core/hooks/failure-log.sh | `record`, `trim`, `cut` | `record` keeps its form, a text log; the shell writer and the templates name the same file and cut | tests/test_failure_log.py |
| 4 Logs and records | validated, smoke_runner | `record`, `check`, the slot and timing files | `read` and `write`, with `v` on each row | tests/test_validated_push.py |
| 4 Logs and records | maintain, report_days, context_budget | the `clean-clone-suite.json`, `report-days.json` and `context-words.json` reads and writes | `read` and `write`; the context record is set aside, not reset, when it cannot be read | tests/test_context_budget.py |
| 5 Files that hold saved work | wip, placement | `wip-restore/`, `rescued/`, `work/`, the bundle in `backups/` | Each folder has a `FILES` row with its age; a removal checks the row says the folder holds no work | tests/test_wip.py, tests/test_placement.py |
| 5 Files that hold saved work | storage | `prune`, `_retention`, the age lists | Read the ages from `FILES`, not from a second list | tests/test_storage.py |
| 5 Files that hold saved work | findings, audit | `save`, `load`, the session path | `write` through the lock and the temp file; an unreadable ledger is set aside, not raised over | skills/audit/scripts/test_findings.py |
| 6 Caches and markers | cmd_install, health_chat | `auto-memory.json`, `auto-compact.json` | `read` and `write`; uninstall refuses to guess when the record is set aside | tests/test_install.py |
| 6 Caches and markers | pretool_guard, wip_save, session_check, status_hint | `helpers.json`, `wip-last.json`, `update-fetch-attempt`, `marks/` | `read` and `write` | tests/test_pretool_guard.py, tests/test_status_hint.py |
| 6 Caches and markers | cmd_headsdown, settle_groom, cmd_status, run_lock | `headsdown/`, `runs/` | `read` and `write` | tests/test_headsdown.py, tests/test_run_lock.py |
| 6 Caches and markers | cmd_land | the land log and its lock | A `text` row with its 14 days | tests/test_land.py |
| 7 Owner files and the limit | cmd_fleet, cmd_install | `repo-profiles.json`, `skills/` | `owner` rows; health names a file that cannot be read | tests/test_fleet_name_check.py |
| 7 Owner files and the limit | adopt (folder) | the folder | Ask the owner to name its writer or remove it | tests/test_health_checks.py |
| 7 Owner files and the limit | health_checks, maintain_state | `state_limits`, `check_state` | The whole-home caps read the per-file caps in `FILES`, and a file over its own cap is named | tests/test_health_checks.py |

Stage 1 comes first. Stages 2 and 5 hold the files whose loss loses work and are filed before 3, 4 and 6. Every file in the table above is in a row of the stage table, and every function that writes a file under the home is in a row.

## Removing branches and working copies

Source: every call in `scripts/lib` that deletes a worktree, a local branch or an origin branch, read from the code at d888e3ac. Names are in scripts/lib. No code changes in this stage. Each later stage is one story at size M or below, filed from the stage rows below when #3030 closes, by the backlog filing step per "The backlog" in docs/RULES.md.

Today four places each decide on their own what is safe: `cmd_land.cleanup`, `placement` (`save_and_remove`, `sweep`/`_remove_closed`, `clean`, `remote_branches`), `storage._remove_worktree` and `maintain.check_branches`. They differ:

| Check before a delete | `cleanup` | `_remove_closed` | `remote_branches` | `save_and_remove` | `storage` | `check_branches` | `temp_worktree` |
|---|---|---|---|---|---|---|---|
| Commits held by the default branch | yes | no, a bundle instead | yes | caller's | caller's | git `-d` | none |
| Uncommitted files saved or kept | no ignored-file check, so `.env` goes | yes | n/a | patch, keeps ignored local files | yes | n/a | none |
| Open pull request | no | yes | yes | n/a | n/a | no | n/a |
| Live claim or recent use | no | yes | no | caller's | no | no | no |
| Lease on the origin delete | yes | yes | yes | n/a | n/a | n/a | n/a |

Two deletes lose work today. `cleanup` runs `git worktree remove` on a clean-looking copy, and git deletes its ignored `.env` and settings files. `gitfiles.temp_worktree` runs `worktree remove --force` and `rmtree` on its path in `finally`, even when its own `worktree add` failed, so a path someone else holds goes. Health also tells the owner to run bare `git worktree remove` and `git push origin --delete`, which skip every check.

**The rule.** Two functions in `placement.py`, the guards layer where `save_and_remove`, `held_reason`, `uncommitted`, `held_by_default` and `_open_pr` already are: `remove_checkout(path)` and `remove_branch(repo, name, where)`. Each returns one line, `REMOVE`, `KEEP` or `FAILED`, with the reason. Placement is the home because it holds the parts already and no new module is needed.
- A checkout goes only when its commits are on the default branch's remote, its changes are saved first as a patch under `rescued/` and the save succeeded, nothing in it is an ignored env, secrets or local-settings file (no patch holds those), OliverCode does not run from it, no claim holds its story, and no builder used it in the last `FRESH_HOURS`. Otherwise it stays and the line says why. It is removed without `--force` unless the patch was saved.
- A branch goes only when the default branch holds its commits (`held_by_default`) or a bundle of its refs was written first; no worktree has it checked out; it is not the default, `main`, `master`, `develop` or the `engineBranch`; and an origin branch has no open pull request, or one GitHub cannot be asked about. An origin delete carries `--force-with-lease` on the sha just read, so a branch that moved stays.
- A removal that cannot read a state (git fails, the list is unreadable) keeps what it holds.

**No place can skip it.** A validation check, `removals`, in `quality_checks.py` and run by `validate_gates.py` like `home_files` in the saved-state stages, fails on a `"worktree", "remove"`, `"branch", "-D"`, `"branch", "-d"`, `--delete` push or `shutil.rmtree` of a checkout in `scripts/lib` outside `placement.py`. A baseline holds the rows below; each stage deletes its rows from it, and the last stage leaves it empty except `temp_worktree`. `temp_worktree` stays in `gitfiles.py`, below the guards layer: it keeps its own removal but removes only when its `worktree add` succeeded.

**One set of tests.** `tests/test_placement.py` keeps one table of cases, each a state of a target and the line it gets. The deletes of the other files' tests move into it, and their selection tests (which entry is old, merged or closed) stay with the caller.

| Kept case | Covers the cases that go |
|---|---|
| Landed, clean copy: copy, local and origin branch go | tests/test_land.py landed story loses its worktree and both branches; tests/test_remote_branches.py apply deletes the merged branch, a story branch is listed; tests/test_maintain.py tidy bundles then removes, a just closed story goes |
| Commits not on the default branch, local or origin, keep everything | tests/test_land.py origin branch with a commit the land did not start from; tests/test_remote_branches.py trunk default, branch that moved after the check; tests/test_maintain.py unmerged branch older than a day, old story branch while its story is open |
| Tracked or untracked change: patch saved, then removed; a patch that cannot be written keeps the copy | tests/test_placement.py save_and_remove and unwritable patch; tests/test_maintain.py dirty closed worktree saved and removed, patch that cannot be saved |
| Ignored env or secrets file keeps the copy whole, for every caller (new for `cleanup`) | tests/test_placement.py ignored env or secrets file; tests/test_maintain.py closed worktree with an ignored env file |
| Held: OliverCode runs from it, a live claim, used within `FRESH_HOURS`, branch checked out in another worktree | tests/test_placement.py worktrees that hold the running code; tests/test_maintain.py claimed and freshly used work, branch checked out; tests/test_remote_branches.py branch a worktree has checked out; tests/test_storage.py base worktree younger than 3 days, checked-out branch |
| Open pull request, or a pull request check that is refused or fails, keeps the origin branch; a moved origin branch stays under the lease | tests/test_remote_branches.py open pull request, refused or failed check, story branch with open pull request; tests/test_maintain.py open pull request and refused delete |
| Closed story: bundle first; no bundle, nothing removed | tests/test_maintain.py bundle then removal, refused delete keeps a bundle |
| Protected names and the default branch are never removed | tests/test_remote_branches.py trunk default; tests/test_maintain.py develop-only repo and engine branch |
| Unreadable git state keeps what it holds | tests/test_remote_branches.py worktree list git cannot read; tests/test_placement.py unreadable status |
| `temp_worktree`: a failed add removes nothing (new) | tests/test_settle_stopped.py asserts only the call, so this case is new in tests/test_validate_checks.py beside `removals` |

Kept in place, because they select and do not delete: tests/test_storage.py name, age, link and held-entry cases; tests/test_maintain.py `test_a_worktree_with_no_folder_is_pruned` (a record whose folder is gone) and the move out of the older folder; tests/test_health_checks.py spent worktree line.

**Lines today** (functions and the tests named above, counted by `ast`): code 404 lines in 9 files, tests 421 lines in 6 files. By file, code: placement 179, maintain 124, cmd_land 28, health_standards 31, storage 20, gitfiles 7, maintain_state 10, cmd_health 5. By file, tests: test_maintain 177, test_placement 88, test_remote_branches 85, test_storage 43, test_land 19, test_health_checks 9. The last stage adds its count here for comparison.

**Left out, with the reason.** None of these removes a branch or a working copy.
- `cmd_land._clean_debris`: untracked files a validation run made, in a land worktree, found by a read taken before it.
- `run_scope.remove`, `maintain_state.check_run_folders`, `sweep_test_leftovers`: temp run folders named `olivercode-PID-…`, held by no live process; they hold no checkout.
- `maintain_state.check_state` (`UNREAD_STATE`, `marks/`), `storage.prune` (land logs, restore and audit state): files in the OliverCode home, covered by the saved-state stages.
- `wip.prune`: age-cuts `refs/wip/` snapshots after 7 days; saved-state stage 5 owns it.
- `hygiene._clear_strays`: `.git N` sync copies with no objects, refs or hooks; files in them move to the archive.
- `fetch --prune`: drops local copies of refs origin already removed.
- `cmd_land.resume_worktree` (`branch -f`, `reset --keep`): moves a branch to a saved sha; tests/test_land.py `test_an_existing_branch_with_its_worktree_keeps_commits_and_uncommitted_work` covers it.
- `cmd_land.promote`, `rollback`: push the default branch after an archive tag; the policy guard refuses a delete of it.

| Stage | File | Function | Change | Test |
|---|---|---|---|---|
| 1 The rule | placement | `remove_checkout`, `remove_branch` (new), `save_and_remove`, `remove_landed` | Build both from the checks above; `save_and_remove` and `remove_landed` call `remove_checkout`; the line is `REMOVE`, `KEEP` or `FAILED` with the reason | tests/test_placement.py |
| 1 The rule | quality_checks, validate_gates | new `removals` | Fails on a removal call outside `placement.py`, with a baseline of the rows below | tests/test_validate_checks.py |
| 1 The rule | gitfiles | `temp_worktree` | Remove only when its `worktree add` succeeded; the one exemption in `removals` | tests/test_validate_checks.py |
| 2 Landing | cmd_land | `cleanup` | Call `remove_checkout` and `remove_branch` for the worktree, local branch and origin branch; the ignored-file gap closes here | tests/test_placement.py |
| 3 Closed stories and origin | placement | `sweep`, `_remove_closed` | The worktree, local and origin steps call `remove_checkout` and `remove_branch`; the bundle stays the save for refs | tests/test_placement.py |
| 3 Closed stories and origin | placement | `clean`, `remote_branches`, `prunable_remote` | The per-worktree and per-branch decisions call the two functions; the merged and prunable selection stays | tests/test_placement.py |
| 3 Closed stories and origin | drain_story, cmd_repo, complete_story | the `remove_landed`, `sweep` and `clean` calls | No change to callers beyond the new return line; confirm no caller removes on its own | tests/test_drain_story.py |
| 4 Daily upkeep | maintain | `check_branches` | `branch -d` becomes `remove_branch`; the merged and busy selection stays | tests/test_placement.py |
| 4 Daily upkeep | maintain | `check_worktrees` | `worktree prune` (records of folders already gone, no work to lose) goes into placement as `forget_missing`; the move stays in maintain, not a removal | tests/test_placement.py |
| 4 Daily upkeep | maintain, maintain_state | `check_tidy`, `stray_worktree_files` | A `work/` entry that holds a git checkout goes through `remove_checkout`, and other entries go as today | tests/test_maintain.py |
| 5 Storage, health | storage | `_remove_worktree`, `_old_base_worktree` | `_remove_worktree` calls `remove_checkout`; the name, age and origin-commit selection stays | tests/test_storage.py |
| 5 Storage, health | cmd_health | `spent_worktree_lines` | Name `olivercode clean --apply`, not bare `git worktree remove` | tests/test_health_checks.py |
| 5 Storage, health | health_standards | `_branches_gap` | Drop `git push origin --delete only …`; the fix is `olivercode clean --apply` and the owner for any branch not marked safe | tests/test_hook_install_health.py |
| 5 Storage, health | quality_checks | `removals` baseline | Empty except `temp_worktree` | tests/test_validate_checks.py |

Stage 1 comes first and stages 2 to 5 can follow in any order, because each deletes only its own rows from the baseline. Every place named in "Today" and every call in `scripts/lib` that deletes a branch or a working copy is in a row above or in the left-out list, and every function that does is in a row.

## Command reading

Source: every `.py` and `.sh` file under `scripts`, `skills` and `core` that splits a command line, read from the code as it is, and a probe of each guard with the commands below. No code changes in this stage. Each later stage is one story at size M or below, filed from the stage rows below when #3029 closes, by the backlog filing step per "The backlog" in docs/RULES.md.

`policy.py` already holds most of the reading (`lex`, `read_line`, `unwrap`, `commands_with_env`, `write_segments`, `_view`), and #2881 and #2903 moved the guards onto it. What is left is what each guard still does itself: which nested forms it follows, what it does with a line it cannot parse, and how it finds a redirect. Two functions named `segments` exist, one in `policy.py` and one in `gh_guard.py`, and they return different words.

**The one reader** is `policy.commands(command, bodies=False, spell=False)`. It yields one row per simple command: the words stepped past, the environment, the name, the words after it, whether a loop or `xargs` repeats it, and the folder it runs in. It follows `bash -c`, `sh -c`, `eval`, a heredoc a shell reads, `$(...)` and backticks inside double quotes, and `xargs`, to the depth `commands_with_env` allows today. It lexes with `REDIRECT_CHARS`, so a redirect is its own word, and it reads a line that does not parse part by part, as `gh_guard._steps` does. Each guard keeps its rule and loses its reading. `commands_with_env`, `write_segments`, `segments`, `commands_by_folder`, `gh_guard._steps` and `gh_guard.segments` become calls to it or go.

**Readers today**, one row each.

| Reader | Splits with | Follows | A line it cannot parse |
|---|---|---|---|
| `policy.commands_with_env`, `commands_by_folder`, `evaluate_bash`, `headless_download` | `lex` with `OPERATOR_CHARS` | `bash -c`, `eval`, shell heredoc, `cd`, `git -C` | read as nothing |
| `policy.write_segments` | `lex` with `REDIRECT_CHARS` | `bash -c`, `eval`, shell heredoc, every heredoc body | the body is skipped |
| `policy._view`, `_pattern_views` | `shlex` with `OPERATOR_CHARS`, rendered as text for `DENY_COMMANDS` | `bash -c`, `eval`, shell heredoc | the line as written |
| `policy.redirect_targets`, `_write_targets` | the words from `write_segments` or `commands_with_env`, then a split on `>` inside a word | none | none |
| `commit_guard._commits` | `policy.segments`, then its own walk and `shlex.split` for an alias | `bash -c`, `eval`, shell heredoc, `cd`, `export`, aliases | read as nothing |
| `reset_guard.reason`, `archived_guard.reason`, `main_checkout.reason` | `commit_guard._commits`, a private name | what `_commits` follows | read as nothing |
| `gh_guard._steps`, `segments`, `top_level_steps` | `policy.lex`, then its own wrapper, `xargs` and loop walk, and a character scan | `bash -c`, `python -c` strings, shell heredoc, `$(...)` and backticks in quotes, `xargs`, loops | `re.split`, then `shlex.split` of each part |
| `gh_guard._step_writes`, `_script_word`, `_writes_by_untracked_script`, `refusal` | the steps above, plus `command.split()` and a regex on the raw line (`gh project item-edit`) | a script file | follows `_steps` |
| `gh_watch._reads`, `_printed`, `saw_limit` | `gh_guard.segments` | what `gh_guard` follows | follows `_steps` |
| `watch_guard._endless`, `_substituted`, `reason` | `policy.segments`, its own `SUBSTITUTION` regex, and `RUN_LOG in command` on the raw line | `eval`, `bash -c`, shell heredoc, `$(...)` | not a loop |
| `memory_guard._shell_targets` | `policy.write_segments`, `head`, `_write_targets`, `after_cd` | what `write_segments` follows | no targets |
| `main_checkout._shell_writes` | the same four calls in the same loop | what `write_segments` follows | no targets |
| `placement_guard.reason` | `policy.lex(read_line(bodies=True))`, so a heredoc body counts as lines | `cd` only | the parts before the break, then it stops |
| `placement_gate.scratch_violation`, `violation`, `repo_create_violation` | its own redirect rule (a word that starts with `>`) and `words.index("git")` | none | none |
| `pretool_guard.suite_reason` | the `SUITE` regex and a `test_*.py` count on the raw line, and `commands_with_env` | a keyword before the script | read as nothing |
| `agent_loop.plain_argv` | `shlex` with `punctuation_chars` | none: it runs a named check without a shell and refuses any operator | not run |

These are not readers and stay as they are: the `shlex.quote` and `shlex.join` calls that build a command (`cmd_dispatch`, `agent_loop`, `cmd_drain`, `health_standards`, `repo_repair`, `launchd`, `cmd_repo`, `update_state`, `health_report`, `cmd_install`, `gates/repo-local.sh`, and `commit_guard` when it rebuilds an alias line) and the `shlex.split` in `scripts/qa/rehearse-upgrade.sh`, which reads the installed hook commands in a settings file.

**Commands two readers judge differently**, each run against the guards as they are.

| Command | Follows or refuses it | Passes it | After |
|---|---|---|---|
| `bash -c 'touch out-x.txt'`, `eval "git clone URL /tmp/zz"` | `memory_guard`, `main_checkout`, `commit_guard`, `gh_guard` | `placement_guard` | `placement_guard` follows it |
| `echo "$(git commit --no-verify)"`, `echo "$(echo x > ~/.claude/projects/a/memory/m.md)"` | `gh_guard` | `commit_guard`, `reset_guard`, `archived_guard`, `memory_guard`, `main_checkout` | every guard follows a substitution inside quotes |
| `echo . \| xargs git reset --hard`, `echo a \| xargs git commit --no-verify`, `echo x \| xargs git clone URL /tmp/zz`, `echo \| xargs bash -c 'while pgrep a; do sleep 1; done'` | `gh_guard` | `reset_guard`, `commit_guard`, `archived_guard`, `placement_guard`, `watch_guard` | every guard follows `xargs` |
| `git commit --no-verify; echo "x` (an odd quote) | `gh_guard` reads each part; `placement_guard` reads the first part | `commit_guard`, `reset_guard`, `archived_guard`, `commands_with_env` read none | every guard reads part by part |
| `echo a>out-x.txt` | `policy._write_targets` names `out-x.txt` | `placement_gate` keeps `a>out-x.txt` as one word | one rule: `>` is its own word, so both refuse |
| `grep 'p->x' f` | `policy._write_targets` names `x`, so a write guard refuses a protected `x` | `placement_gate`, and `tests/test_placement.py` pins it | stays: the write guards keep refusing a protected `x`, since a quoted `>` may still be a redirect to a shell that unquotes it; `placement_gate` keeps passing it, and `FORMS` pins both |
| `cat <<EOF` with `git clone URL /tmp/q` in its body | `placement_guard` reads the body as lines | `commit_guard` and `gh_guard` read it as data | stays: the one reader keeps the `bodies` option for `placement_guard`, so no refusal goes |

Every other refusal stays. A stage only moves a guard's reading to the one reader, and each command in the table above is a test row in the stage that adopts it. No refusal goes: the `grep 'p->x'` row keeps the write guards' refusal, and each guard's own pass stays as it is.

**Stages.** Every place above has a row.

| Stage | File | Function | Change | Test |
|---|---|---|---|---|
| 1 The reader | policy | `lex`, `commands_with_env`, `write_segments`, `segments`, `commands_by_folder`, `read_line` | Add `commands`, with the nested forms, `xargs`, the part-by-part fallback and `REDIRECT_CHARS`; the others call it or go | tests/test_policy.py |
| 1 The reader | policy | `_view`, `_pattern_views` | Build the view from `commands` | tests/test_policy.py |
| 1 The reader | policy | `redirect_targets`, `_write_targets` | Keep the split on `>` inside a word for the write guards, in one place, so `grep 'p->x'` still names `x`; unquoted `>` comes from the lexer | tests/test_policy.py |
| 1 The reader | policy | `evaluate_bash`, `headless_download` | Call `commands` | tests/test_policy.py |
| 2 The commit family | commit_guard | `_commits`, `_alias` | Call `commands`; keep the alias walk, `export`, `cd` and the config keys; `_alias` splits with the same lexer | tests/test_commit_guard.py |
| 2 The commit family | reset_guard, archived_guard | `reason` | Call a public name for `_commits` | tests/test_reset_guard.py, tests/test_archived.py |
| 2 The commit family | main_checkout | `reason` | Call the same public name | tests/test_main_checkout.py |
| 3 The write guards | memory_guard, main_checkout | `_shell_targets`, `_shell_writes` | One call in policy returns the write targets with their folder; both call it | tests/test_memory_guard.py, tests/test_main_checkout.py |
| 3 The write guards | placement_guard | `reason` | Call `commands(bodies=True)`; follow `bash -c` and `eval` | tests/test_placement.py |
| 3 The write guards | placement_gate | `scratch_violation` | Call `redirect_targets` in place of its own rule | tests/test_placement.py |
| 4 The GitHub guards | gh_guard | `_steps`, `segments`, `top_level_steps`, `_shell_options` | `_steps` calls `commands` and keeps the gh rules; `xargs`, loops and the quoted substitution move into `commands`; the second `segments` goes | tests/test_gh_budget.py |
| 4 The GitHub guards | gh_guard | `_step_writes`, `_script_word`, `_writes_by_untracked_script`, `refusal` | Read the words from `commands`; the raw `item-edit` regex and `command.split()` read its words | tests/test_gh_budget.py |
| 4 The GitHub guards | gh_watch | `_reads`, `_printed`, `saw_limit` | Call `commands` in place of `gh_guard.segments` | tests/test_gh_budget.py |
| 5 Watch and suite | watch_guard | `_endless`, `_substituted`, `reason` | Call `commands`; drop `SUBSTITUTION`; match `RUN_LOG` on the words | tests/test_watch_guard.py |
| 5 Watch and suite | pretool_guard | `suite_reason` | Match `validate.sh` and `smoke_runner` on the words from `commands`; drop `SUITE` | tests/test_pretool_guard.py |
| 5 Watch and suite | agent_loop | `plain_argv` | None: it runs a check and refuses any operator, which no guard needs | none |

**One set of tests.** `tests/test_policy.py` stays. It gains one table, `FORMS`: a command and the guards that must refuse it, run through the entry of each guard (`commit_guard.reason`, `reset_guard.reason`, `archived_guard.reason`, `gh_guard.refusal`, `watch_guard.reason`, `memory_guard.reason`, `main_checkout.reason`, `placement_guard.reason`). It holds one row for each command in the table above, and the plain forms: a wrapper, a shell keyword, a group, a function, a flag cluster, `bash -c`, `eval`, a chain, `cd` then a write, a quoted word that names the command, and a heredoc. The guard files keep only what the guard does with the words: alias depth, the hold, loop bounds, memory rules and path homes.

| Case that goes | Kept row in `FORMS` |
|---|---|
| `test_reset_guard`: chained commands are read, keywords are read | chain, keyword |
| `test_memory_guard`: a redirect or `tee` is refused and quoted text is not; a write after `cd` is resolved | redirect, quoted word, `cd` then a write |
| `test_main_checkout`: a shell write is refused and quoted text is not | redirect, quoted word |
| `test_placement`: a command that only names `git clone`; a wrapped clone or scratch write; `grep 'p->tmp-name'` | quoted word, wrapper, `grep 'p->x'` |
| `test_watch_guard`: other loops and quoted text run | quoted word |
| `test_gh_budget` `TestUsesGh`: a heredoc to `bash`, a file that is only named | heredoc, quoted word |
| `test_pretool_guard`: a script run after a shell keyword | keyword |
| `test_policy`: wrapper, keyword group or function, flag cluster or `eval`, descriptor redirect | the same rows, moved into the table |

**Lines today**, counted from the functions in the rows above (`ast`, whole functions) and the tests of reading in each file. Each later stage reports the change, and the last stage reports the total again.

| | Code | Tests |
|---|---|---|
| policy | 212 | 434 (`test_policy.py`) |
| commit_guard | 135 | 111 |
| gh_guard, gh_watch | 225 + 64 | 158 (`test_gh_budget.py`, `TestGuardCheck` to `TestEveryWriteIsCounted`) |
| watch_guard | 61 | 104 |
| memory_guard, main_checkout | 15 + 13 | 78 + 20 |
| placement_guard, placement_gate | 14 + 87 | 59 |
| reset_guard, archived_guard | 22 + 10 | 62 + 45 |
| pretool_guard, agent_loop | 13 + 9 | 19 |
| **Total** | **880** | **1090** |

## Transcript reading

Source: every `.py` file under `scripts` and `skills` that opens a Claude Code transcript (`~/.claude/projects/*/ID.jsonl` and its `subagents/` folder) or reads a row of one, read from the code as it is, and a timing of the three hooks that read one. No code changes in this stage. Each later stage is one story at size M or below, filed from the stage rows below when #3031 closes, by the backlog filing step per "The backlog" in docs/RULES.md.

`usage_sessions.py` already holds the line reader (`rows`, `json_objects`, `messages`, `_reply_in`), the file finder (`transcript`, `_recent`, `_session`), the rates and the two sums. It is the one module and keeps its name: eleven files import it. What is left is what each place still knows about the format itself: its own `json.loads` of a line, its own test for the shape of a row, and its own glob for a subagent folder. A change in the format is fixed in five of these places today, not one.

**The one module** is `usage_sessions` with these added, each a plain function on one row or one path:
- `reply_in(line)`, public: the cheap `"usage"` test, then (time, message, folder). `_chat_calls`, `day_spend`, `messages` and `_chat_lines` call it. It takes `chats_only`, which skips `isSidechain` and `sdk-cli` rows, as `_chat_calls` does.
- `compaction(row)`: (trigger, tokens before, uuid) for a `compact_boundary` row, else None. `_chat_calls` and `handoff_note` call it.
- `typed(row)`: the text blocks of a user row that is not `isMeta`. `model_guard.owner_text` calls it and keeps `from_owner`, which is a rule about words and stays in the hook.
- `blocks(row)`: the content blocks of a row. `_transcript_blocks` and the `tool_result` loop in `_helpers_running` call it.
- `agent_events(row)`: what `track_agents` reads today (`async_launched`, `resumedAgentId`, `task_id`, `<task-notification>`), moved from `process_table`, which keeps the process table.
- `epoch(row)`: the row's time, from `iso_epoch(row["timestamp"])` with its four errors caught once. `handoff_note`, `track_agents` and `_chat_calls` call it.
- `subagents(path)` and `recent(projects, since)`, public: the one glob for a subagent file and the one walk of the folder. `session_of(path)` is `_session` made public, so `report_days` stops calling `_recent`, `_session` and `messages` by their private names.

**Hooks stay fast.** Measured today with the command `time -p python3 scripts/hooks/HOOK.py < INPUT.json`, three runs each, on one synthetic transcript of 30,000 assistant lines and 300 owner messages (21.6 MB, in a scratch home, so no real state is read or written):

| Hook | Reads | Seconds today |
|---|---|---|
| `early-stop-guard.py` (Stop) | newest first, to the owner's last message | 0.04 |
| `status_hint.py` (UserPromptSubmit) | `handoff_note`: the whole file; `day_spend`: new bytes only, 0.5 s cap (`SPEND_SECONDS`) | 0.15 |
| `pretool_guard.py` (Agent call) | `owner_messages`: the whole file; `_helpers_running` reads the chat file and each helper file | 0.24 |

Each stage that moves a hook's reading repeats the same command on the same input and states the three seconds in its commit message. The stage fails when a hook takes more than 0.05 s longer, or `early-stop-guard` stops reading newest first. The one module keeps three things that make today's times: the `"usage"` and `"compact_boundary"` substring test before any `json.loads`, `newest_first` for the Stop hook, and the byte offset `day_spend` saves. Neither a helper start nor a prompt reads more than it does now.

**Places that read a transcript**, one row each, with the lines of code (whole functions, `ast`) and the test that covers each today.

| Place | Reads for | Own parse today | Lines | Test today |
|---|---|---|---|---|
| `usage_sessions` | the module: `rows`, `messages`, `_reply_in`, `usage_between`, `_recent`, `split_in`, `day_spend` | none: it is the reader | 180 | `test_usage_sessions.py` (62 of 92) |
| `model_guard.owner_text`, `owner_messages` | the owner's typed words, for the model guard and `pretool_guard` | the shape of a user row | 12 | `test_model_guard.py` (7 of 83) |
| `early-stop-guard._current_turn`, `_transcript_blocks`, `_refused_calls` | the current turn, and which tool calls were refused | content blocks and `tool_result` | 36 | `test_early_stop_guard.py` (201, all cases run the hook on a written transcript) |
| `pretool_guard._helpers_running` | helpers still running, from the chat file and `subagents/agent-*.jsonl` | `tool_use_id` in a user row, its own glob | 25 | `test_helper_guard.py` (147) |
| `status_hint.handoff_note` | auto-compactions and the first row's age | `compact_boundary`, `timestamp` | 21 | `test_status_hint.py` (32 of 319) |
| `status_hint` spend (`day_spend` call) | the day's spend, new bytes only | none: calls the module | 0 | `test_status_hint.py`, `test_usage_sessions.py` |
| `health_chat._chat_calls`, `_chat_summaries`, `_chat_starts` | chats that passed the context limit or were summarized | its own `json.loads`, `isSidechain`, `sdk-cli`, `compactMetadata`, `fromisoformat`, `glob("*/*.jsonl")` | 69 | `test_health_checks.py` (81, the `Transcripts`, `AutoCompact` and `ChatStart` classes) |
| `process_table.track_agents` | background agents a transcript still runs | `toolUseResult`, `<task-notification>` | 23 | `test_helper_guard.py` only; `test_process_table.py` has no case |
| `cmd_land.log_chat_build` | token rows of a chat landing | its own `rglob("*/subagents/*.jsonl")` | 28 | `test_land.py` (31) |
| `slowdowns._run_usage` | tokens of a scheduled task's run | its own `glob("subagents/**/*.jsonl")` | 10 | none |
| `agent_loop.timed_out` | tokens of a run that timed out | none: calls `usage_between` | 6 | `test_agent_loop.py` (7) |
| `report_days._chat_lines` | each chat's tokens and dollars | `_recent`, `_session`, `messages` by private name, its own sum and `seen` set | 33 | none |
| `cmd_status.window_split` | each window's chat usage | none: calls `split_in` | 0 | `test_status.py` (11) |

Not readers: `storage` names `~/.claude/projects` to size and list it, and `cmd_install`, `memory_guard` and `first_run_check.sh` name the folder as a path or in a pattern. None opens a transcript. `scripts/lib/health_chat.py` imports `TOKENS`, which is a constant and stays.

**Stages.** Every place above that reads has a row.

| Stage | File | Function | Change | Test |
|---|---|---|---|---|
| 1 The format | usage_sessions | `_reply_in`, `_recent`, `_session`; new `compaction`, `typed`, `blocks`, `epoch`, `subagents` | Make the three public; add the five, each on one row or path; `reply_in` takes `chats_only` | tests/test_usage_sessions.py |
| 2 The hooks | model_guard | `owner_text`, `owner_messages` | `owner_text` calls `typed` and keeps `from_owner` | tests/test_model_guard.py |
| 2 The hooks | early-stop-guard | `_current_turn`, `_transcript_blocks`, `_refused_calls` | `_transcript_blocks` calls `blocks`; the Stop turn still reads newest first | tests/test_early_stop_guard.py |
| 2 The hooks | pretool_guard | `_helpers_running` | Find the files with `subagents` and read the `tool_result` ids from `blocks` | tests/test_helper_guard.py |
| 2 The hooks | status_hint | `handoff_note` | Call `compaction` and `epoch` | tests/test_status_hint.py |
| 3 Health and agents | health_chat | `_chat_calls`, `_chat_summaries`, `_chat_starts` | `_chat_calls` calls `recent`, `reply_in(chats_only=True)` and `compaction`; its own parse goes | tests/test_health_checks.py |
| 3 Health and agents | usage_sessions, process_table | `track_agents` | Move to `agent_events` in `usage_sessions`; `pretool_guard` calls it there | tests/test_helper_guard.py |
| 4 Spend | slowdowns, cmd_land | `_run_usage`, `log_chat_build` | Both call `subagents`; one glob | tests/test_land.py |
| 4 Spend | report_days | `_chat_lines` | Call `recent`, `session_of` and `reply_in` by public name | tests/test_status.py |
| 4 Spend | usage_sessions | `messages`, `usage_between`, `split_in`, `day_spend` | `day_spend` and `messages` share `reply_in`; no second `json.loads` of a line | tests/test_usage_sessions.py |

Stage 1 comes first and adds code. Stages 2, 3 and 4 each remove a place's own parse, and each states the three hook seconds in its commit message. `agent_loop.timed_out` and `cmd_status.window_split` call the module already and have no row.

**One set of tests.** `tests/test_usage_sessions.py` stays, and gains one table, `LINES`: a real-shaped transcript line and what each of `reply_in`, `compaction`, `typed`, `blocks`, `agent_events` and `epoch` gives for it. Rows: an assistant reply with usage, one with no usage, one still being written, a sidechain reply, an `sdk-cli` reply, a typed user message, a user message of text blocks, a `tool_result`, an `isMeta` row, an auto and a manual `compact_boundary`, `async_launched`, a resumed agent, `TaskStop`, a `<task-notification>`, and a time with `Z` and one with none. The hook tests keep what the hook does with the words.

| Case that goes | Kept row in `LINES` |
|---|---|
| `test_model_guard`: the model the owner names is allowed; injected text that names opus does not unlock it | typed message, `isMeta` row, `tool_result` |
| `test_early_stop_guard`: a question from an earlier turn does not count | typed message, which ends the turn |
| `test_helper_guard`: a finished or stopped helper frees the chat, a resumed one counts | `async_launched`, `TaskStop`, resumed agent, `<task-notification>` |
| `test_health_checks`: the `Transcripts` rows for a sidechain, a headless run and a repeated message id | sidechain reply, `sdk-cli` reply, reply with usage |
| `test_land`: two stories of one session count each message once | stays: it pins `usage_between` and the span, not a row |

A stage deletes a case only after the row that covers it passes. `report_days._chat_lines` and `slowdowns._run_usage` have no test today. The stage that moves them adds one row to the `usage_sessions` table, not a test file.

**Lines today**, counted as the table above counts them. Each later stage reports the change, and stage 4 reports the total again.

| | Code | Tests |
|---|---|---|
| usage_sessions | 180 | 62 (`test_usage_sessions.py`) |
| model_guard, early-stop-guard, pretool_guard, status_hint | 12 + 36 + 25 + 21 | 7 + 201 + 147 + 32 |
| health_chat, process_table | 69 + 23 | 81 + 0 |
| cmd_land, slowdowns, agent_loop, report_days, cmd_status | 28 + 10 + 6 + 33 + 0 | 31 + 0 + 7 + 0 + 11 |
| **Total** | **443** | **579** |
