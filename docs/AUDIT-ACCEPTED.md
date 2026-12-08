# Accepted audit rows

Audit findings the owner reviewed and kept, each with its reason. `skills/audit/scripts/done_check.py` reads the `Accepted:` lines and skips those rows.

Accepted: personal-email 2-addresses - pushed history cannot be rewritten
Accepted: history-secret 1-commits - the one commit is a made-up test fixture for redaction (skills/diagnosing-bugs/scripts/test_hitl_loop.py), never a credential; nothing to revoke, history not rewritten (#1399)

## Runner feature sizes (#1843)

Owner answer, 1 December: keep all four features (usage report, heads down runs, rewrite of stopped stories, bug intake). Reason: the owner uses heads down runs and wants speed and cost comparisons, and the other two keep drains moving and turn failures into stories without the owner. No removal stories filed.
Accepted: oversized skills/audit/scripts/findings.py:1 - kept as one ledger module; splitting it is out of scope
Accepted: one-caller skills/audit/scripts/sweep.py - _sites, _passes and call_rows are named steps of one sweep, kept apart so no function grows past reading
Accepted: one-caller scripts/lib/placement.py - scratch_violation sits beside violation and repo_create_violation, the library half of its guard, tested on its own
Accepted: one-caller skills/audit/scripts/fleet_check.py - run_validation, title_case, names_the_repo, voice_configured, voice_findings and board_drift are named steps of one fleet check, kept apart so no function grows past reading
Accepted: one-caller skills/audit/scripts/portability.py - identities, has_setup_section, needs_setup, setup_finding and staged_scan are named steps of one portability scan, kept apart so no function grows past reading
Accepted: one-caller skills/audit/scripts/cut_measure.py - module_rows and similar_rows are named steps of cut_measure's main, each with its own docstring and a direct test in test_cut_measure.py, kept apart so main reads as a list of rows
Accepted: one-caller scripts/lib/cmd_status.py:653 - figure_series is the run-log comparison that bug_speed's slowdowns reads; it had one caller, intake's slowdowns, before the split (#2432)
Accepted: one-caller scripts/lib/cmd_status.py:709 - task_series is the scheduled-task comparison that bug_speed's task_slowdowns reads; it had one caller, intake's task_slowdowns, before the split (#2432)
Accepted: one-caller scripts/lib/bug_speed.py:57 - validation_budget is the one budget every reader calls; it had one caller, slow_validation, before the split too, and the split changed its file (#2432)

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
