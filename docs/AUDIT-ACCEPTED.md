# Accepted audit rows

Audit findings the owner reviewed and kept, each with its reason. `skills/audit/scripts/done_check.py` reads the `Accepted:` lines and skips those rows.

Accepted: personal-email 2-addresses - pushed history cannot be rewritten
Accepted: history-secret 1-commits - the one commit is a made-up test fixture for redaction (skills/diagnosing-bugs/scripts/test_hitl_loop.py), never a credential; nothing to revoke, history not rewritten (#1399)

## Runner feature sizes (#1843)

Owner answer, 1 December: keep all four features (usage report, heads down runs, rewrite of stopped stories, bug intake). Reason: the owner uses heads down runs and wants speed and cost comparisons, and the other two keep drains moving and turn failures into stories without the owner. No removal stories filed.
Accepted: oversized skills/audit/scripts/findings.py:1 - kept as one ledger module; splitting it is out of scope
Accepted: oversized skills/audit/scripts/sweep.py:1 - one sweep whose kinds share one pass over the tracked files; splitting it is a story of its own
Accepted: one-caller skills/audit/scripts/sweep.py - _can_fail, test_rows, _sites, _passes, call_rows, head_rows, moved_from and near_copies are named steps of one sweep and its gate, kept apart so no function grows past reading
Accepted: one-caller skills/audit/scripts/sweep_rows.py - _helpers, _calls_helper, call_shape_rows, config_rows and weak_test_rows are named steps of one rows call, kept apart so no function grows past reading
Accepted: one-caller scripts/lib/repo_checks.py - _added_lines, _py_spans, _braced_spans and _style_rows are named steps of staged_style, kept apart so no function grows past the 40-line limit the gate enforces
Accepted: one-caller scripts/lib/quality_checks.py - hardcoded_main is the quality gate's one source pattern check, kept in its own module because health_standards.py is at its line limit (#2604)
Accepted: one-caller skills/audit/scripts/org_names.py - company_names and added_lines are the org-name steps of portability.py, kept in their own module because portability.py is at its line limit (#2806)
Accepted: one-caller scripts/lib/placement_gate.py - scratch_violation sits beside violation and repo_create_violation, the library half of its guard, tested on its own
Accepted: one-caller skills/audit/scripts/fleet_check.py - run_validation, title_case, names_the_repo, voice_configured, voice_findings and board_drift are named steps of one fleet check, kept apart so no function grows past reading
Accepted: one-caller skills/audit/scripts/portability.py - identities, has_setup_section, needs_setup, setup_finding and staged_scan are named steps of one portability scan, kept apart so no function grows past reading
Accepted: one-caller skills/audit/scripts/cut_measure.py - module_rows and similar_rows are named steps of cut_measure's main, each with its own docstring and a direct test in test_cut_measure.py, kept apart so main reads as a list of rows
Accepted: one-caller scripts/lib/bug_speed.py:58 - validation_budget is the one budget every reader calls; it had one caller, slow_validation, before the split too, and the split changed its file (#2432)
Accepted: oversized scripts/lib/health_checks.py:1 - extends health_checks with the errorEpic check; each check is a named step of the health command with its own docstring, kept in one module (#2570)
Accepted: oversized scripts/lib/intake.py:1 - blocker_edit sits beside BLOCKED_BY and named_blockers, so the Blocked by line is read and edited in one module; splitting intake is a story of its own
Accepted: one-caller scripts/lib/settle_stopped.py - fix_removes and judge_story are named steps of settle, kept apart so settle stays under the 80-line cap the style gate enforces

## The cmd_drain split (#2434)

These rows were already at HEAD in scripts/lib/cmd_drain.py and tests/test_drain.py. The split moved them to new files, so the gate reads them as new.
Accepted: oversized scripts/lib/drain_io.py:1 - Io alone is about 720 lines and stays whole; splitting Io is a story of its own
Accepted: one-caller scripts/lib/health_standards.py - _tests_gap and _branches_gap are named steps of file_gaps, each with its own docstring, kept apart so file_gaps does not grow past reading
Accepted: one-caller scripts/lib/intake.py - covering_base is a named step of fix_story, kept apart so fix_story does not grow past reading; kept by file, not line, since fix_story moved to drain_io.py and the line moved under it (#2432)
Accepted: one-caller scripts/lib/intake.py - file_base_story is a named step of fix_story, kept apart so fix_story does not grow past reading; kept by file, not line, since fix_story moved to drain_io.py and the line moved under it (#2432)

## Claim management split (#2674)

Accepted: one-caller scripts/lib/cmd_dispatch.py - clear_claim, read_claim and write_claim are three named steps of claim management; split from _local_claim to separate concerns and fix F43

## Renamed session_reap to process_table (#2661)

These one-caller functions are helper steps kept separate to keep track_agents and _helpers_running readable, and to keep track_agents under the 40-line function limit.
Accepted: one-caller scripts/lib/process_table.py:29 - _when is a helper of track_agents, kept separate to keep track_agents readable
Accepted: one-caller scripts/lib/process_table.py:36 - track_agents is a helper of _helpers_running in pretool_guard.py, kept separate to keep both functions readable

## The 8 Dec pre-promotion audit (#2455, #2499)

Accepted: one-caller skills/audit/scripts/check_report.py - sections and why_problems are named steps of one report check, kept apart so check does not grow past reading
Accepted: one-caller skills/audit/scripts/check_skill_structure.py - the trigger, reference and baseline steps are named steps of one structure scan, kept apart so main reads as a list
Accepted: one-caller skills/audit/scripts/skill_weight.py - print_route_report and print_weight_table are the report printers check_skill_structure.py calls, kept beside the weight pass they print
Accepted: one-caller skills/audit/scripts/audit_ledger.py - run_lines is the line-count step of write_ledger, kept apart so write_ledger reads as the ledger's steps
Accepted: one-caller skills/audit/scripts/findings.py - _join and _absorb are the merge steps of cross, report_full is the report half of main, kept apart so no function grows past reading

## The update move (#2469)

These rows are command_update and its steps as they moved from cmd_fleet.py to update_state.py. The story keeps their signatures and bodies, and the gate reads them as new at the new file.
Accepted: unpassed-param scripts/lib/update_state.py:147 - command_update oc_root is the root the tests pass to point at a scratch checkout; the same parameter was rejected at cmd_fleet.py (docs/AUDITED.txt, rejected 10ce762)
Accepted: one-caller scripts/lib/update_state.py:58 - move_to_stable is the stable-tag step of _update, kept apart so _update reads as a list of steps
Accepted: one-caller scripts/lib/update_state.py:183 - _update is the step list command_update wraps, kept apart so each step names itself in at[0] and command_update writes one run row

Accepted: oversized scripts/lib/land_gate.py:1 - the weakening gate moved whole out of cmd_land.py, which was already over the limit; splitting the gate is a story of its own (#2476)
Accepted: one-caller scripts/lib/health_topology.py:297 - _check_maintainer is the Maintainer section of the health run, kept apart so it reads one canary result
Accepted: unpassed-param scripts/lib/cmd_install.py:621 - the launcher scripts/olivercode passes maintainer from install --maintainer, and the sweep reads no file without a .py extension

Accepted: one-caller scripts/lib/health_checks.py:346 - _advise_validation_turns is the validation-limit advice, kept out of _check_health_settings so its run log, load and GitHub readings are tested on their own (#2581)
Accepted: one-caller scripts/lib/repo_name_guard.py - _open_rows, scrub_issues and _scrub_command are named steps of the --scrub-issues command, kept apart so main stays under the 40-line limit the gate enforces
Accepted: one-caller skills/backlog/scripts/check_story_format.py - name_problems is a named step of main, kept apart so main stays under the 40-line limit the gate enforces
Accepted: one-caller skills/backlog/scripts/log_action.py - name_refusal, config_repo, check_args and post_and_confirm are named steps of main, kept apart so main stays under the 40-line limit the gate enforces
Accepted: one-caller scripts/hooks/commit_guard.py - _wrapped, _git_prefix, _hookspath_changed, _alias_commits, _verb_entry and _segments_and_heredocs are named steps of _commits, kept apart so _commits stays under the 40-line limit the gate enforces (#2667)
Accepted: one-caller scripts/hooks/gh_guard.py - _lex_parts, _unwrap_step and _unwrapped_interpreter are named steps of _steps, kept apart so _steps stays under the 40-line limit the gate enforces (#2667)
Accepted: one-caller skills/backlog/scripts/complete_story.py - log_landed_builder, epic_refusal, failed_run, resolve_story, story_refusal and close_story are named steps of main's close, kept apart so no function grows past the 40-line limit the gate enforces (#2695)
Accepted: one-caller scripts/lib/settle_groom.py - groom_move, groom_block, groom_unblock and groom_duplicate are called by apply_ops, due by pending and remember by groom, named steps of groom, which was 76 lines and must stay under the 40-line limit the gate enforces (#2659)
Accepted: one-caller scripts/lib/settle_groom.py - apply_ops is the operations step of groom, and pending is its gate and state step, kept apart so groom stays under the 40-line limit the gate enforces (#2659)
Accepted: one-caller scripts/lib/drain_story.py - policy_stopped, _precheck, _audit_note, _rounds, _no_restart, _outcome, _met, _unproven, _held, _refused, _limited, _done and _unlanded are named steps of _work_story, kept apart so no function grows past the 40-line limit the gate enforces (#2677)
Accepted: oversized scripts/lib/drain_story.py:1 - one story's build, land and close; the helpers of the _work_story split stay with it, since that story adds no file, and splitting the module is a story of its own (#2677)
Accepted: one-caller scripts/lib/cmd_repo.py - _report_rules, _sort_skills, _make_dirs, _hook_losses, _drop_unwanted, _stamp_entry, _stamp_templates, _stamp_policy and _summary are named steps of _report_claude_dir and command_bootstrap, kept apart so each stays under the 40-line limit the gate enforces (#2675)
Accepted: one-caller scripts/lib/repo_gates.py - shipped_hook is the history read behind _hook_losses in cmd_repo.py, kept here because it reads git history and runs only in adopt and maintenance, not in the hook (#2675)

## The audit asks how many readers to run (#2753)

Accepted: one-caller scripts/lib/local_config.py - audit_reader_limit is a configuration getter for the audit reader limit, kept with other configuration getters like max_helpers and max_builders in local_config (#2753)

## Test file lengths (#2722)
Accepted: oversized tests/test_drain_io.py:1 - the story's Fit adds no file, and a split would make the commit gate read its moved lines as new, over the width and story-number rules (#2722)
Accepted: oversized tests/test_gh_budget.py:1 - the same: one isolated base serves its budget, hook and replay tests, and a split adds files (#2722)
Accepted: one-caller scripts/lib/limits.py - size_refusal is the size rule, kept beside net_lines and the ceiling it guards.
Accepted: one-caller scripts/hooks/status_hint.py - uptime holds the platform read apart so _restart_note stays within the 40-line limit and a test can see it is skipped (#2655)

## Split findings.py (#2708)

Accepted: one-caller skills/audit/scripts/findings_report.py - _owner_held, _findings_lines_full, _board_and_coverage, _git_commit and _record_data are named steps of brief, report_full and _save_record, moved whole from findings.py so each file stays under 400 lines
Accepted: one-caller skills/audit/scripts/findings_stories.py - _near, _epic_for, _file, _preflight, _check, _batch and _extract_files_from_text are named steps of filing, moved whole from findings.py so each file stays under 400 lines
Accepted: one-caller scripts/lib/agent_loop.py - build_attempt and after_pass are named steps of run_loop, kept apart so run_loop stays under the 80-line cap the gate enforces (#2770)
Accepted: one-caller scripts/lib/placement.py - _remove_closed is the removal half of sweep, kept apart so sweep stays under the 80-line cap the gate enforces (#2783)

## Heads down start joins the live run (#2763)

Accepted: one-caller scripts/lib/cmd_headsdown.py - _add_to_live is the step that adds new repos to a live run, kept apart so start stays under the 40-line limit the gate enforces (#2763)

## Drain hand-off (#2796)

Accepted: one-caller scripts/lib/run_lock.py - hand_off writes the run lock record, which only run_lock does, beside acquire, beat and release
Accepted: one-caller scripts/lib/maintain.py - check_temporary is one step of the list _run calls, like each other check_ step, and merging it into _run would pass the 40-line limit the gate enforces
Accepted: one-caller scripts/lib/validated.py - the story puts only_drain_landings in validated.py, beside the pass record it reads, apart from its one caller in drain_io.py
Accepted: oversized scripts/lib/smoke_runner.py:1 - olivercode sync-hooks copies this one stdlib-only file into other repos, so the slot pool cannot move to a second module (#2817)
Accepted: similar scripts/lib/smoke_runner.py - busy_cores reads the load and repo_checks._lines counts newlines; they share only a try/except shape (#2817)

## Stash step (#2785)

Accepted: one-caller scripts/lib/maintain.py - check_stashes is one maintain step beside check_branches and check_icloud, each called only by _run
Accepted: one-caller scripts/lib/bug_speed.py - _fall keeps command_drain inside the length the gate enforces and its figures beside the other speed code (#2815)
Accepted: one-caller scripts/lib/bug_speed.py - pace_said keeps command_drain inside the length the gate enforces and its figures beside the other speed code (#2815)
Accepted: one-caller scripts/lib/bug_speed.py - run_pace keeps command_drain inside the length the gate enforces and its figures beside the other speed code (#2815)

## Land leftovers (#2777)

Accepted: one-caller scripts/lib/storage.py - _old_land_log is the sweep rule for land logs, passed to sweep by name, and the leftover rule reuses it with its own name form
Accepted: one-caller scripts/lib/maintain_state.py - _summarize_backups is one named step of check_state, which is already long

## Speed report (#2765)

Accepted: one-caller scripts/lib/cmd_speed.py - each function is one named part of the report, and one function holding all of them would pass the length limit many times over

## Split the seven long functions (#2671)

Accepted: one-caller scripts/hooks/status_hint.py - _thread_note and _restart_note are named steps of main, kept apart so main stays under the 40-line limit the gate enforces (#2671)
Accepted: one-caller scripts/lib/agent_loop.py - _reader_call is a step of review, kept apart so it stays under the 40-line limit the gate enforces (#2671)
Accepted: one-caller scripts/lib/backlog_setup.py - the _run_setup and error_epic_step stages and the helpers those stages call are named steps of setup, kept apart so each stays under the 40-line limit the gate enforces (#2671)
Accepted: one-caller scripts/lib/bug_intake.py - the stages split from bugs and report_slowdown are named steps of one intake run, kept apart so each stays under the 40-line limit the gate enforces (#2671)
Accepted: oversized scripts/lib/bug_intake.py:1 - one intake run; the stages of the bugs split stay with it, since that story adds no file, and splitting the module is a story of its own (#2671)
Accepted: one-caller skills/audit/scripts/change_check.py:21 - the test calls change_rows directly
Accepted: one-caller skills/audit/scripts/change_check.py:49 - split out to keep change_rows short
