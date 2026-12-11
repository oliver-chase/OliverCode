# System map

Written by each whole-repo audit from the readers' job rows (`skills/audit/references/system.md`, "The system map"). Only rows with a changed file are rewritten, so a folder row stays until an audit maps its files by job.

| Folder | What it does | Guarded by |
|---|---|---|
| . | The entry README, the agent rules, the changelog, the ignore list and the example local settings | tests/test_local_config.py, tests/test_limits.py |
| .claude/skills | Links the adoption skill into Claude Code for sessions opened in this checkout | none |
| .githooks | The commit-msg, pre-commit and pre-push hooks that scripts/build-hooks.py assembles from core/hooks | tests/test_build_hooks.py, tests/test_precommit_gates.py, tests/test_pre_push.py |
| .github/workflows | Runs validation and the install rehearsal on pushes to main and staging | none, CI runs it |
| .olivercode | Holds this repo's permission policy | tests/test_policy.py, tests/test_hook_install_health.py |
| core/hooks | The gate and hook sources that scripts/build-hooks.py assembles into every repo's hooks | tests/test_build_hooks.py, tests/test_precommit_gates.py, tests/test_commit_msg.py, tests/test_pre_push.py |
| core/hooks/gates | One body per commit gate: secrets, PII, owner identifiers, archive files, repo-local and commit-msg | tests/test_precommit_gates.py, tests/test_gate_secrets.py, tests/test_owner_identifiers.py, tests/test_commit_msg.py |
| core/templates/deploy | The production deploy workflow template that an owner copies | tests/test_repo_hooks_path.py |
| core/templates/project | The files bootstrap writes into every adopted repo | tests/test_bootstrap_output.py, tests/test_launcher_sync_hooks.py |
| core/templates/project/.secrets | The note that keeps an adopted repo's secrets folder in place and ignored | tests/test_bootstrap_output.py |
| core/templates/project/docs | The structure contract page that adopted repos get | tests/test_owner_identifiers.py, tests/test_bootstrap_output.py |
| core/templates/project/scripts | The validation script and docs check that adopted repos get | tests/test_docs_accuracy.py, tests/test_bootstrap_output.py, tests/test_repo_hooks_path.py, tests/test_structure_contract.py |
| docs | The owner and agent documents: rules, gates, setup, contract, limits, release notes and the backlog config | tests/test_docs_accuracy.py, tests/test_limits.py |
| scripts | The olivercode launcher, the hook builder, run-tests.sh and validate.sh | tests/test_launcher_commands.py, tests/test_build_hooks.py, tests/test_validate_checks.py, tests/test_run_tests_snapshot.py |
| scripts/hooks | The Claude Code hooks that guard each tool call, commits, gh calls and early stops, and pass hand-backs to the owner | tests/test_pretool_guard.py, tests/test_early_stop_guard.py, tests/test_commit_guard.py, tests/test_session_check.py, tests/test_watch_guard.py, tests/test_archived.py |
| scripts/lib | The engine: install and health, the drain, builder loop, landing and promote, the owner queue, the GitHub budget, maintenance, intake and status | tests/test_drain.py, tests/test_agent_loop.py, tests/test_land.py, tests/test_health_checks.py, tests/test_maintain.py and the test named for each module |
| scripts/qa | Scans a clone for owner identifiers, proves the secret gate, and rehearses install, backout and upgrade in a sandbox home | tests/test_leak_scan.py, tests/test_clean_clone_install.py, tests/test_promote_upgrade.py |
| shared | The example backlog config, the kanban baseline and the bootstrap manifest | skills/backlog/scripts/test_kanban_baseline.py, tests/test_bootstrap_output.py |
| skills | The list of the shipped skills, which the docs gate checks | none, the validate.sh docs gate checks it |
| skills/audit | The routes and procedure of the one audit skill | none |
| skills/audit/references | The text each audit route loads: lenses, whole target, changes, cut, done, leftovers, security and skills | none |
| skills/audit/scripts | The audit's mechanical checks: sweep, cut measures, fleet and portability checks, the ledgers, the findings ledger and the report check | the test_*.py beside each script |
| skills/backlog | The skill that files, works, logs, closes and sweeps a repo's GitHub Project stories | none |
| skills/backlog/references | The story template and the Project field commands the backlog skill loads | none |
| skills/backlog/scripts | The board scripts: batched field writes, REST reads, the hygiene sweep, the baseline check, the story format check, the close, its live check and the action log | the test_*.py beside each script, such as test_live_check.py for live_check.py |
| skills/backlog/scripts/fixtures | Saved inputs for the baseline, close and format tests | skills/backlog/scripts/test_kanban_baseline.py, test_complete_story.py, test_story_format.py |
| skills/diagnosing-bugs | A six-phase diagnosis discipline for hard bugs and regressions | none |
| skills/diagnosing-bugs/scripts | A shell walker for manual repros that redacts named secrets | skills/diagnosing-bugs/scripts/test_hitl_loop.py |
| skills/olivercode-adoption | The agent's guide for installing OliverCode and setting up each repo to a landed first story | none |
| skills/plan | Writes a dated plan file under docs/plans | none |
| skills/skill-creation | The intake walkthrough and baseline for new skills | none, its checkers are tested in skills/audit/scripts |
| skills/skill-creation/references | The repair route for bringing an existing skill up to the baseline | none |
| tests | The unit and scratch-repo tests for the launcher, hooks, engine and templates, with a shared harness that isolates HOME, git config and gh | each test file names the module it runs |
