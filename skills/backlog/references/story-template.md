# Story template

Every story and epic body uses this format, and `check_story_format.py` verifies it. The command is in `SKILL.md`, "File a story or epic", step 5. Leave `--new` off for a rewrite of a filed story. The exit status is 1 when a part is missing, and each missing part prints with its fix.

## The format

A story body has these parts, in this order:

1. The user story sentence: `**As the <role>**, I want <the ask>, so that <the outcome>.`
2. Gherkin acceptance criteria in a `gherkin` fence: one `Feature:`, and one or more `Scenario:` blocks that each hold Given, When and Then lines (And and But continue a step)
3. The epic link on its own line: `Epic: #<number>`, or `Epic: <owner>/<repo>#<number>` for an epic in another repo. A story then has a `Blocked by:` line: `Blocked by: none.` when it can start now, or `Blocked by: #<number>` naming the story that must land first. A story is one whole job, whatever its size, and its body names no line number, since a line number goes stale at the next commit
4. The fields on one line: `Priority: P0|P1|P2. Size: XS|S|M|L|XL. Work type: Story.`
5. For a story, the line `Existing coverage checked:` naming the code, doc or issue you searched and what you found, so no story rebuilds something that exists. The same line gives the second-opinion result: `second opinion agreed`, `second opinion differed` with what the owner picked, or `second opinion skipped` with why
6. For a story, a `Fit:` line answering the fit check. Adding to what exists is the default, so it names what it extends (a new file states why no home fits), whether it is core or an add-on, what it replaces, its effect on size and always-loaded tokens, and whether it passes `$OC/skills/audit/references/lenses.md`. It says what changes for someone who only uses the change, what changes for someone who maintains its code, names anything that runs only for the maintainer, and says how the person it affects learns of a failure. A Fit line that says it extends or reuses code names the file or function, which the Files area or coverage line also names, or has a `Creates:` line and says why no existing file fits. An L or XL story states a short plan first, in its `**Do**` list. A new story also has a `Repeatable:` line: `yes` with how its fix applies again, or `no` with why it is one time. It also has a `Left out:` line naming what a larger version would add and why it is left out, so the builder is never asked for more than the request needs. A Fit line that says the story replaces or reworks something also has a `Deletes:` line naming the old version it removes, or `Deletes: nothing, because <why>`. A replacing story removes the old version in the same story and keeps every behavior and the detail the work needs. A shrink story (its title, ask or `Rewrite:` line removes, merges or rewrites code, docs or tests) also has a `Floor:` line: `Floor: N lines now. The target is 60% fewer, M lines. The floor is K lines, because <what stops it going lower>.` A floor above the target names each remaining test, function or section and the harm it guards or the caller that needs it
7. For a story the runner builds, a last line `Files area:` naming the files it changes. It names files and never a folder, because the runner never builds two stories whose areas overlap and a folder overlaps every story that touches a file inside it
8. For a story whose Do list deletes a named test, a line above `Files area:`, `Removes tests: tests/test_x.py::test_name, tests/test_y.py::ClassName::test_name`, naming each test it deletes. The landing lets a named test go only when the commit deletes the whole Python function (or a JavaScript `test(`/`it(` call, whose entry quotes the name after the file and `::`) and the `Files area:` line lists its file, and it still refuses any other removed assertion. Add `ClassName::` when two tests in a file share a name. The reader confirms each named test only checked wording, display output, a constant, command wiring, a mock's own value or a removed feature, or is covered by another test. A Do list that cuts an assertion from a test that stays needs a `Removes assertions: file::test` line above `Files area:` naming that test; the landing lets the first such cut go when the Files area lists its file, and refuses a second
9. Optionally, a `**Do**` list of bullets naming what the story changes. The `Removes tests:` and `Removes assertions:` checks read it
10. A `Deletes:` line that names a story number has a `Reverses #N:` line giving the figure #N protected and how this story keeps it or why it no longer holds
11. A new story is laid out from the code: one `Change: edit|repair|new FILE::FUNCTION, what changes` line for each change, and one `Tests: none|add|change|new ...` line with why or which case, by the test rule in `$OC/scripts/lib/standard.py`. Read the code before writing them. A `repair` change also needs a `Reproduced: `COMMAND` and what it printed` line, so the story holds a tested problem. Editing or repairing what exists comes first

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

Existing coverage checked: a search of the repo for `backup alert` finds none. The nightly backup job exits non-zero on failure and nothing reads that status. The second opinion agreed.

Fit: extends scripts/nightly_backup.sh with one alert script. For the owner who uses it, a failed backup sends a message the same day. For the maintainer, the change adds one script to the existing nightly job and no new schedule. Nothing runs only for the maintainer. A failure reaches the owner by that message, and a missing message means the owner checks the backup log. It is core and loads no tokens.

Repeatable: yes, any other scheduled job that exits non-zero can call the same alert script.

Left out: a retry of the alert after a failed send, because one same-day message is what the owner asked for.

Files area: scripts/nightly_backup.sh, scripts/backup_alert.py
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
````

## A job of any size

One request is one story for the whole job, whatever its size or file count. A large one states a short plan first. `check_story_format.py` refuses no size or file count, and the drain builds an L or XL story with more turns. A story that cuts code names a behavior a reader can check and never a line count.

When the job counts N things, state the command that counts them in the story, and run it before and after.
