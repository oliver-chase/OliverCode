# The twelve lenses

Every audit applies all twelve, with the documents and old-version checks below in each. State each lens's result, including "checked, nothing found" with what was checked.

## 1. Autonomy and user flow

A person who has never seen the target gets from download to a first result by talking, without knowing a command, a subcommand or a config key.

- Walk the real first run on a clean checkout: copy it into a temp folder with a fresh `HOME`, then follow only what the README and the entry skill say
- Walk it as three people: a new solo user, a forked user and a user updating from an older version. For each, list every documented feature that person cannot reach by talking, with the step where they stop
- The entry point asks where the person is and skips what does not apply
- Walk each missing prerequisite step by step: what it is, why, what it costs, and the clicks or command the agent runs
- A step that tells the person to run a command, edit a file or set a key is a finding, and so is a dead end where one step's output has no next step
- Every question that offers a default shows the bring-your-own choice, and every result names where it landed

## 2. Self-containment

The target runs on a clean machine with no owner paths, no other repo and no owner data.

- Grep shipped files for absolute paths, `$HOME`, `../` out of the target and names of other repos
- Build the owner's identifiers from the target's own evidence: the git remote owner and authors (`git log --format='%an %ae' | sort -u`), names and IDs in config, data and example files, brand colors and fonts, and the product or niche the examples assume. Grep every shipped file for each. A hit outside an example file is a finding, and so is a default that is one owner's choice, such as a niche, color or store name
- Every example value is an obvious placeholder, such as `my-shop`, `123` or `#000000`. A real-looking name, ID or color named once as "such as" is the leak a name list never catches
- Copy the target alone into an empty folder and run its main entry. A missing file or unset key is a finding
- `portability.py` prints a `needs-olivercode` or `runs-olivercode` row for code that needs OliverCode, in a personal repo too. Its repair keeps the behavior: product code gets a copy the repo owns, or a rewrite where a copy cannot work; an extension is marked `runs-olivercode`, moves to the places `docs/REFERENCE.md` lists or to an `olivercode` command, and keeps a part no place covers under its own accepted row. Prove it with one command whose result is the same before and after, the second run with no OliverCode on the computer; code whose result cannot be shown, such as a live account, stays as it is and the story says what the owner must check

## 3. Accuracy

Every claim is checked against the code, and the code wins.

- Run, list or read every path, command, flag, count and behavior a doc or skill names, and name any two files that state one fact differently
- Each bug carries its failure scenario and a repro that the audit session ran
- Each closed issue the scope cites has a commit, and the fix is in the code today. An issue closed as not planned (`gh issue list --state closed --json number,stateReason`) is a decision: read its closing comment and report the reason, and report a defect only where the board or docs still claim the feature
- A check that can never fail, and a test that stays green with the code it guards removed, are findings. The audit session proves it in the Read step by removing the guard in a scratch copy and watching that one test, then restoring it
- The audit session runs three probes in a scratch copy of the target, and a probe that gets through is a finding: run each gate with its runner or input missing and check it fails closed; feed each command guard a heredoc, `-C`, `--tags`, the `function` keyword and an env prefix and check it still blocks; feed each state reader two repos with one story number and check their state stays apart

## 4. One home per concept

- The same rule, list, schema, command chain or explanation in two or more files. Name the one home and where each copy points
- Near-duplicates a byte check misses: a reworded rule, two functions doing one job, two tests covering one behavior
- Competing standards: a second writing, style, layout or process rule beside the one that owns it
- A copy that a self-contained part needs is kept when a recorded reason and a check that keeps the copies identical both exist

## 5. Over-engineering and unused parts

- Code, config keys, flags, gates, templates, docs and whole skills that nothing uses. Grep the whole target for each name, including shell calls and same-folder imports. A reference only from its own test does not count
- **One-caller wrapper.** A function whose body only forwards to one other function, and that has one caller, is a finding: name it, the function it forwards to and its caller. Grep the whole target for its name to count callers, then inline it at the caller
- A mechanism bigger than its job: a mode no one selects, a baseline that never drops, a gate that cannot name the defect it prevents, a menu no real user takes, a workaround for a problem that no longer exists (rerun the problem to check), or a skill that fires on nothing a person says
- Data bloat: a file per day, week or run, or a readings file that never rolls up (skill-creation rule 14)
- **Broken-up feature.** One feature spread over many files, functions, settings, tests or documents that a reader has to join up. Report it once, naming its files; its parts are never filed one at a time
- **Protections are never cut.** A finding that would delete input validation, data-loss error handling, a security check or an accessibility attribute is never filed
- **Shortcuts are decisions.** A comment `shortcut: <limit>, <when to upgrade>` is a recorded decision. `python3 $OC/skills/audit/scripts/sweep.py` lists it in a debt section, and this lens does not report it as over-engineering

