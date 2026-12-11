# Accepted audit rows

Audit findings the owner reviewed and kept, each with its reason. `skills/audit/scripts/done_check.py` reads the `Accepted:` lines and skips those rows.

Accepted: personal-email 2-addresses - pushed history cannot be rewritten
Accepted: history-secret 1-commits - the one commit is a made-up test fixture for redaction (skills/diagnosing-bugs/scripts/test_hitl_loop.py), never a credential; nothing to revoke, history not rewritten (#1399)
Accepted: unpassed-param scripts/lib/update_state.py:147 - command_update oc_root is the root the tests pass to point at a scratch checkout; the same parameter was rejected at cmd_fleet.py (docs/AUDITED.txt, rejected 10ce762)
Accepted: unpassed-param scripts/lib/cmd_install.py:621 - the launcher scripts/olivercode passes maintainer from install --maintainer, and the sweep reads no file without a .py extension
Accepted: similar scripts/lib/smoke_runner.py - busy_cores reads the load and repo_checks._lines counts newlines; they share only a try/except shape (#2817)
