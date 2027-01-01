# Story template

Every story and epic body uses this format, and `check_story_format.py` verifies it. The command is in `SKILL.md`, "File a story or epic", step 5. Leave `--new` off for a rewrite of a filed story. The exit status is 1 when a part is missing, and each missing part prints with its fix.

## The format

A story body has these parts, in this order:

1. The user story sentence: `**As the <role>**, I want <the ask>, so that <the outcome>.`
2. Gherkin acceptance criteria in a `gherkin` fence: one `Feature:`, and one or more `Scenario:` blocks that each hold Given, When and Then lines (And and But continue a step)
3. The epic link on its own line: `Epic: #<number>`, or `Epic: <owner>/<repo>#<number>` for an epic in another repo. A story then has a `Blocked by:` line: `Blocked by: none.` when it can start now, or `Blocked by: #<number>` naming the story that must land first. A story is one whole job at or below size M, filed as an epic of stages above that size (see "A job over size M"), and its body names no line number, since a line number goes stale at the next commit
4. The fields on one line: `Priority: P0|P1|P2. Size: XS|S|M|L|XL. Work type: Story.`
5. For a story, the line `Existing coverage checked:` naming the code, doc or issue you searched and what you found, so no story rebuilds something that exists. The same line gives the second-opinion result: `second opinion agreed`, `second opinion differed` with what the owner picked, or `second opinion skipped` with why
6. For a story, a `Fit:` line answering the fit check. Adding to what exists is the default, so it names what it extends (a new file states why no home fits), whether it is core or an add-on, what it replaces, its effect on size and always-loaded tokens, and whether it passes `$OC/skills/audit/references/lenses.md`. It says what changes for someone who only uses the change, what changes for someone who maintains its code, names anything that runs only for the maintainer, and says how the person it affects learns of a failure. A story that adds a check that can fail for lack of OliverCode's support for the user's setup says in its Fit line that the failure prints through `cli.gap_line`. A Fit line that says it extends or reuses code names the file or function, which the Files area or coverage line also names, or has a `Creates:` line and says why no existing file fits. An L or XL story states a short plan first, in its `**Do**` list. A new story also has a `Repeatable:` line: `yes` with how its fix applies again, or `no` with why it is one time. It also has a `Left out:` line naming what a larger version would add and why it is left out, so the builder is never asked for more than the request needs. A Fit line that says the story replaces or reworks something also has a `Deletes:` line naming the old version it removes, or `Deletes: nothing, because <why>`. A replacing story removes the old version in the same story and keeps every behavior and the detail the work needs. In a repo with `docs/SYSTEM-MAP.md`, a new story also has a `Home:` line: `Home: <job in the map>, <the one file that owns the rule>`, or `Home: new job, because <why no job fits>`. When an open story of an open epic titled a redesign shares a file with it, the story is blocked by that stage or has a `Builds first: <why building first adds no copy>` line
7. For a story the runner builds, a last line `Files area:` naming the files it changes. It names files and never a folder, because the runner never builds two stories whose areas overlap and a folder overlaps every story that touches a file inside it. A story that redraws a screen names its drawing, under a `mockup` or `mockups` folder, on the Files area, since a changed box file passes only when the drawing it is measured from is named there and changed too
8. Optionally, a `**Do**` list of bullets naming what the story changes
9. A `Deletes:` line that names a story number has a `Reverses #N:` line giving the figure #N protected and how this story keeps it or why it no longer holds
10. In a repo that tracks a folder whose name holds `mockup`, a new story also has `Screens: <drawing path>`, `Parts: <shared parts>` and `Controls: <each control and what it does>` lines, each of which takes `none, because <why>`. A drawing must be a file in the repo, and a control that saves needs a scenario that opens the app again and reads what was saved. Example, on lines of their own:

Screens: mockups/settings.png
Parts: header, primary button
Controls: Save button saves the name, Cancel button closes the screen

11. A new story is laid out from the code: one `Change: edit|repair|new FILE::FUNCTION, what changes` line for each change, and one `Tests: none|add|change|new ...` line with why or which case, by the test rule in `$OC/scripts/lib/standard.py`. Read the code before writing them. A `repair` change also needs a `Reproduced: `COMMAND` and what it printed` line, so the story holds a tested problem, and a `Repairs: #<number>` line naming the story that introduced the fault, or `Repairs: none found, because ...`; the report counts a later story's Repairs lines as repairs of the story it names. A function repaired twice in the last 30 days takes no third repair: file a `Rewrite:` line for its whole job, or for a P0 a `Temporary:` line naming the rewrite story. Editing or repairing what exists comes first

A `Discovery:` line is an inline brief: what was searched, the options considered and the recommendation. A `Creates:` line, a size of M or more, an epic work type, or a repair of a function repaired in the last 30 days needs one, with its `Measure:`, `Options considered:` and, for a new file, `Existing candidates:` lines. An ask that earns the role read (`SKILL.md`, "File a story or epic", step 2 and step 3) also names on that line the decision brief comment the role read posted, once the story is filed; a story with no role read names no comment.

A `Measure:` line takes one of two forms. `Measure: command `CMD` >= N by YYYY-MM-DD` or `Measure: file PATH >= N by YYYY-MM-DD` is read back by the daily maintain run once the date passes: it posts the value and `Measure readback: met.` or `missed.`, and a miss reaches the owner queue. The run executes the command unattended with `shell=True` in the checkout, and only when the issue's author is the owner or a collaborator and the command text is listed in the repo's `docs/backlog-config.json` under `measureCommands` (explained in `shared/backlog-config.example.json`); an unlisted command is reported and never run. The prose form `Measure: <metric>, from <source>, over <N> days, target <value>` passes the filing check and is read by a person.

