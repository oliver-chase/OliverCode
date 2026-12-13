# System map

Written by each whole-repo audit from the readers' job rows (`skills/audit/references/system.md`, "The system map"). One row per job, with every file that does it.

| Job | What it does | Places | Guarded by |
|---|---|---|---|
| Secret scanning | Stops a secret at commit and push and redacts it in reports | core/hooks/secret-patterns.sh, core/hooks/gates/secrets.sh, core/hooks/pre-push.sh, scripts/qa/probe-secret-gate.sh, skills/audit/scripts/portability.py, scripts/lib/cmd_owner.py, scripts/lib/cmd_status.py | tests/test_gate_secrets.py, tests/test_precommit_gates.py, tests/test_owner_queue.py |
| Personal data and owner names | Keeps owner identifiers, addresses and other repos' names out of commits | core/hooks/gates/pii.sh, core/hooks/gates/owner-identifiers.sh, core/hooks/pii-rows.sh, scripts/qa/leak_scan.py, scripts/lib/repo_name_guard.py, scripts/lib/engine_only.py, scripts/lib/fleet_name_check.py, skills/audit/scripts/portability.py | tests/test_owner_identifiers.py, tests/test_leak_scan.py, tests/test_repo_name_guard.py, tests/test_engine_only.py, tests/test_fleet_name_check.py |
| Commit message check | Requires a story reference, a standard co-author line and the voice | core/hooks/gates/commit-msg.sh, scripts/lib/cmd_commit_check.py, scripts/build-hooks.py | tests/test_commit_msg.py |
| Hook assembly and deployment | Builds each hook from its sources and keeps every repo's copy current | scripts/build-hooks.py, core/hooks, scripts/lib/repo_gates.py, scripts/lib/cmd_fleet.py, scripts/lib/backlog_setup.py, scripts/lib/repo_repair.py, scripts/lib/health_standards.py | tests/test_build_hooks.py, tests/test_launcher_sync_hooks.py, tests/test_hook_install_health.py, tests/test_repo_hooks_path.py |
| Push and branch protection | Refuses unsafe, forced or unvalidated pushes and destructive resets | core/hooks/pre-push.sh, scripts/lib/policy.py, scripts/hooks/policy_guard.py, scripts/hooks/reset_guard.py, scripts/lib/validated.py | tests/test_pre_push.py, tests/test_validated_push.py, tests/test_reset_guard.py, tests/test_policy.py |
| Shell command reading | Splits a command line into words and targets for every guard | scripts/lib/policy.py, scripts/lib/main_checkout.py, scripts/lib/placement_gate.py, scripts/hooks/commit_guard.py, scripts/hooks/gh_guard.py, scripts/hooks/gh_watch.py, scripts/hooks/watch_guard.py, scripts/hooks/memory_guard.py, scripts/hooks/placement_guard.py | tests/test_policy.py, tests/test_commit_guard.py, tests/test_watch_guard.py, tests/test_memory_guard.py, tests/test_pretool_guard.py |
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
