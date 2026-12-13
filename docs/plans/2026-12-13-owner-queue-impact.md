# Owner queue holds only decisions: impact table (epic #3097, stage 0)

No code changes here. Each later stage is one story at size M or below, filed from this table when it lands. Read from scripts/lib: owner_queue, cmd_owner, cmd_land, maintain, cmd_headsdown, local_config, drain_io, settle_stopped, bug_intake.

The queue counts only decisions. A step that deletes, releases, spends, changes a permission or account, writes to something public, or needs an answer only the owner has is a decision. A chore is any other step. Daily maintenance does a chore only when its action is on the list below, checks it worked and closes the line. An unknown or failed action stays a decision. A user install is never asked to change OliverCode.

| Stage | Change |
|---|---|
| 1 | Mark each line `decision` or `chore` when it is written |
| 2 | Close a line once its cause is gone, and apply saved always rules |
| 3 | Maintenance does the listed chores, extending the repairs it already does |
| 4 | After-landing steps state their action |
| 5 | Clear the open items once |

Order: 1, then 2 and 4, then 3, then 5. Stage 3 needs the mark of 1 and the action of 4. Stage 5 runs last so it clears what stages 2 to 4 would close anyway.

## Writers of a queue line

| File | Function | Line written (key) | Change | Stage |
|---|---|---|---|---|
| owner_queue.py | `add` | every line | Takes `kind` (`decision` or `chore`) and, for a chore, `action`. A chore with no listed action is refused and written as a decision. Not in the Files area: stage 1 edits it | 1 |
| cmd_owner.py | `command_owner add` | owner's own `--decision`, command and error, or prepared tab | `--decision` marks decision. The command-and-error form marks chore with no action, so it reads as a decision until its action is named. The tab form is a decision (secret entry) | 1 |
| cmd_land.py | `pending_step` | "After-landing step pending for story #N" (`after-landing:slug#N`) | Writes the story's after-landing action with the line. A step with no listed action is a decision | 4 |
| maintain.py | `_queue_decision` | each `maintain STEP:` problem | Marks decision for a step that deletes or needs the owner (dead weight, pull requests, temporary), chore for a step whose problem is `fixable` and on the list. `USER_ADVICE` stays for OliverCode's own steps on a user install | 1, 3 |
| maintain.py | `sync_restart` | "maintain restart:" | Decision: only the owner can save work and restart | 1 |
| drain_io.py | `queue` (module function) | `{kind}:slug#N` story lines | Decision: each asks the owner about a story | 1 |
| drain_io.py | `Io.queue_owner` | policy-stop line, through `move` | Decision. Its move row carries the mark | 1 |
| drain_io.py | checkout blocker (around line 249) | `checkout-blocked` | Decision: the owner's edits are in the way | 1 |
| settle_stopped.py | goal-unmet line (around line 576) | `goal:` | Decision. Not in the Files area: stage 1 edits it | 1 |
| bug_intake.py | bug with no story filed (around line 386) | `bug:` | Decision. Not in the Files area: stage 1 edits it | 1 |

## Closers of a queue line