**Usage evidence.** A named cut request runs `cut.md`. For each command, scheduler, gate, flag, setting or skill ask "has it ever run?" and record evidence a person could check: an installed job (`ls ~/Library/LaunchAgents`, `crontab -l`), a state or log file, a registered repo, a commit or release that used it, or a nonzero count in a log. A part referenced only by docs, its own tests or an unfilled registry entry counts as unused. Then check these:

- **Setting no machine has on.** A settings file leaves a setting at its default and code runs only when it is set: report the setting, the lines of code and tests behind it, and the owner's question, turn it on or remove it
- **Job that runs and changes nothing.** For each cleanup or repair step, count its logged runs and the runs that changed something. A step that ran while what it cleans kept growing is a finding: name the step, how often it ran, how often it changed something and what it left behind
- **Mechanism that rarely fires.** For each batch, retry, skip or other step that acts only on some of what it could act on, count its firings against its chances in the run log, such as batches landed against landed stories. A share under half is a finding: name the mechanism, the times it fired, the times it could have, the share and the log counted, then recommend fixing what stops it firing or removing it, with the lines of code and tests behind it. A mechanism that fires in most of its chances gets no finding
- **Line the log repeats.** A finding printed on most runs with the same text is a fix that does not work or a line nobody acts on: count the repeats and name which
- **Finding printed twice.** Two commands report the same fact in one run: name both places and the one that keeps it
- **Feature table.** A whole-target audit adds one table of its features, largest first, with lines of code, lines of tests, the last evidence of use and a keep, turn on or remove recommendation

**Forced tests.** Anything that demands a test the test rule does not is a P1 finding, and so is a repo whose test lines near or pass its code lines. Report both counts and the tests to cut.

**Test necessity.** A test is kept only when its failure does harm (rule 4). Report, per module, tests of counts, totals or exact message wording, one behavior tested twice, tests of process tooling that cover no product behavior and tests no mutation fails (mutate a scratch copy, never the repo). Give tests per 100 code lines and a cut list in lines, each entry a `FILE::test` with the kept test that proves the same. A test is cut only when the break screen (`cut.md` step 7) lists it: kept tests catch every break it catches. Name each helper only the cut test uses. A file whose tests differ only in inputs gets a table conversion story.
- The break screen lists a test beside a covering one, naming the kept test and the break it catches. A test asserting other than the story, doc or name says is edited to say it. A test guarding a refusal, gate, owner question, data loss, security check or accessibility attribute is kept, with every assertion, whatever the screen lists

**Existing tools.** For each mechanism that distributes or enforces rules, name the standard tool that does the same job (pre-commit framework, lefthook, a global `core.hooksPath`, GitHub rulesets, a package manager) and why it is or is not used.

## 6. Cost in use, in tokens and runtime

- Always-loaded text: every `CLAUDE.md` in the chain, its imports and every skill description. Count characters, and estimate tokens at four characters each
- Per-trigger text: each skill body and the references a route loads. A route that loads a file it does not use is a finding, and so are two skills or files that load overlapping content for one task
- Runtime of hooks and scripts that run on every session, tool call or stop: time them
- Inefficiency: work repeated across calls, a read or API call that could be cached or batched, a loop a standard tool replaces, and a task a cheaper model does as well
- Prose that re-explains what a script prints, and steps a script could do. Rewrite loaded text to the fewest words that keep the rule
- Growth on disk: each file or folder the code writes (an appended log, a state file, a backup copy) needs a size cap, age limit, summary or retention entry that removes it. A writer with none is a finding naming the path and the smallest bound. A copy made aside is a finding unless git can undo the change, and it keeps one copy, replaced each time, never a pile

## 7. Voice

`VOICE.md` is the only writing standard. Read it first, then check every text a person reads. A comment or test name is never filed as a finding on its own. Any comment, docstring, document or message a builder or audit writes or rewrites follows VOICE.md.

- Run `python3 $OC/skills/audit/scripts/fleet_check.py <target>` for the mechanical kinds with their file and line, and read the text for the rest
- Count violations by kind: contrast framing, fragments, filler openings, process history in reader text, curly quotes, Title Case headings, trailing periods on bullets
- Name every file that sets writing rules of its own. A self-contained suite's byte-identical copy of `VOICE.md` is the same standard

## 8. Documentation coverage

The target has a documentation repository, and what it says is true today.

- Whole tool: the README states what it is, who it is for, how to install it, the first result and where everything lives. A layout doc names every top-level folder, and each decision is recorded where it was made
- Every part (each skill, agent, command, gate, hook, script and config file) has one entry stating its job, how it starts (trigger phrase, command or hook event), what it reads and writes, the files it owns, how it fails and how to recover. A skill carries its entry in its own `SKILL.md` and references
- A hand-written entry that is wrong is an accuracy finding

## 9. Functionality gaps

- For each job the README promises, an entry point exists and a failure says what to do next
- A manual step a script could do, a dead end and an error with no recovery
- Extend what exists before adding anything. Each gap story names what it extends or replaces, whether it is core or an add-on, and its net lines and always-loaded tokens. A gap that costs more than it saves is an owner decision

