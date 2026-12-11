# Story template

Every story and epic body uses this format, and `check_story_format.py` verifies it. The command is in `SKILL.md`, "File a story or epic", step 5. Leave `--new` off for a rewrite of a filed story. The exit status is 1 when a part is missing, and each missing part prints with its fix.

## The format

A story body has these parts, in this order:

1. The user story sentence: `**As the <role>**, I want <the ask>, so that <the outcome>.`
2. Gherkin acceptance criteria in a `gherkin` fence: one `Feature:`, and one or more `Scenario:` blocks that each hold Given, When and Then lines (And and But continue a step)
3. The epic link on its own line: `Epic: #<number>`, or `Epic: <owner>/<repo>#<number>` for an epic in another repo. A story then has a `Blocked by:` line: `Blocked by: none.` when it can start now, or `Blocked by: #<number>` naming the story that must land first. A story is one thin slice that one builder session finishes, and its body names no line number, since a line number goes stale at the next commit
4. The fields on one line: `Priority: P0|P1|P2. Size: XS|S|M|L|XL. Work type: Story.`
5. For a story, the line `Existing coverage checked:` naming the code, doc or issue you searched and what you found, so no story rebuilds something that exists. The same line gives the second-opinion result: `second opinion agreed`, `second opinion differed` with what the owner picked, or `second opinion skipped` with why
6. For a story, a `Fit:` line answering the fit check. Adding to what exists is the default, so it names what it extends (a new file states why no home fits), whether it is core or an add-on, what it replaces, its effect on size and always-loaded tokens, and whether it passes `$OC/skills/audit/references/lenses.md`. It says what changes for someone who only uses the change, what changes for someone who maintains its code, names anything that runs only for the maintainer, and says how the person it affects learns of a failure. A Fit line that says it extends or reuses code names the file or function, which the Files area or coverage line also names, or has a `Creates:` line and says why no existing file fits. Optional detail follows, such as a re-runnable audit command for an L or XL item. A new story also has a `Repeatable:` line: `yes` with how its fix applies again, or `no` with why it is one time. It also has a `Left out:` line naming what a larger version would add and why it is left out, so the builder is never asked for more than the request needs. A Fit line that says the story replaces or reworks something also has a `Deletes:` line naming the old version it removes, or `Deletes: nothing, because <why>`. A replacing story removes the old version in the same story and keeps every behavior and the detail the work needs
7. For a story the runner builds, a last line `Files area:` naming the files it changes. It names files and never a folder, because the runner never builds two stories whose areas overlap and a folder overlaps every story that touches a file inside it
8. For a story whose Do list deletes a named test, a line above `Files area:`, `Removes tests: tests/test_x.py::test_name, tests/test_y.py::ClassName::test_name`, naming each test it deletes. The landing lets a named test go only when the commit deletes the whole Python function (or a JavaScript `test(`/`it(` call, whose entry quotes the name after the file and `::`) and the `Files area:` line lists its file, and it still refuses any other removed assertion. Add `ClassName::` when two tests in a file share a name. The reader confirms each named test only checked wording, display output, a constant, command wiring, a mock's own value or a removed feature, or is covered by another test. A Do list that cuts an assertion from a test that stays needs a `Removes assertions: file::test` line above `Files area:` naming that test; the landing lets the first such cut go when the Files area lists its file, and refuses a second
9. Optionally, a `**Do**` list of bullets naming what the story changes. The `Removes tests:` and `Removes assertions:` lines and the sizing checks read it. A story whose new tests guard behavior that already works names each on a `Pins behavior: file::test` line
10. A `Deletes:` line that names a story number has a `Reverses #N:` line giving the figure #N protected and how this story keeps it or why it no longer holds
11. A new story is laid out from the code: one `Change: edit|repair|new FILE::FUNCTION, what changes` line for each change, and one `Tests: none|add|change|new ...` line with why or which case, which is `none` unless the change fixes a real bug or guards against lost data or money, a leaked secret, a wrong push, spend past a cap or a refusal that must hold. Read the code before writing them. Editing or repairing what exists comes first, and a new test only for new behavior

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

## Sizing an XL or L item

An XL or L item usually touches N things across the fleet, which is where a remembered "got them all" is most likely wrong. An audit command that searches `.md` files only misses `.py` citations of the string it counts.

`check_story_format.py` enforces the split. It refuses a Story sized L or XL, so the item is an Epic over S and M stories split by file group. Only code files count toward its five-file limit: a test file, a Markdown guide under `docs/`, a README or a CHANGELOG does not, and a Story that names no code file counts every file it names. A change carries its tests and guide updates in its own Story. It also refuses a Story that names more than five code files, sets a line-count target in a scenario, or is sized M and shrinks or removes code. It also refuses a Do list that deletes a named test when the body has no `Removes tests:` line.

A whole-area rewrite adds a line starting `Rewrite:` that names the area. It passes the L, XL, five-file and shrink refusals, and the drain builds it on Sonnet with more turns, a longer timeout and a reader that gets the whole diff, under the same spend cap.

1. File the audit as its own Story before any fix Story exists. Its output is a re-runnable command (a grep or a script) stated in the issue body, so anyone running it fresh gets the same count
2. Split the fix by the real boundary, such as family or file type, with one Story per boundary and never one Story making all N edits in one unverified pass
3. Run the identical command before and after. The close-out comment states both numbers, and the after number is 0 or a named, expected residual. "Fixed them all" with no number is not evidence
4. A wider result than the draft expected is a finding. Comment it as a correction and never narrow the scope to match the draft
