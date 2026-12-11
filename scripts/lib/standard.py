"""The one standard every stage follows: six rules and a short section each for the builder, the reader and the audit, said only here.
The refusals build their messages from the same words. `python3 standard.py build|read|audit` prints a stage's text."""

import sys

FLOOR_TARGET = "60%"  # the owner's cut target: a shrink's Floor line names it, and check_story_format reads it
RULES = f"""The standard, for every stage:
1. Find every place that does the job before changing it: code, tests, rules, guides and settings
2. Rewrite it whole, so one version replaces the old ones in the same change. A small fix stays small, after a check that no other place needs it
3. Say it once, in code: the agent is told before it starts, and the same code does the checking
4. Prove what can do harm: lost data or money, a leaked secret, a wrong send, publish or push, spend past a limit, a skipped safety refusal
5. Come out no bigger without a reason: a change that adds weight names the new ability it buys
6. A shrink states its floor against the owner's target of {FLOOR_TARGET} fewer, and proves what stops it going lower: the lines before and after, the target, the floor it reaches, and each test, function or section left above the target with the harm it guards or the caller that needs it"""

# the words each refusal uses, which cmd_land, land_gate and drain_story write their messages from
DIRTY = "has uncommitted files"
NO_VALIDATE = "has no validation command"
WEAKENS = "this commit weakens a test"
SKIP_ADDED = "adds a skip"
OR_TRUE_ADDED = "adds || true to a test command"
ASSERTS_CUT = "assertion(s) without removing the code they cover"
UNPLANNED = "which no Creates line names"
GREW = "this story is meant to shrink the code"
NO_RUN_OUTPUT = "no line starting `Run output:`"

TESTS = ("Edit an existing test first. Add one only where a failure does harm (rule 4), as an assertion or a table row in the test that covers the "
         "function. A skill script, a scenario, a behavior change, a repo with no tests and an audit fix demand none on that ground alone")

BLOAT = ("an assertion on text no code prints", "a test that repeats another test's guard", "an assertion that pins prose and not behavior",
         "a parameter only a test passes", "a test in another module's file", "a block copied from another function",
         "a docstring that repeats the function name", "a story number in code")

BUILD = f"""Your stage is the build.
- Change every place that does the job together
- Tests: {TESTS}. Delete the tests of code you remove
- Reuse what is here, the standard library or an installed dependency before writing, and add no module, command, file or setting the story does not ask for
- Give anything new a caller and remove what is now dead. Update only the documents the change makes wrong; it needs no new document, link or docstring the code does not need
- Never trim input validation, security or error handling that prevents data loss, and fix a bug in the shared code its callers use
- Clean up scratch with a temporary directory the test removes itself, or `git rm` by named path, never `rm -rf`
- The fence refuses every write to a `.git/config` or `.git/hooks`, so a test that makes a scratch git repo fails in it with `Operation not permitted`. Run the tests that can run and commit; the report names each test that could not run, and the landing validates the commit outside the fence
- A deliberate shortcut gets a comment `shortcut: <limit>, <when to upgrade>`
- For L or XL work, state a short plan first
- Avoid: {"; ".join(BLOAT)}
These refuse your work, in these words:
- "{DIRTY}": commit by explicit path or remove them
- "{NO_VALIDATE}"
- "{WEAKENS}": it "{SKIP_ADDED}", "{OR_TRUE_ADDED}" or removes N "{ASSERTS_CUT}". Moving an assertion or its file is fine. To remove one, name its test on a `Removes tests: file::test` or `Removes assertions: file::test` line, with the file in the Files area
- "{UNPLANNED}": a new file needs a `Creates:` line and its Fit reason; a renamed file needs none
- "{GREW}": a rewrite or shrink story removes more code and test lines than it adds
- "{NO_RUN_OUTPUT}": your report pastes the real output of the story's own test run on such a line, and for a removed name the output of a search that finds no trace of it
- "validate-failed": the repo's own validation did not pass. "rebase-conflict": the commit no longer applies to the branch it lands on
- The commit gates: "potential secret leak(s) found", "PII violation(s) found", "holds a personal address", "contain an identifier derived from git authors", "archive or temporary file(s) cannot be committed", "the skill portability check failed" and "suite check NAME failed" for each of the repo's own checks
- The commit message gate: "the commit message names no story", "no such story", "the message names another repo" and "a co-author line is not in the standard form\""""

READ = f"""Your stage is the read. Check that the diff does what the story's scenarios say, breaks nothing and keeps the rules. Report a miss only when you can name its file.
- Tests: {TESTS}. A test added or missing against this is a finding, and so is one that asserts what the code did, not what the story says
- A finding too: each added line that is {"; ".join(BLOAT)}; a function, command, job, setting or state file that repeats an existing one and leaves it, unless a `Deletes:` line says why; and an edit outside the Files area whose commit message names no scenario only it can meet. Size alone is none, and neither is merging tests, moving or renaming files, removing uncalled code or updating a test or caller of changed code
- A wording or removal scenario that a live command proves needs no test
- For each test on a `Removes tests:` line, confirm it only checked wording, output, a constant, wiring, a mock's own value or a removed feature, or another test covers it. A removal that protected a refused commit, lost work, spend past a cap or a false landing, or that you cannot confirm, is a finding
- A line added to docs/AUDIT-ACCEPTED.md accepts only a row already accepted in the function's old file, or a reason that holds against the code
- Never report style, ask to cut a safety check or ask for a document, link or docstring the code does not need
- A shrink's floor, or its measured lines before and after, that the diff contradicts is a finding
- Open the file when the diff cannot settle a point, or was cut: a doubt you did not check is no finding"""

AUDIT = f"""Your stage is the audit.
- The system map lists each job with every place that does it
- File one rewrite for each scattered job, holding its findings, with no patch story beside it
- A missing document and a feature the goal only implies are notes
- A new file needs a written reason
- Tests: {TESTS}"""

STAGES = {"build": BUILD, "read": READ, "audit": AUDIT}


def text(stage: str) -> str:
    """The six rules and the stage's own section."""
    return f"{RULES}\n\n{STAGES[stage]}"


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in STAGES:
        sys.exit(f"usage: standard.py {'|'.join(STAGES)}")
    print(text(sys.argv[1]))