## 10. Portability and sharing

Decide first whether the target should be shareable, from what it is, and record the verdict with its reason in the README or `<target>/docs/SHARING.md`. Never assume.

- **Portable** is the default for a tool, framework, skill or template meant to run for someone else. It is done when a stranger can clone it, run its first step by talking, and find no owner data, secrets or personal addresses in the tree or the history
- **Personal** fits a target built on the owner's own accounts, data or life, such as Apple Notes or Photos skills, family records or a private deployment. State why it should not be shared, and still keep secrets and owner data out of git and out of anything that leaves the machine
- **Portable after fixes** is a portable target with blockers, each one a story. Say which verdict you reached and why, and let the owner overturn it
- Run `python3 $OC/skills/audit/scripts/portability.py <target>`. It lists tracked secret files, home paths, owner identities in the tree, personal emails and secret-shaped values in the history, and a missing license, README or `.gitignore` entry, then what stops each skill working for someone else, with the fix. `--skills` checks a skill folder or a folder of skills alone. A company name that a skill's org config holds, found in its code or text, is an `org-name` blocker, filed as a story; a `note` row means no name was known, so the check had nothing to look for and the verdict says so
- Commits: every author and committer address is a noreply or project address. History that holds a secret or owner data gets an owner-decision story, since removing it rewrites shared history (`git filter-repo`), and the credential is revoked first. Keep any file that names a personal address out of the tree
- Settings: a private repo meant to be shared names the steps to publish it, and a public repo has a license and a security contact

## 11. Leftovers: old versions

Code, config, docs and tests that still serve a replaced version. A path a later story took over is read in `cut.md`.

- Run `python3 "$OC/scripts/lib/repo_checks.py" legacy <target>`: each code line serving a replaced version, with its file, line, kind and the `#story` or commit it cites, or "none cited". A scan that errors stops the audit and the report names it. The scan reads code only, so the reader covers docs and tests
- Six kinds: an old format still read or written; a removed command, flag or option still named or handled; a deprecated name still accepted; a fallback for a record that lacks a newer key; a mode kept only for the previous behavior; a doc or test that describes a replaced design
- Keep what still serves someone: a fallback for a record a user may still hold, and a mode a live caller still selects, are not leftovers (name the record or caller). A protection (lens 5) is never filed
- A finding names its replacement; the story gives a command that shows the old version before the removal and its absence after

- Each finding names the old version, its replacement (the `#story` or commit it cites, or "none cited") and the smallest removal

## 12. Script candidates

A step where the same fixed input always gets the same checkable answer is a script candidate.

- Each candidate names its `file:line`, the step, and the check that would prove it: the command that gives the same answer for every input
- A candidate whose script would add more code than the step removes, or that covers input that varies, is dropped. The report gives the kept and dropped counts, and a dropped candidate is never filed

## Documents

Every document in scope, checked against what it describes; the code decides. Trust live code and config, tool output, git history, the backlog's live state, then docs. A doc with dates, status labels or line numbers is no more likely to be right.

- Read first the docs untouched while their area changed often: `git ls-files '*.md'` with each `git log -1 --format=%ad -- FILE`, against `git log --oneline -20`
- Read each doc in full and check each claim against its source: a command or flag against `--help` or the argument parser, a path against the tree, a count against the command that counts it, an env var against the example env file and its reader, a schedule against the scheduler config, a CI step against the workflow, an issue number against the issue, a status against the code and backlog
- Grep each key fact across all docs: the same fact in two files is a finding even when both agree today. Each fact gets one home and the others point to it; before merging or removing a doc, grep code, scripts, CI and templates for its path
- Before recommending a deletion, make the cut in a scratch edit and search the remaining docs for each command, flag, path and rule it names; a fact that appears nowhere else stays
- Leave alone a dated log or evidence entry (fix only live links), and an example, fixture or template that breaks a rule on purpose

## Recent commits

For a target of "this session's work" or a commit range, cover the whole range: `git log --oneline <base>..HEAD`, where the base is the session's first commit, and only this session's commits when others share the repo. The audit session reviews a diff under 3,000 changed lines, one `sonnet` reviewer a larger one, each reading the full diff of a file with its surrounding code.

- Hunt in order: correctness (logic, missing-file and empty handling, races, references a rename broke), security (injection, scope leaks, secrets in the diff, a guard that fails open), regressions (what the old code did that the new drops), and what local tests cannot exercise, marked "passes locally, unverified on the real deploy"
- Look for duplicated functions and helpers nothing calls that the session's changes made redundant
- This target fixes its findings before the commit, each with its own live check; a fix that would change intended behavior is filed with the reason. Delete legacy the review finds once nothing references it
- Where the repo names a backlog, check each closed issue: the cited paths say what the close claims, the commit exists and the fix is in the code today
