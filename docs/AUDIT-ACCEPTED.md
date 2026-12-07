# Accepted audit rows

Audit findings the owner reviewed and kept, each with its reason. `skills/audit/scripts/done_check.py` reads the `Accepted:` lines and skips those rows.

Accepted: personal-email 2-addresses - pushed history cannot be rewritten
Accepted: history-secret 1-commits - the one commit is a made-up test fixture for redaction (skills/diagnosing-bugs/scripts/test_hitl_loop.py), never a credential; nothing to revoke, history not rewritten (#1399)

## Runner feature sizes (#1843)

Owner answer, 1 December: keep all four features (usage report, heads down runs, rewrite of stopped stories, bug intake). Reason: the owner uses heads down runs and wants speed and cost comparisons, and the other two keep drains moving and turn failures into stories without the owner. No removal stories filed.
Accepted: oversized skills/audit/scripts/findings.py:1 - kept as one ledger module; splitting it is out of scope
Accepted: one-caller skills/audit/scripts/sweep.py - _sites, _passes and call_rows are named steps of one sweep, kept apart so no function grows past reading
Accepted: one-caller scripts/lib/placement.py - scratch_violation sits beside violation and repo_create_violation, the library half of its guard, tested on its own
Accepted: one-caller scripts/hooks/pretool_guard.py - _request reads the transcript only when a scratch name fits, so it stays a function the guard calls lazily
