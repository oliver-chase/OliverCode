"""The one standard every stage follows: five rules and a short section each for the builder, the reader and the audit, said only here.
The refusals build their messages from the same words. `python3 standard.py build|read|audit` prints a stage's text."""

import re
import sys
from pathlib import Path

RULES_FILE = "docs/BUILDER-RULES.md"
# What docs/SYSTEM-MAP.md holds of a repo with code a person runs: the reader, the audit and health look for these marks
MAP_FILE = "docs/SYSTEM-MAP.md"
MAP_PARTS = (("a diagram", "```mermaid"), ("a feature list", "## Features"))
CODE_SUFFIXES = (".py", ".sh", ".js", ".mjs", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".rb", ".cs", ".php", ".swift")  # code files: a repo holding one is asked for a system map
MAP_RULE = (f"{MAP_FILE} of a repo with code a person runs holds a mermaid diagram of how it connects and a `## Features` table of what each feature does and how to use it. "
            "A repo of only content or settings needs neither")
CONFIG_RULE = ("the code does the task, and a value that another user, company, account, provider or brand would really change goes in one config the project already uses, "
               "or one small file with an example when it has none. Such an entry counts as asked for by the story. Secrets come only from the environment or a secret store, "
               "and a missing setting stops with a message that names it. Everything else stays a plain constant, with no option nobody asked to change. "
               "In a project its owner records as `Sharing: personal - reason` in its README or docs/SHARING.md, a hardcoded value is no finding, but a secret still is; "
               "a product built in any other repo, a personal one too, works with no OliverCode command, module, folder, setting or skill in its code, setup, run, checks, alerts or user documents, "
               "and the files OliverCode manages for the maintainer, such as commit hooks and quality files, are allowed but never needed to use the product")
OC_ROOT = Path(__file__).resolve().parents[2]

RULES = """The standard, for every stage:
1. Find every place that does the job before changing it: code, tests, rules, guides and settings
2. Rewrite it whole, so one version replaces the old ones in the same change. A small fix stays small, after a check that no other place needs it
3. Say it once, in code: the agent is told before it starts, and the same code does the checking
4. Prove what can do harm: lost data or money, a leaked secret, a wrong send, publish or push, spend past a limit, a skipped safety refusal
5. Come out the same size or smaller: extend what exists before adding, simplify, trim or strengthen the code and tests next to what you change, and keep the documents that describe it true, without removing a working feature, check or safety handling. A change that has to grow says why in its report and names what its new lines buy"""

# the words each refusal uses, which cmd_land, land_gate and drain_story write their messages from
DIRTY = "has uncommitted files"
NO_VALIDATE = "has no validation command"
WEAKENS = "this commit weakens a test"
SKIP_ADDED = "adds a skip"
OR_TRUE_ADDED = "adds || true to a test command"
UNPLANNED = "which no Creates line names"
GREW = "this story is meant to shrink the code"
NO_RUN_OUTPUT = "no line starting `Run output:`"

TESTS = ("Edit an existing test first. Add one only where a failure does harm (rule 4), as an assertion or a table row in the test that covers the "
         "function. A skill script, a scenario, a behavior change, a repo with no tests and an audit fix demand none on that ground alone. "
         "A test runner can run one group alone, compiling only what that group needs; a builder adds to a group or splits one it touches")

BROWSER = ("When a scenario needs a browser: none starts in your sandbox. Add a scenario's browser test to the repo's validation and commit it, so the run runs it and returns "
           "its failures. A repo's sandboxCheck runs after your commit and its failure and the files it writes come back to this session to commit. A file only a browser can make needs the script that makes it, committed first: that commit is not a partial story. A Chrome launch in the check passes --no-sandbox and opens only this repo's pages. A test that commits browser-measured values prints them when they differ, and you write them in the next fix round. "
           "A Chromium launch a test or script makes passes --use-mock-keychain and --password-store=basic, so no keychain dialog waits for someone at the screen")
PROFILE = "--user-data-dir"
KEYCHAIN_FLAGS = "--use-mock-keychain and --password-store=basic"
LAUNCH_SUFFIXES = (".sh", ".py", ".js", ".mjs", ".cjs", ".ts")  # the files that can launch a browser; documents only describe one


def unmocked(text: str) -> bool:
    """Whether a file's text launches Chromium with --user-data-dir and never passes --use-mock-keychain."""
    return PROFILE in text and "--use-mock-keychain" not in text and re.search(r"chrom", text, re.I) is not None

BLOAT = ("an assertion on text no code prints", "a test that repeats another test's guard", "an assertion that pins prose and not behavior",
         "a parameter only a test passes", "a test in another module's file", "a block copied from another function",
         "a docstring that repeats the function name", "a story number in code")

