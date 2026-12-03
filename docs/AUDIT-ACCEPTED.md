# Accepted audit rows

Audit findings the owner reviewed and kept, each with its reason. `skills/audit/scripts/done_check.py` reads the `Accepted:` lines and skips those rows.

Accepted: personal-email 2-addresses - pushed history cannot be rewritten
Accepted: history-secret 1-commits - the one commit is a made-up test fixture for redaction (skills/diagnosing-bugs/scripts/test_hitl_loop.py), never a credential; nothing to revoke, history not rewritten (#1399)

## Runner feature sizes (#1843)

Owner answer, 1 December: keep all four features (usage report, heads down runs, rewrite of stopped stories, bug intake). Reason: the owner uses heads down runs and wants speed and cost comparisons, and the other two keep drains moving and turn failures into stories without the owner. No removal stories filed.
Accepted: oversized skills/audit/scripts/findings.py:1 - landed on staging in #1937 at 517 lines as one ledger module; splitting it is not part of #1887
