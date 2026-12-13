# Builder four rules: impact table (epic #3103, stage 0)

No code changes here. Each later stage is one story at size M or below, filed from the stage list when this lands. Read from scripts/lib: cmd_drain, cmd_headsdown, cmd_dispatch, cmd_status, drain_io, drain_story, agent_loop, story_state, run_lock, standard, model.

**Order: rule 4, rule 1, rule 2, rule 3.** Rule 4 first: it makes the one stop function that rule 1's card move and rule 2's stops call, and its run stop bounds the loops rule 2 makes longer. Rule 3 is last and touches no behavior the others need.

| Stage | Rule |
|---|---|
| 1 | Rule 4: one stop function, and a run stop after 10 different stories stop with none landing |
| 2 | Rule 1: card to In Progress on claim, out of Ready on every stop |
| 3 | Rule 2: one loop, growing waits, a closed or moved story stops its builder, one repo's failure stays its own |
| 4 | Rule 3: the builder's working rules in one file in each project |

## Stage 1: rule 4, per-story stops and the run stop

| File | Function or test | Change |
|---|---|---|
| story_state.py | `move`, `stop_from`, `REASONS` | `move` becomes the one stop function: it writes the stopped row, the comment, the card, the release and the run's stop count. It writes only `stopped` today and raises `NotImplementedError` for any other move. Drop `stop_from`'s text matching as each caller names its reason |
| drain_io.py | `Io.keep_open`, `Io.stopped`, `Io.save_work` | `keep_open` and `stopped` call `move` and keep no second copy of the writes. `Io.stopped` keeps its P0 filing for a landing refused twice. Saved work stays saved |
| drain_story.py | `_stop`, `struggling_stop`, `policy_stopped`, `put_back`, `finish` (close refused), `_work_story` returns | Each calls `move` with its reason and next. `_stop` goes, and so does the free text a caller passes today. `CloseWaits` stays a wait, not a stop |
| cmd_drain.py | `stop_builders`, `settle`, `reap`, `settle_stuck`, `state` keys `blocked`, `limited`, `stuck`, `waiting`, `again`, `refused` | Each stop goes through `move`. `state["blocked"]` becomes the one count of stopped stories. `halted()` ends the run once 10 different stories have stopped and none has landed |
| cmd_headsdown.py | `drain_ended`, `repo_outcome`, `check_end`, `STOPPED` | The 10-story count is read across the run's repos and ends it with its own reason text, shown the way `CAP_REACHED` is |
| cmd_status.py | `run_end_line`, `exit_line`, `next_step` | Name the new run-stop reason and its next step |
| figures.py | `stop_kind` | Reads the stop's reason field, not the comment's words |
| tests/test_drain_story.py | the `story_state.move` refusal test | Add a table row per reason and for the 10-story stop |
| tests/test_drain.py | `test_a_stuck_or_capped_stop_...`, `test_spend_cap_stops_starting_new_stories`, `test_a_stop_releases_the_stories_in_flight_...` | Edit to the one stop function. Add one row: 10 different stories stop with none landing and the run ends |
| tests/test_headsdown.py | `test_a_run_with_a_refused_story_waiting_ends_stopped_and_names_it` | Edit to the new run-stop wording |

Choice, recommended: a usage-limit or GitHub-hold stop is not the story's fault and does not count toward the 10. A story that stops twice counts once.

## Stage 2: rule 1, the card follows the claim and every stop