Name the role for the person who gets the outcome. The owner is `the owner`. Write each scenario so a second agent can QA the story from the criteria alone.

A story that fixes a security fault carries the `security` label, so it builds on at least Sonnet.

An epic body uses the same parts with `Work type: Epic`, no `Epic:` line, and a `**Stories, in order**` list of its stories.

## Worked example: a story

````markdown
**As the owner**, I want a failed nightly backup to message me the same day, so that I never find a gap in my backups by accident.

```gherkin
Feature: Backup failure alert
  Scenario: The nightly backup fails
    Given the nightly backup job ran and exited with an error
    When the job finishes
    Then the owner receives a message naming the failed step
    And the message arrives before 9am the same day

  Scenario: The nightly backup succeeds
    Given the nightly backup job ran and exited cleanly
    When the job finishes
    Then no message is sent
```

Epic: #50
Blocked by: none.
Priority: P1. Size: S. Work type: Story.

Discovery: a search of scripts/ and the schedule files found no job that reads an exit status, so one shared script is the one place for the alert.

Existing candidates: no script in the repo reads a job's exit status or sends an alert, so none fits the job.

Options considered: alerting from each backup script separately, versus one shared alert script every job calls on a non-zero exit; the shared script was picked because it covers every job from one place.

Measure: backups with a same-day alert on failure, from the alert log, over 30 days, target 100%.

Existing coverage checked: a search of the repo for `backup alert` finds none. The nightly backup job exits non-zero on failure and nothing reads that status. The second opinion agreed.

Fit: adds scripts/backup_alert.py, because no existing file fits: no script reads a job's exit status, and the nightly job's schedule line calls it. For the owner who uses it, a failed backup sends a message the same day. For the maintainer, the change adds one script and no new schedule. Nothing runs only for the maintainer. A failure reaches the owner by that message, and a missing message means the owner checks the backup log. It is core and loads no tokens.

Repeatable: yes, any other scheduled job that exits non-zero can call the same alert script.

Left out: a retry of the alert after a failed send, because one same-day message is what the owner asked for.

Change: new scripts/backup_alert.py::main, send the owner a message that names the failed step when the job's exit status is not zero
Tests: new tests/test_backup_alert.py, because a failure that sends no message hides a lost backup
Creates: scripts/backup_alert.py, tests/test_backup_alert.py

Files area: scripts/backup_alert.py, tests/test_backup_alert.py
````

## Worked example: an epic

````markdown
**As the owner**, I want every backup to run unattended and report its own failures, so that losing data requires two things to break at once.

```gherkin
Feature: Backups that watch themselves
  Scenario: A backup run completes
    Given the nightly backup is scheduled
    When it runs
    Then the result is recorded and any failure reaches the owner the same day
```

**Stories, in order**
1. Schedule the nightly backup
2. Alert the owner when a backup fails
3. Test a restore every month

Priority: P1. Size: M. Work type: Epic.

Discovery: the plan is one alert path for every backup job: a search of the repo found no job that reads an exit status, so one shared alert serves all of them.

Options considered: one alert per backup job, versus one shared alert path every job calls on a non-zero exit; the shared path was picked because a fix lands in one place.

Measure: backups with a same-day owner alert on failure, from the alert log, over 30 days, target 100%.
````

## A job over size M

One request is one story for the whole job, at or below size M. `check_story_format.py` refuses a `Size: L` or `Size: XL` story that carries no `Unsplittable: <why one builder must hold it whole>` line, and prints this fix: file the job as an epic of stages, with stage 0 naming the exact files.

A job over size M is filed as an epic (`Work type: Epic`) whose first story is stage 0. Stage 0's only job is to produce an impact table, one row per file, function and test the job touches, with the change to each; it carries no `Change:` line beyond naming the files to read, and its own size never exceeds M. Stage 0 is the only story set to `Ready`; every later stage waits in `Backlog` until stage 0 closes. Once it closes, file stages 1 and up from its table: one stage per row or group of rows the table names, each with a `Change:` line taken verbatim from the table, a `Blocked by:` line naming the stage before it, and a size at or below M.

A story that cannot be split this way, such as one atomic change that no file boundary divides, carries `Unsplittable: <why one builder must hold it whole>` instead, and is accepted at any size.

A story that cuts code names a behavior a reader can check and never a line count.

When the job counts N things, state the command that counts them in the story, and run it before and after.

## A shape that lands in one build

A new story lands in one build when it has this shape:

- A long analysis, such as `overlap.py` or `cut_measure.py --map`, runs in the session before filing, and the story names its result. A Change, When or Then line never asks the builder to run it
- No step or Change line asks for `bash scripts/validate.sh` or the full test suite, which the landing runs once; the builder runs the tests that cover its change with `python3 scripts/lib/smoke_runner.py . FILE...`
- The story names each item to change, one `Change:` line each
- Each named check states the fixed answer it must print, such as "prints 29" or "finds no match", never "lower than 98 by the number removed". A named check must run in the repo: `check_story_format.py --new` refuses one that errors
- The builder deletes any file, test or section its change leaves empty
