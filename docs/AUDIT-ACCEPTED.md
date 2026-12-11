# Accepted audit rows

Audit findings the owner reviewed and kept, each with its reason. `skills/audit/scripts/done_check.py` reads the `Accepted:` lines and skips those rows.

Accepted: personal-email 2-addresses - pushed history cannot be rewritten
Accepted: history-secret 1-commits - the one commit is a made-up test fixture for redaction (skills/diagnosing-bugs/scripts/test_hitl_loop.py), never a credential; nothing to revoke, history not rewritten (#1399)

## Runner feature sizes (#1843)

Owner answer, 1 December: keep all four features (usage report, heads down runs, rewrite of stopped stories, bug intake). Reason: the owner uses heads down runs and wants speed and cost comparisons, and the other two keep drains moving and turn failures into stories without the owner. No removal stories filed.

## The cmd_drain split (#2434)

These rows were already at HEAD in scripts/lib/cmd_drain.py and tests/test_drain.py. The split moved them to new files, so the gate reads them as new.

## Claim management split (#2674)


## Renamed session_reap to process_table (#2661)

These one-caller functions are helper steps kept separate to keep track_agents and _helpers_running readable, and to keep track_agents under the 40-line function limit.

## The 8 Dec pre-promotion audit (#2455, #2499)


## The update move (#2469)

These rows are command_update and its steps as they moved from cmd_fleet.py to update_state.py. The story keeps their signatures and bodies, and the gate reads them as new at the new file.
Accepted: unpassed-param scripts/lib/update_state.py:147 - command_update oc_root is the root the tests pass to point at a scratch checkout; the same parameter was rejected at cmd_fleet.py (docs/AUDITED.txt, rejected 10ce762)

Accepted: unpassed-param scripts/lib/cmd_install.py:621 - the launcher scripts/olivercode passes maintainer from install --maintainer, and the sweep reads no file without a .py extension


## The audit asks how many readers to run (#2753)


## Test file lengths (#2722)

## Split findings.py (#2708)


## Heads down start joins the live run (#2763)


## Drain hand-off (#2796)

Accepted: similar scripts/lib/smoke_runner.py - busy_cores reads the load and repo_checks._lines counts newlines; they share only a try/except shape (#2817)

## Stash step (#2785)


## Land leftovers (#2777)


## Speed report (#2765)


## Split the seven long functions (#2671)