| File | Function or test | Change |
|---|---|---|
| drain_io.py | `Io.claim` | Move the card to In Progress on every claim. Today it does so only when REST is held or the write share is reached, and otherwise posts the comment alone |
| story_state.py | `move` | The stop's card write leaves Ready on every stop. Today `Backlog` is for `reader` or `owner` and every other stop goes to `Ready`. Owner-gated stories stay in Backlog |
| drain_io.py | `Io.keep_open`, `Io.release` | A stop never writes Ready. The comment, reopen and claim release stay |
| cmd_headsdown.py | `Io.promote`, `Io.relaunch`, `_to_ready` | They become the only way back to Ready, so a stopped story is rebuilt only after a reader, the owner or the run puts it back |
| cmd_drain.py | `state["again"]`, `retry`, `releasing`, `stop_builders` | A retry claims again, so the card shows In Progress. A halted run puts no card to Ready |
| cmd_status.py | `next_ready`, `building_line` | Read In Progress and not Ready for what is building |
| tests/test_drain_io.py | the `In Progress` assertion at line 238, `keep_open` cases at 441 and 530-532 | Edit: In Progress on every claim, Backlog on every stop |
| tests/test_drain.py | `test_a_drain_that_ends_releases_a_claim_no_story_settled`, `test_a_stop_releases_...` | Edit to expect no Ready write |

Kept: the run log. `agent_loop.logged_spend`, `append_run_log`, `log_stage`, `SPEND` and `BACKSTOP` read the log, not the card, so no spend limit depends on a card.
Kept: a story the owner gated never shows as Ready.

## Stage 3: rule 2, one loop

| File | Function or test | Change |
|---|---|---|
| cmd_drain.py | `drain`, `command_drain`, `start_again`, `hand_off`, `take_run`, `detach` | `drain` takes the repo list. The detached process per repo and the restart hand-off go, as one loop restarts itself on new code |
| cmd_headsdown.py | `run`, `start_drain`, `drain_running`, `drain_ended`, `check_limit`, `next_try`, `buildable`, `Io` | The second loop goes. Its per-run record, cap, end time, stop file and usage-limit wait move into the one loop |
| cmd_drain.py | `HOLD_WAIT_MAX`, `FULL_WAITS`, the 300-second sleep, `hold_waited` | One wait that grows to an hour, then stays at an hour. Today there are three fixed waits |
| cmd_headsdown.py | `RETRY_SECONDS`, `MOST_TRIES`, `EMPTY_PASSES`, `HOLDS`, `CHECK_SECONDS` | Fold into the same growing wait |
| cmd_drain.py | `step`, `reap`, `io.reread` | On each board read, a running story that is closed or moved off In Progress stops its builder |
| model.py | `run_cli` | Takes a stop signal and ends its subprocess, as it does at `TIMEOUT` today |
| agent_loop.py | `run_loop`, `build_attempt` | Check the signal between rounds. Uncommitted work is saved, never discarded |
| cmd_drain.py | `drain`'s `except BaseException` branch, the `return 1` paths | One repo's blocker, fence fault, unread board or error ends that repo's turn and the loop goes on. Today a blocker returns 1 for a single repo and the heads down loop reads it |
| run_lock.py | `acquire`, `beat`, `release`, `finisher`, `Heartbeat` | One lock per repo as today. The loop beats each repo it works |
| cmd_status.py | `runner_alive`, `claims`, `watch_line`, `_restarting`, `_drain_holds` | Read the one loop, not a drain process and a run process |
| tests/test_headsdown.py, tests/_headsdown_case.py | the run tests | Edit to the one loop. Delete a test for the second loop's own code |
| tests/test_drain.py | `test_a_rate_limit_hold_waits_...`, `test_a_full_machine_waits_for_a_free_builder`, `test_a_failing_base_keeps_waiting_...` | Edit to the growing wait. Add one row: repo A's failure leaves repo B building, and a closed story stops its builder |
| tests/test_run_lock.py, tests/test_status.py | lock and watch cases | Edit to the one loop |

## Stage 4: rule 3, the builder's rules in one file per project