| File | Function | Closes today | Change | Stage |
|---|---|---|---|---|
| maintain.py | `close_resolved` | a question whose story closed, except after-landing steps | Also closes a line whose cause is gone and an after-landing line whose action now checks as done | 2, 4 |
| maintain.py | `_close_gone` | a `maintain` line no problem carries now | Unchanged. Stage 3 adds its closing after a chore's check passes | 3 |
| maintain.py | `sync_restart` | the restart line when the text is empty | Unchanged | none |
| maintain.py | `check_queues` | calls `close_resolved` on `--fix` | Also applies saved always rules (stage 2) and the chore pass (stage 3), so the repairs maintenance does stay the one fixer | 2, 3 |
| drain_io.py | `Io.checkout_blocker` close (line 251) | `checkout-blocked` once the checkout can take a landing | Unchanged: the model for closing by cause (#2589) | none |
| cmd_headsdown.py | `start` | `goal:` lines when a newer run starts | Unchanged | none |
| cmd_headsdown.py | `answer_own`, `owner_verdict` | with an autonomous run, a line with a recommendation | Never answers a decision that spends, deletes, releases or changes a permission, and never a chore: `OWNER_ONLY` is read with the mark | 1 |
| cmd_owner.py | `command_owner done` and `--always` | one line or one kind, and saves a rule | Stage 2 applies the saved rule to later lines of the kind. `kind` is the key a rule matches | 2 |
| local_config.py | `standing`, `add_standing`, `STANDING_ACTIONS` | `standing` has no caller, so a saved rule is never applied | Stage 2 gives `standing` its caller. `STANDING_ACTIONS` is replaced by the action list below | 2 |

## Drafted safe action list

Each action is a repair that maintenance, `olivercode update` or a story's own landing already does, with a check to run after it. Each fits the epic's test: it deletes nothing that is not already merged or empty, releases nothing, spends nothing, changes no permission or account and writes nothing public.

| Action | Does | Check after | Reuses |
|---|---|---|---|
| `relink` | Repair dangling links in `~/.claude` | no link dangles | `check_links` fix |
| `prune-worktrees` | Remove worktree records whose folder is gone | the record is gone | `check_worktrees` fix |
| `hooks-path` | Set a relative `core.hooksPath` | the setting reads relative | `check_hooks_path` fix |
| `sync-checkout` | Fast-forward a clean main checkout | checkout is at origin | `check_main_checkout` fix |
| `update` | Run `olivercode update` for new commits | no new commits wait | `check_update` fix |
| `retired-job` | Remove a launchd job whose command is gone | the job is gone | `check_retired_jobs` fix |
| `keep-newest-3-and-7-days` | Trim the owner's saved copies, keep the newest 3 and 7 days | the count after the trim | the existing standing action |

Kept as decisions, off the list: `worktree-fix` (`check_worktree_hooks` only reports, since a rebase is the owner's call), `dead weight`, `pull requests`, `branches`, `stashes`, `tidy` deletes of unmerged work, `delete-on-merge`, `outsiders`, `restart` (needs the owner's saved work), `docs`, any `copies` with a newer differing copy, any story, goal, policy or bug line, and any line whose action is unknown or whose check failed.

## Tests

| Test | Change | Stage |
|---|---|---|
| tests/test_owner_queue.py `test_a_command_step_still_resumes_with_no_tab_line` | The only caller of `standing`. Edit to the stage 2 caller | 2 |
| tests/test_owner_queue.py `test_a_keyed_line_closes_once_its_cause_clears_and_a_new_block_queues_again`, `test_an_after_landing_step_stays_open_when_its_story_closes` | Edit: an after-landing line closes when its action checks as done, and stays when it does not | 2, 4 |
| tests/test_owner_queue.py `test_owner_done_judges_for_a_run_closed_to_answers_and_never_for_one_at_its_cap` | Add a row: an autonomous run never answers a decision that spends or deletes | 1 |
| tests/test_land.py `test_a_drain_landing_names_the_step_in_the_owner_queue_one_notification_and_one_log_line`, `test_a_chat_landing_prints_that_the_step_is_pending_and_queues_the_same_line`, `test_a_step_the_queue_refuses_as_a_secret_is_still_queued_without_its_text` | Edit: the line carries the step's action | 4 |
| tests/test_maintain.py `test_the_queue_check_closes_resolved_denials_on_fix_only_files_nothing_and_names_a_failure` | Edit: the fix pass does a listed chore, checks it and closes; an unknown or failed action stays a decision. Add that as one table row | 3 |
| tests/test_maintain.py `test_a_failed_undo_keeps_the_record_and_asks_the_owner_once`, `test_an_open_pull_request_is_reported_and_queued_once_and_only_read` | Edit: each line is marked decision | 1 |
| tests/test_drain_io.py `test_the_owner_line_is_written_once_per_story_and_names_the_gate_or_the_reason`, `test_checkout_blocker_updates_a_clean_checkout_that_is_behind_and_asks_the_owner_about_edits` | Edit: each line is marked decision | 1 |
| tests/test_headsdown.py `test_it_prints_nothing_until_the_run_queues_a_question_and_the_run_carries_on` | Edit if `owner_verdict` reads the mark | 1 |
| tests/test_local_config.py | Edit: the action list replaces `STANDING_ACTIONS` | 2 |

Stage 5 is a one-time clear with no new code kept: it runs the stage 2 and 3 passes once over the open items and reports what closed and what stayed.

Choice, recommended: a user install runs the chores for its own machine (`relink`, `hooks-path`, `sync-checkout`, `update`, `retired-job`) and never one that edits OliverCode's code or docs.
