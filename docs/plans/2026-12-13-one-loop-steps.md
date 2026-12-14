# One loop: the merge in steps that land alone (epic #3103, stage 0)

No code changes here. This replaces the rule 2 rows of stage 3 in `2026-12-13-builder-four-rules-impact.md`, which proved too large for one build. Read from scripts/lib: cmd_drain, cmd_headsdown, run_lock, cmd_status, cmd_stop, drain_io, model, agent_loop.

**Already in the code, so no stage:** a closed or moved story stops its builder (`drain`'s fresh read sets `io.halts[n]`, which reaches `model.run_cli(stop=)` and `agent_loop`), and `wait_seconds` grows a wait from a minute to an hour (#3116). The `RECHECK` pick and the `waits` sleep already use it.

**Rule for every stage:** the old code runs until the stage that deletes it. A stage moves or adds one thing, makes its caller call it in the same change, and leaves every test passing. The loop lives in a new `scripts/lib/repo_loop.py`, in the layer of `drain_story` in docs/LAYERS.json. One repo's failure ends only that repo's turn from stage 2 on.

| Stage | File | Function | Change |
|---|---|---|---|
| 1 (S) | cmd_drain.py | `command_drain` | Move its foreground body (lock, `drain`, run-end row, cleanup) into `work_repo(io, repo, state, ...)`. `command_drain` calls it. No behavior change |
| 2 (M) | repo_loop.py (new) | `run(repos, work)` | Takes the repo list, works each in this process through `work_repo`, and repeats passes with `wait_seconds` until a pass lands nothing in any repo. An exception or a blocker from one repo is logged as that repo's `stopped` row and the loop goes on to the next |
| 2 | cmd_drain.py | `command_drain`, `drain`'s `return 1` paths | The foreground path calls `repo_loop.run([repo])`. A plain drain still ends at its first empty pass |
| 2 | tests/test_drain.py | the drain tests | Add one row: repo A raises, repo B builds. Existing cases pass unchanged through the one-repo list |
| 3 (M) | cmd_headsdown.py to repo_loop.py | `check_limit`, `next_try`, `note_wait`, `HOLDS`, `EMPTY_PASSES` | Move the usage-limit and GitHub-hold waits and the empty-pass count to repo_loop, which reads them each pass. `cmd_headsdown.run` imports them, so one version serves both |
| 3 | tests/test_headsdown.py | the limit and hold cases | Change the import path only |
| 4 (M) | cmd_headsdown.py to spend_record.py | `write`, `take_written`, `adopt_cap`, `check_end`, `end_path`, `stop_path`, `stop`, `cap_change`, `reap` | Move the run record, end time, cap and stop file to spend_record, next to `record_path`, `read` and `active`, whose `reap` wrapper in headsdown joins them. repo_loop reads them each pass; headsdown imports them. `CHECK_SECONDS` goes, as the pass wait is the growing one |
| 4 | tests/test_headsdown.py, tests/test_stop.py | record and stop cases | Change the import path only |
| 5 (M) | cmd_headsdown.py to repo_loop.py | `Io.groom`, `Io.promote`, `Io.send_cards`, `Io.relaunch`, `Io.hold`, `Io.settle`, `may_review`, `unjudged`, `close_answers`, `answer_own`, `owner_verdict` | The work between drains moves into repo_loop's pass, run before each repo's turn and after an empty one. headsdown's `run` calls the moved versions |
| 6 (M) | cmd_headsdown.py to repo_loop.py | `Io.goal`, `refused_waiting`, `buildable`, `repo_outcome`, `landed_rows`, `end_rows`, `write_report` call in `run` | The end of a run (goal check, refused-story line, report) moves to repo_loop's exit. `buildable` serves the `HOLDS` count |
| 7 (M) | cmd_headsdown.py | `start`, `run`, `start_drain`, `drain_running`, `drain_ended`, `Io`, `main` with no argument | Swap: `start` spawns one process that calls `repo_loop.run(repos)` with the record. Delete `run`, `start_drain`, `drain_running`, `drain_ended`, the `Io` methods now unused |
| 7 | cmd_drain.py | `command_drain`'s `by_run` branch, `END_ENV`, `SPEND_ENV`, `parse_args`'s `--hours` hand-off | The one process reads the record, not the environment. `drain REPOS --hours` calls `start`. A run that names a repo already in the record is refused as today |
| 7 | tests/test_headsdown.py, tests/_headsdown_case.py | the run tests | Edit to start the one loop. Delete the tests of `run`, `start_drain`, `drain_running` and `drain_ended` |
| 8 (M) | cmd_drain.py | `start_again`, `hand_off`, `detach`'s restart use, `STOPPED_ENV`, `take_run`'s hand-over | A change to the engine's code on disk (`loaded_code`, `code_changed`) between passes, with no builder running, replaces the process as `Io.restart` does. Stopped stories ride in the record, not the environment. Delete the hand-off |
| 8 | run_lock.py | `finisher`, `hand_off`, `building_elsewhere`'s finisher count | One loop leaves no finishing drain behind, so the finisher goes. `acquire`, `beat`, `release` and `Heartbeat` stay, one lock per repo, beaten by the loop for each repo it works |
| 8 | tests/test_drain.py, tests/test_run_lock.py | hand-off and finisher cases | Delete those of the removed code. Add one row: a code change with no builder running restarts the loop with its stops |
| 9 (M) | cmd_status.py | `runner_alive`, `claims`, `_restarting`, `_drain_holds`, `watch_line`, `cmd_headsdown.active` call | Read the one loop's lock and record, not a drain process and a run process |
| 9 | cmd_stop.py | `cmd_headsdown.active`, `cmd_headsdown.stop` calls | Call the moved versions in spend_record. Signal the one process |
| 9 | cmd_owner.py, saved_state.py, docs/SYSTEM-MAP.md | the `cmd_headsdown.active` call, the `headsdown/` rows, the drain and heads down row | Name the one loop. Update the rows the change makes wrong |
| 9 | tests/test_status.py, tests/test_stop.py, tests/test_owner_queue.py | watch, stop and owner cases | Edit to the one loop |

## Why each stage lands alone

| Stage | Stays green because |
|---|---|
| 1 | A move: `command_drain` calls the new function with the same arguments |
| 2 | The one-repo list gives the same sequence as today. The new loop has a caller, `command_drain` |
| 3, 4, 5, 6 | Each moves code and leaves the old caller importing it. No code exists twice and no behavior changes |
| 7 | The swap is the only stage where the heads down path changes. Its tests are the old run tests edited, and the deleted code's tests go with it |
| 8 | The restart has one version before the old one goes, and the new one has its own test row |
| 9 | After 7 and 8 only readers of the old process remain |

If a stage runs over size M, split it at its blank line in the table above. Do not fold two stages.

## One repo's failure

Stage 2 holds it. `repo_loop.run` wraps each repo's turn: an exception, a blocked checkout, a fence fault or an unread board gives that repo a `stopped` row and returns it to the next pass, and the other repos build. The test row for it is in tests/test_drain.py at stage 2. A stop signal (Ctrl-C, SIGTERM, SIGHUP) is not a failure of one repo: it ends the loop and releases every claim, as `drain` does today.