| File | Function or test | Change |
|---|---|---|
| New builder rules file in each project (name chosen in the stage, recommended `docs/BUILDER-RULES.md`) | the static lines of `HEADLESS_RULES` and `standard.BUILD`'s prose | Holds the working rules a builder follows. It is not CLAUDE.md, VOICE.md or DESIGN.md, which stay the owner's |
| cmd_dispatch.py | `HEADLESS_RULES`, `LAYER_RULE`, `headless_brief`, `MEASURE` | `headless_brief` reads the file, then adds what only code knows: the model line, the story's Check before landing, the layer rule. The file holds no machine path, so the change-check command is filled in by code |
| cmd_dispatch.py | `check_rule`, `CHECK_SECTION`, `WHOLE_SUITE`, `WHOLE_RULE`, `TARGETED_RULE` | Stay as code: they depend on each story |
| standard.py | `BUILD`, `RULES`, `TESTS`, `BLOAT`, `READ`, `AUDIT` | `BUILD` reads the same file. The refusal words `DIRTY`, `NO_VALIDATE`, `WEAKENS`, `UNPLANNED`, `GREW`, `NO_RUN_OUTPUT` stay in code, because the gates print them and the rules quote them |
| agent_loop.py | `SYSTEM`, `run_loop` (`system = SYSTEM + standard.text('build')`) | Reads the one file |
| cmd_repo.py | `command_bootstrap` | Writes the file into each project it sets up. A repo already set up gets it at the next bootstrap |
| tests/test_dispatch.py | `headless_brief` and `check_rule` cases | Edit to the file's text. Add no new test file |
| tests/test_drain_io.py | the brief cases | Edit |

Kept in code: ticket writes (the runner logs the story and closes it, through `log_action` and `complete_story.py`), every gate, and every spend limit.

## Protections kept

Each row names what a rule could weaken and says it stays.

| Protection | Where | A rule that could weaken it | What the row keeps |
|---|---|---|---|
| Spend per story | `agent_loop.BACKSTOP`, `SPEND`, `logged_spend` | Rule 1 (card, not log) | The run log is the source, and rule 1 does not touch it |
| Spend per run | `cmd_drain.SPEND_CAP`, `at_cap`, heads down cap | Rule 2 (one loop) | The cap is read each pass of the one loop |
| End time | `past_end`, `END_ENV`, `NO_END` | Rule 2 (waits to an hour) | A wait ends at the end time, and the next try is not started past it, as `next_try` does today |
| A run with no end time and no cap | heads down | Rule 2 | Rule 4's 10-story stop bounds it. Rule 2's stage says this in its commit |
| Timeout limits | `TIMEOUT_LIMIT`, `RESUME_LIMIT`, `SPLIT_RETURNS`, idle check | Rules 2 and 4 | They end a story through the one stop function and are not loosened |
| Usage limit | `usage_limit`, `reset_time`, `check_limit` | Rule 2 | A reset is waited out, never retried early |
| Claims | `write_claim`, `read_claim`, `CLAIM_HOURS`, `Io.release`, `refresh_claims` | Rule 1 | A card move does not replace the claim comment or the local claim |
| One run per repo | `run_lock` | Rule 2 | One lock per repo as today |
| Fence and credentials | `model.FENCE`, `CREDENTIALS`, `OWNER_SIGN_INS`, `builder_env`, `ALLOWED_TOOLS`, `EMPTY_MCP` | Rule 3 | Code, never a file the builder can edit |
| Landing refusals and gates | `REFUSED`, `REDO`, `land_batch`, `standard` words | Rules 3 and 4 | Every refusal stays in code |
| One retry after a refusal | `state["refused"]`, `again` | Rule 4 | The retry stays one |
| Reader before landing | `READER`, `review_mode`, `RISKY_FILES` | Rule 3 | The file cannot lower the reader |
| Owner-gated stories | `owner_gated`, `skip_reason` | Rule 1 | They stay in Backlog |
| Stopped builder's work | `Io.save_work` | Rule 2 | Saved on its branch, never discarded |
| Fence probe, checkout blocker, fresh disk | `fence_failure`, `checkout_blocker`, `ensure_room` | Rule 2 | They stop a repo's turn, not the other repos |

## Not read or not checked

- The epic's own text beyond the four rules in this story.
- `settle_stopped.py`, `settle_groom.py` and `figures.py`: found by search, not read. Their rows may grow when stage 1 starts.
- Tests: found by name and search. Stage 1 and 3 each re-read the tests they edit.
- Stage 3's growing-wait numbers and the 10-story count's exact edge: set in their stages.
