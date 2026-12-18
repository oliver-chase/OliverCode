# System map

Written by each whole-repo audit from the readers' job rows (`skills/audit/references/system.md`, "The system map"). One row per job, with every file that does it.

| Job | What it does | Places | Guarded by |
|---|---|---|---|
| Secret scanning | Stops a secret at commit and push and redacts it in reports | core/hooks/secret-patterns.sh, core/hooks/gates/secrets.sh, core/hooks/pre-push.sh, scripts/qa/probe-secret-gate.sh, skills/audit/scripts/portability.py, scripts/lib/owner_queue.py, scripts/lib/cmd_status.py | tests/test_gate_secrets.py, tests/test_precommit_gates.py, tests/test_owner_queue.py |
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
| Model and review routing | Picks the model and review depth by size, priority and files | scripts/lib/agent_loop.py, scripts/lib/intake.py | tests/test_agent_loop.py |
| Builder brief | Builds the builder's instructions from the story, comments and excerpts, and opens with the earlier stops of a story that stopped without progress and asks for other ways to meet its scenarios | scripts/lib/brief.py, scripts/lib/claims.py | tests/test_brief.py |
| Drain and heads down | Picks, batches, restarts and closes stories unattended, retrying a stalled story rather than parking it, landing a commit that meets the rest and filing its one blocked part for the owner | scripts/lib/cmd_drain.py, scripts/lib/cmd_headsdown.py, scripts/lib/drain_story.py, scripts/lib/drain_io.py, scripts/lib/run_lock.py, scripts/lib/settle_stopped.py, scripts/lib/settle_groom.py, scripts/lib/spend_record.py, scripts/lib/cmd_status.py | tests/test_drain.py, tests/test_drain_io.py, tests/test_drain_story.py, tests/test_headsdown.py, tests/test_settle_stopped.py, tests/test_run_lock.py |
| Claims | Holds a story for one session | scripts/lib/claims.py, scripts/lib/story_state.py, scripts/lib/cmd_drain.py, skills/backlog/scripts/log_action.py, scripts/lib/drain_io.py | tests/test_claims.py, tests/test_brief.py |
| Landing and promote | Squashes, validates, pushes and releases a change | scripts/lib/cmd_land.py, scripts/lib/drain_io.py, scripts/lib/land_gate.py | tests/test_land.py |
| Worktrees and placement | Opens story and throwaway worktrees in their folders and cleans them up | scripts/lib/cmd_land.py, scripts/lib/land_steps.py, scripts/lib/drain_io.py, scripts/lib/settle_stopped.py, scripts/lib/cmd_repo.py, scripts/lib/placement.py, scripts/lib/placement_gate.py, scripts/lib/gitfiles.py, scripts/lib/storage.py | tests/test_land.py, tests/test_placement.py, tests/test_remote_branches.py |
| Validation | Runs the repo's checks in parallel, picks local tests and limits turns | scripts/validate.sh, scripts/lib/validate_gates.py, scripts/lib/smoke_runner.py, scripts/run-tests.sh, scripts/lib/validated.py, scripts/lib/repo_checks.py, scripts/lib/layer_check.py, scripts/lib/quality_checks.py, scripts/lib/agent_loop.py | tests/test_validate_gates.py, tests/test_validate_checks.py, tests/test_layer_check.py, tests/test_run_tests_snapshot.py, tests/test_smoke_gate_runs_skill_tests.py |
| Load, spend and usage limits | Holds builders for load, memory, disk, dollars and rate limits | scripts/lib/agent_loop.py, scripts/lib/drain_io.py, scripts/lib/cmd_headsdown.py, scripts/lib/cmd_drain.py, scripts/lib/health_machine.py, scripts/lib/storage.py, scripts/lib/gh_budget.py | tests/test_agent_loop.py, tests/test_drain.py, tests/test_gh_budget.py |
| GitHub budget and write queue | Caps calls and writes, logs cost and replays held writes | scripts/lib/gh_budget.py, scripts/lib/gh_cost.py, scripts/lib/cmd_ghreplay.py, scripts/lib/policy.py, scripts/hooks/gh_guard.py, scripts/hooks/gh_watch.py, skills/backlog/scripts/batch_project.py, scripts/lib/cmd_repo.py | tests/test_gh_budget.py, tests/test_claims.py |
| Story intake and reading | Sizes, ranks, fits and files stories and reads open ones | scripts/lib/intake.py, scripts/lib/open_issues.py, scripts/lib/drain_io.py, scripts/lib/bug_intake.py | tests/test_intake.py, tests/test_open_issues.py |
| Story format and filing | Checks story and epic text before it is filed | skills/backlog/scripts/check_story_format.py, skills/backlog/references/story-template.md, scripts/lib/intake.py, scripts/lib/bug_intake.py, scripts/lib/cmd_land.py, skills/audit/scripts/findings.py | tests/test_intake.py, skills/backlog/scripts/test_story_format.py, skills/audit/scripts/test_findings.py |
| Close and done means live | Closes a story only when the change is committed and running, and reads back a closed story's Measure once its window passes | skills/backlog/scripts/complete_story.py, skills/backlog/scripts/live_check.py, scripts/lib/drain_io.py, scripts/lib/maintain.py | skills/backlog/scripts/test_complete_story.py, skills/backlog/scripts/test_live_check.py |
| Board setup and hygiene | Creates the Project, caches reads and reports drift and gaps | scripts/lib/backlog_setup.py, scripts/lib/board_api.py, scripts/lib/board_mirror.py, skills/backlog/scripts/batch_project.py, skills/backlog/scripts/board_rest.py, skills/backlog/scripts/check_board_hygiene.py, skills/backlog/scripts/board_grooming.py, skills/backlog/scripts/check_kanban_baseline.py, shared/kanban-baseline.json | tests/test_backlog_setup.py, tests/test_board_mirror.py, skills/backlog/scripts/test_batch_project.py, skills/backlog/scripts/test_board_hygiene.py, skills/backlog/scripts/test_board_rest.py, skills/backlog/scripts/test_kanban_baseline.py |
| Who may write and be heard | Writes only with push access and ignores outsiders | skills/backlog/scripts/log_action.py, scripts/lib/outsiders.py, scripts/lib/maintain.py, scripts/lib/backlog_setup.py | tests/test_outsiders.py, skills/backlog/scripts/test_log_action.py |
| Owner queue | Holds decisions for the owner and closes answered ones | scripts/lib/owner_queue.py, scripts/lib/cmd_owner.py, scripts/lib/maintain.py, scripts/lib/settle_stopped.py, scripts/lib/cmd_headsdown.py, scripts/lib/bug_intake.py | tests/test_owner_queue.py |
| Bugs and slowdowns | Files bugs as stories, and holds the validation limit and the drain's pace | scripts/lib/bug_intake.py, scripts/lib/slowdowns.py, scripts/lib/intake.py | tests/test_intake.py |
| Status and reports | Shows progress, speed and token cost | scripts/lib/cmd_status.py, scripts/lib/figures.py, scripts/lib/report_days.py, scripts/lib/usage_sessions.py, core/mods/status-band/hooks/register.tsx | tests/test_status.py, core/mods/status-band/register.test.tsx |
| Health | Checks the machine, repos, chat setup, voice copies and context size | scripts/lib/cmd_health.py, scripts/lib/health_checks.py, scripts/lib/health_chat.py, scripts/lib/health_machine.py, scripts/lib/health_standards.py, scripts/lib/health_topology.py, scripts/lib/context_budget.py | tests/test_health_checks.py, tests/test_context_budget.py, tests/test_voice_copies.py |
| Daily maintenance and upkeep | Fixes machine and repo state, syncs checkouts and trims logs | scripts/lib/maintain.py, scripts/lib/maintain_state.py, scripts/lib/repo_repair.py, scripts/lib/main_checkout.py, scripts/lib/hygiene.py, scripts/lib/storage.py, scripts/lib/failure_log.py, core/hooks/failure-log.sh, scripts/lib/schedules.py | tests/test_maintain.py, tests/test_maintain_report.py, tests/test_maintain_synced.py, tests/test_main_checkout.py, tests/test_hygiene.py, tests/test_storage.py, tests/test_failure_log.py, tests/test_schedules.py |
| Install, update and settings | Installs, updates and removes the launcher, hooks, jobs and settings | scripts/olivercode, scripts/lib/cmd_install.py, scripts/lib/claude_settings.py, scripts/lib/launchd.py, scripts/lib/launcher.py, scripts/lib/update_state.py, scripts/lib/local_config.py, scripts/lib/cmd_gap.py, core/agents/audit-reader.md, scripts/qa/rehearse-install.sh, scripts/qa/rehearse-upgrade.sh | tests/test_install.py, tests/test_claude_settings.py, tests/test_launchd_path.py, tests/test_update.py, tests/test_local_config.py, tests/test_clean_clone_install.py, tests/test_gap.py |
| Command table and guide | Names each command and walks a new user through them | scripts/lib/cli.py, scripts/lib/cmd_guide.py, scripts/olivercode | tests/test_guide.py, tests/test_launcher_commands.py |
| Setup and onboarding | Takes a new user to a first landed story | docs/SETUP.md, README.md, skills/olivercode-adoption, skills/skill-creation, skills/plan | tests/test_skill_links.py, tests/test_skills_catalog.py |
| Bootstrap and adopted repos | Stamps a repo's standard files, validation and docs check | shared/project-bootstrap-manifest.json, core/templates, scripts/olivercode | tests/test_bootstrap_output.py, tests/test_docs_accuracy.py |
| Rules and documents | Holds the agent rules, voice, design, gates and reference | CLAUDE.md, docs/RULES.md, docs/CONTRACT.md, docs/REFERENCE.md, docs/GATES.md, docs/VOICE.md, scripts/lib/reference_check.py, scripts/lib/rename_check.py | tests/test_docs_accuracy.py, tests/test_reference_check.py, tests/test_rename_check.py |
| Audit | Reads a target, verifies findings, files jobs and checks done | skills/audit | skills/audit/scripts/test_audit.py, skills/audit/scripts/test_audit_ledger.py, skills/audit/scripts/test_change_check.py, skills/audit/scripts/test_check_skill_structure.py, skills/audit/scripts/test_cut_measure.py, skills/audit/scripts/test_done_check.py, skills/audit/scripts/test_findings.py, skills/audit/scripts/test_fleet.py, skills/audit/scripts/test_fleet_check.py, skills/audit/scripts/test_load_guard.py, skills/audit/scripts/test_overlap.py, skills/audit/scripts/test_portability.py, skills/audit/scripts/test_sweep.py |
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
| Drain and heads down | Works open stories in priority order unattended, retrying a stalled story with a brief that asks for other ways rather than parking it. Say "heads down" or run `olivercode drain REPO` |
| Builder and reader | A fresh session builds each story and a second reads the diff before it lands. Runs inside a drain |
| Landing | Validates, squashes and pushes a change, then closes its story. `olivercode land` |
| Commit and tool guards | Refuse secrets, personal data, unsafe commands and pushes. Always on once `olivercode install` has run |
| Health and maintenance | Checks the machine and each adopted repo and repairs setup gaps. `olivercode health`, `olivercode maintain --fix` |
| Audit | Reads a repo end to end and files one rewrite for each scattered job. Ask for an audit by name |
| Status | Shows what is building, what landed, what needs you and the spend. Say "where are we" or run `olivercode where` |
| Last used | Records each command and skill's last use date and count on this computer only, and names what was never used. `olivercode report` |
| Setup | Installs OliverCode and adopts a repo. `olivercode install`, `olivercode bootstrap REPO` |

