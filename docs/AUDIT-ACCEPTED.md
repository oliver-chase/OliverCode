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
Accepted: one-caller scripts/lib/placement_gate.py - scratch_violation sits beside violation and repo_create_violation, the library half of its guard, tested on its own
Accepted: one-caller skills/audit/scripts/fleet_check.py - run_validation, title_case, names_the_repo, voice_configured, voice_findings and board_drift are named steps of one fleet check, kept apart so no function grows past reading
Accepted: one-caller skills/audit/scripts/portability.py - identities, has_setup_section, needs_setup, setup_finding and staged_scan are named steps of one portability scan, kept apart so no function grows past reading
Accepted: one-caller skills/audit/scripts/cut_measure.py - module_rows and similar_rows are named steps of cut_measure's main, each with its own docstring and a direct test in test_cut_measure.py, kept apart so main reads as a list of rows
Accepted: one-caller scripts/lib/slowdowns.py:74 - figure_series is the run-log comparison that bug_speed's slowdowns reads, moved whole from cmd_status with its rows (#2439)
Accepted: one-caller scripts/lib/slowdowns.py:130 - task_series is the scheduled-task comparison that bug_speed's task_slowdowns reads, moved whole from cmd_status (#2439)
Accepted: one-caller scripts/lib/bug_speed.py:58 - validation_budget is the one budget every reader calls; it had one caller, slow_validation, before the split too, and the split changed its file (#2432)
Accepted: oversized scripts/lib/health_checks.py:1 - extends health_checks with the errorEpic check; each check is a named step of the health command with its own docstring, kept in one module (#2570)
Accepted: one-caller scripts/lib/health_checks.py:302 - _check_error_epic is a named step of command_health, with its own docstring, kept apart so command_health does not grow past reading (#2570)

## The cmd_drain split (#2434)

These rows were already at HEAD in scripts/lib/cmd_drain.py and tests/test_drain.py. The split moved them to new files, so the gate reads them as new.
Accepted: oversized scripts/lib/drain_io.py:1 - Io alone is about 720 lines and stays whole; splitting Io is a story of its own
Accepted: unpassed-param scripts/lib/drain_story.py:151 - cmd_drain passes queue through pool.submit(work_story, io, issue, state, enqueue), which the sweep does not follow
Accepted: one-caller scripts/lib/drain_story.py:199 - policy_stopped is a named step of _work_story with its own docstring
Accepted: one-caller scripts/lib/health_standards.py - _tests_gap and _branches_gap are named steps of file_gaps, each with its own docstring, kept apart so file_gaps does not grow past reading
Accepted: no-assert tests/test_drain_io.py:806 - it asserts through left_as_it_was, which the sweep does not follow
Accepted: no-assert tests/test_drain_io.py:820 - it asserts through left_as_it_was, which the sweep does not follow
Accepted: no-assert tests/test_drain_io.py:827 - it asserts through conflicts, which the sweep does not follow
Accepted: one-caller scripts/lib/intake.py:353 - covering_base is a named step of fix_story, kept apart so fix_story does not grow past reading (#2432)
Accepted: one-caller scripts/lib/intake.py:360 - file_base_story is a named step of fix_story, kept apart so fix_story does not grow past reading (#2432)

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
Accepted: one-caller scripts/lib/health_checks.py:313 - _canary_landing is the canary moved out of _check_install_settings, which the function limit would otherwise refuse
Accepted: one-caller scripts/lib/health_topology.py:297 - _check_maintainer is the Maintainer section of the health run, kept apart so it reads one canary result
Accepted: unpassed-param scripts/lib/cmd_install.py:621 - the launcher scripts/olivercode passes maintainer from install --maintainer, and the sweep reads no file without a .py extension

Accepted: one-caller scripts/lib/cli.py:146 - take_value has a second caller in scripts/olivercode, a launcher the sweep does not read; this story only re-wrapped the drain row above it (#2610)

Accepted: one-caller scripts/lib/agent_loop.py:179 - _tune is the step that grows or drops the validation level, kept out of turn so its clock and load are tested without a held lock (#2581)
Accepted: one-caller scripts/lib/health_checks.py:346 - _advise_validation_turns is the validation-limit advice, kept out of _check_health_settings so its run log, load and GitHub readings are tested on their own (#2581)
Accepted: one-caller scripts/lib/repo_name_guard.py - _open_rows, scrub_issues and _scrub_command are named steps of the --scrub-issues command, kept apart so main stays under the 40-line limit the gate enforces
Accepted: one-caller skills/backlog/scripts/check_story_format.py - name_problems is a named step of main, kept apart so main stays under the 40-line limit the gate enforces
Accepted: one-caller skills/backlog/scripts/log_action.py - name_refusal, config_repo, check_args and post_and_confirm are named steps of main, kept apart so main stays under the 40-line limit the gate enforces