BUILD_TAIL = f"""These refuse your work, in these words:
- "{DIRTY}": commit by explicit path or remove them
- "{NO_VALIDATE}"
- "{WEAKENS}": it "{SKIP_ADDED}", "{OR_TRUE_ADDED}" or changes a box, snapshot, golden or baseline file no Files area names as the expected result it is checked against (naming the drawing it is measured from grants its box file, and a box file is held only in a repo that tracks a mockup or mockups folder). Deleting a test or an assertion is never refused
- "{UNPLANNED}": a new file needs a `Creates:` line and its Fit reason; a renamed file, a new test file, a new test helper and a binary font or raster image (woff, png) need none; a script or svg does
- "{GREW}": a rewrite or shrink story removes more code and test lines than it adds
- "{NO_RUN_OUTPUT}": your report pastes the real output of the story's own test run on such a line, and for a removed name the output of a search that finds no trace of it
- "validate-failed": the repo's own validation did not pass. "rebase-conflict": the commit no longer applies to the branch it lands on
- The commit gates: "potential secret leak(s) found", "PII violation(s) found", "holds a personal address", "contain an identifier derived from git authors", "archive or temporary file(s) cannot be committed", "the skill portability check failed" and "suite check NAME failed" for each of the repo's own checks
- The commit message gate: "the commit message names no story", "no such story", "the message names another repo" and "a co-author line is not in the standard form\""""

READ = f"""Your stage is the read. Check that the diff does what the story's scenarios say, breaks nothing and keeps the rules. Report a miss only when you can name its file.
- Tests: {TESTS}. A test added or missing against this is a finding, and so is one that asserts what the code did, not what the story says
- A finding too: each added line that is {"; ".join(BLOAT)}; a function, command, job, setting or state file that repeats an existing one and leaves it, unless a `Deletes:` line says why; and an edit outside the Files area whose commit message names no scenario only it can meet. Size alone is none, and neither is merging tests, moving or renaming files, removing uncalled code or updating a test or caller of changed code
- A wording or removal scenario that a live command proves needs no test
- A line added to docs/AUDIT-ACCEPTED.md accepts only a row already accepted in the function's old file, or a reason that holds against the code
- A finding too: a change to a feature of a repo where it applies that leaves out the diagram or feature list. {MAP_RULE}
- Never report style, ask to cut a safety check or ask for a document, link or docstring the code does not need
- A finding too, in the diff: {CONFIG_RULE}
- Open the file when the diff cannot settle a point, or was cut: a doubt you did not check is no finding"""

AUDIT = f"""Your stage is the audit.
- The system map lists each job with every place that does it
- File one rewrite for each scattered job, holding its findings, with no patch story beside it
- A missing document and a feature the goal only implies are notes, but a missing or stale diagram or feature list is a finding, and the audit writes both in the system map. {MAP_RULE}
- A new file needs a written reason
- A document or diagram that no longer matches the code is a finding
- A finding too, in existing code, with the project's config as the fix: {CONFIG_RULE}. Values or blocks repeated across files are one finding with one shared place as the fix, personal or not
- Tests: {TESTS}"""

STAGES = {"read": READ, "audit": AUDIT}


def rules_section(heading: str, repo=None) -> str:
    """The bullets under `## heading` of the project's docs/BUILDER-RULES.md, or this repo's copy where the project has none."""
    path = Path(repo or OC_ROOT) / RULES_FILE
    text = (path if path.is_file() else OC_ROOT / RULES_FILE).read_text(encoding="utf-8")
    return re.search(rf"^## {heading}\n\n(.*?)(?:\n\n## |\Z)", text, re.M | re.S).group(1).strip()


def build_stage(repo=None) -> str:
    """The build stage: the file's Build bullets, then the tests and bloat rules and the refusals the gates print."""
    return (f"Your stage is the build.\n- Reproduce a fault with the story's Reproduced command before changing code, name the cause, and run the command again after the fix\n{rules_section('Build', repo)}\n- Code for any user: {CONFIG_RULE}\n- Tests: {TESTS}\n- {BROWSER}\n- Avoid: {'; '.join(BLOAT)}\n{BUILD_TAIL}")


def text(stage: str, repo=None) -> str:
    """The five rules and the stage's own section."""
    return f"{RULES}\n\n{build_stage(repo) if stage == 'build' else STAGES[stage]}"


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in (*STAGES, "build"):
        sys.exit("usage: standard.py build|read|audit")
    print(text(sys.argv[1]))