## Saved state

The module `saved_state.py` in the basics layer holds the registry of saved files (`FILES`), and the calls `read`, `write` and `append`, built on the lock and the temp-file write in `failure_log`. A name not in `FILES` is refused.

| File | Form | Writers | Readers | Limit | Loses work |
|---|---|---|---|---|---|
| `audits/OWNER__REPO/AUDIT-FINDINGS.json`, `runs/` | object, folder | `findings.save` (write through the lock and the temp file), `findings` records | `findings`, `audit_ledger`, `done_check` | `runs/` 30 days | Yes |
| `used.json` | object | `saved_state.mark_used` (from the launcher, the tool guard and the prompt hook) | `report_days.used_lines` (`olivercode report`) | one entry per command and skill, names, dates and counts only | No |
| `audits/sessions/*.json` | folder | `audit` | `audit` | 30 days | No |

## The product and architecture read

Stage 0 of epic #3363. Each row is a file, function or test that a later stage (#3365 to #3371) changes, read from the code on 2026-12-16. The sorter is a script rule with no model, so it adds code and loads nothing at start. A stage story that finds a row wrong is rewritten before it moves to Ready.

| Part | File::function or test | Today | Change |
|---|---|---|---|
| Sorter | scripts/lib/intake.py::size_of, priority_of | Size from the fields line, else body length; priority from the line, label or words | Add one script rule beside them that sorts an ask by its size and kind and names the read it earns. No model call |
| Sorter | scripts/lib/agent_loop.py::route, review_mode, reader_for | Model and review lane by size, label, risky path and rewrite | Read the sorter's answer for the size of read; model choice stays here |
| Sorter | scripts/lib/intake.py::models | Names builder, reader and the rule | Name the read the sorter chose in the same tuple, so brief and status print one reason |
| Facts gather | scripts/lib/brief.py::file_excerpts, map_rows, modules, _callers, _referencing_tests | Excerpts, callers, tests, the source of each named Python test and map rows for the Files area, at most EXCERPT_CHARS and MAP_ROWS | Reuse as the one gather, and add the job rows and open stories that touch the ask. Extend, no second gatherer |
| Facts gather | scripts/lib/intake.py::fit, related_to, missing | Related line, missing paths, map rows and modules at filing | Hand its output to the same gather, so filing and the brief read one set of facts |
| Facts gather | docs/SYSTEM-MAP.md | Job rows, features, saved state | This section holds the read's own rows. No other file holds them |
| Charters | core/agents/audit-reader.md | The one read-only agent: Read, Grep, Glob | Add one charter file beside it for each role, same shape and tools. Loads only when spawned |
| Charters | scripts/lib/agent_loop.py::READER_SYSTEM, READER_TOOLS | The fresh reader's system text and tools | Take the product and architecture roles' text from the charter files. One home each |
| Brief | scripts/lib/brief.py::headless_brief | Story, extras, rules, model line | Open with the read's answer, between the story and the rules, and state the cap |
| Brief | scripts/lib/brief.py::stops_block, check_rule | Earlier stops; test rule | None |
| Brief | tests/test_brief.py | Brief text and rows | Edit the brief test to assert the read's answer is in it |
| Check | skills/backlog/scripts/check_story_format.py::check_body, plan_problems, home_problems | Layout, Change lines, Tests, Home. Reads no measure and no goal | Add one problem when a story names no measure of its outcome. Same `(part, fix)` form |
| Check | skills/backlog/scripts/complete_story.py::story_refusal | Refuses on commits, live check, sub-issues | Refuse a close whose measure was not run. Reuse the check's reader of the measure |
| Check | skills/backlog/references/story-template.md | `so that` outcome, no measure field | Add the measure line to the format and both worked examples |
| Check | skills/backlog/scripts/test_story_format.py, test_complete_story.py | Format and close refusals | Edit: one row for each new refusal. These two refusals stop a story filed or closed with no measure |
| Readback | scripts/lib/agent_loop.py::review, REVIEW_BRIEF, PLAN_BRIEF, REREAD_BRIEF | A fresh reader checks diff and test output, and a large story's plan | Add the read's answer to the reader's brief, so the reader checks the diff against it |
| Readback | scripts/lib/standard.py::text('read'), rules_section | The reader's standard | Add one line: the diff meets the read's answer |
| Readback | tests/test_agent_loop.py | Reader briefs and verdicts | Edit one case for the added line |
| Audit outcome | skills/audit/scripts/findings.py::report_full, _stories, _ready | The report from the ledger: stories, dropped, removed, unread | Add the outcome each story reached against its measure, in the Stories table |
| Audit outcome | skills/audit/SKILL.md, "The report" | Seven numbered parts | Name the added column; keep the parts |
| Audit outcome | skills/audit/scripts/test_findings.py | Report text and refusals | Edit one case for the column |
| Audit plan steps | skills/audit/references/plan.md | Six steps that pressure-test a plan file | Add a step that checks each plan step against the read's answer |
| Audit plan steps | skills/audit/SKILL.md, "The procedure" | Four steps, five on the whole-target route | None; the plan route's step list is `references/plan.md` |
| Plan skill | skills/plan/SKILL.md | What exists today, Options, Goal, Steps, Risks, Definition of done, Measure | Add the read's answer and the measure to the plan header; point "After approval" at the filing check |
| Plan skill | tests/test_skills_catalog.py | Skill catalog | None, unless the description changes |
| Map | docs/SYSTEM-MAP.md job rows "Story intake and reading", "Builder brief", "Fresh reader", "Story format and filing", "Audit" | Places and tests | Add each file a stage adds, in the stage's own change |

Always-loaded tokens do not change: the sorter has no model, charters load when spawned, and CLAUDE.md is untouched.

### One trial read

The ask was this stage's own story. The read took the files above whole, which is the widest read: intake, brief, agent_loop, check_story_format, complete_story, findings, the story template, the backlog, plan and audit skills, `references/plan.md`, the charter and this map.

| Measure | Result |
|---|---|
| Files read | 13 |
| Characters | 277123 |
| Tokens | about 69300, estimated as characters over 4, not read from a billing record |
| Of which agent_loop.py and findings.py | about 32600, nearly half |
| Minutes | about 3 across 9 tool calls, estimated; the sandbox clock gave no usable start time |

A read of only the named functions and map rows (the brief's own excerpt budget is `EXCERPT_CHARS` 9000 plus 12 map rows) is about 2000 tokens before the story, so the whole-file read is the ceiling and the gather is the cost to cut.

Proposed cap per size of ask, with the sizes `intake.SIZES` already names. These are proposals from one trial and stage 1 sets them from more:

| Size | Tokens | Minutes |
|---|---|---|
| XS, S | 8000 | 2 |
| M | 20000 | 5 |
| L | 40000 | 10 |
| XL | 70000 | 15 |
