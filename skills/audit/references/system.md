# Whole target

The default route: a repo, a suite or a system read end to end.

## Before reading

1. State what the target is meant to be, from the README's first lines and the entry skill, and check it against the code
2. Count the files and lines per folder:

```bash
git ls-files | wc -l
git ls-files -z | xargs -0 wc -l 2>/dev/null | awk '$2 != "total" {n += $1} END {print n}'
for d in $(git ls-files | cut -d/ -f1 | sort -u); do printf "%-30s %5s files %7s lines\n" "$d" "$(git ls-files "$d" | wc -l)" "$(git ls-files "$d" | xargs cat 2>/dev/null | wc -l)"; done
```

3. Measure what loads: the `CLAUDE.md` chain and its imports, and each skill's description and body
4. Run `python3 "$OC/skills/audit/scripts/portability.py" <target>`, and hand its rows to the docs and self-containment readers
5. A reader judges the sweep rows and does not search for them again
6. Run the old-version scan in `references/leftovers.md` (step 2), and give its lines to the readers with the batch
7. The audit session runs the mutation that moves each `edge` row's cutoff in a scratch copy, within the cap of 10 mutations and only while `load_guard.py` prints `mutations: yes`, and files a row whose mutation no test fails as a finding

## The reviewer brief

Give each reader this brief, one reader per batch from `python3 $OC/skills/audit/scripts/audit_ledger.py --batches`, run in waves as step 3 of the procedure says until no batch is left.

> You are auditing one slice of `<target>`, line by line. Make no edits.
>
> The target is meant to be: `<one sentence>`. Your slice is this batch: `<the batch's files>`. Read every line of every file in full, and name any file you did not finish.
>
> Apply the twelve lenses in `<path to lenses.md>`, and verify each finding against the code before you report it. Check every count, exit code, and always, only or never claim against the code. Compare each test's name with what it asserts, name each test that touches the real home, `gh` or a system command, and check that each status tag lands in its matching tally. Use step 3 of `<path to leftovers.md>` for the old-version kinds. Read `<path to VOICE.md>` first.
>
> Report only defects with evidence, of every kind: bugs, over-engineering, inefficiency, dead code, optimization, missing, stale or wrong documentation, and functionality gaps. Return a ranked list, each with an id prefixed with its batch (B2-R1, B2-R2 and so on), the lens, `file:line`, the defect in one sentence, the command or code that proves it and the smallest fix. Then add a second list headed "Simplify": every file, function, export, flag, config key, test or gate in your slice that could be deleted, merged, shrunk or replaced by a standard tool with the same behavior, each with the lines it removes and the evidence of use. Name any non-test file over 400 lines and say whether it should split. Then one map row per folder in your slice: the folder, what it does in one sentence, and the test files that run its code (or "none"). Then list your clean files and your totals of files and lines read. Keep it under 1,500 words. The lead re-checks your claims, so cite the exact line and command. Read only: do not run tests, scratch repos or mutations. For a suspected bug or a test that cannot fail, cite the file and line and the one command the lead should run. Each duplicate-test claim names the other test's covering assertion. List each cutoff no test reaches, with the mutation that proves it, for the lead to run.

## After the reviewers return

- Re-check the biggest claims yourself and drop any that do not reproduce
- Merge duplicates across readers, and add findings only visible across areas, such as one rule in two areas. An audit split across sessions does this with `python3 $OC/skills/audit/scripts/findings.py cross`, as "A chunked audit" in `SKILL.md` describes
- Judge the shape, which no reviewer sees from one slice: name each small skill that its nearest neighbor could absorb, and what a core with add-ons off by default would hold. For every gate, check, rule and audit, name what it produces, the file that enforces it and any other part that does the same job; a rule with no enforcing file, or two parts with one job, is a finding in "Engine parts to cut or merge" and is filed
- Write each lens's opening sentence for the owner before its table: what the lens's findings mean and the next step, in one or two sentences
- Run the cut pass in `cut.md` on the whole target in the same run, and file every cut it confirms. Its rows fill the Cuts and simplifications section, which ends with the measured ceiling
- A finding that proposes cutting a test names the kept test that makes the same assertion. Its mutation check (`SKILL.md` step 4) must show that kept test fails on what the cut test caught. A cut with no kept test named is dropped, and one whose check cannot run within the cap of 10 mutations goes to the owner as one yes or no question

## The system map

`docs/SYSTEM-MAP.md` is the record of how the system works, so a later question is answered from it, never from a fresh read.

- One table, one row per folder from the "Before reading" count: `| Folder | What it does | Guarded by |`, with the test files from each reader's map row, or "none"
- The audit session writes the table from the readers' map rows. It rewrites only the rows of folders with a file in `audit_ledger.py --pending` and keeps every other row as it was. A folder that no longer exists loses its row
- Each row is one sentence for "What it does", with no line-by-line commentary

## Filing

Build a ledger first: one row per finding and per "Simplify" item (each cut), each with its issue number, before the report goes out. One epic named for the result, such as "Every job has one home", that lists the cut stories and carries no bare line figure. File each cut as a story that names the files and callers, describes the behavior that must keep working, and gives a re-runnable command that shows the state before and after the cut. One story per cut, or bundle small cuts of one kind into one story. Each holds at most 5 files and names the open stories that share one (`SKILL.md` step 6). Order them so deletions land before the docs and voice work that would otherwise rewrite text about to go. The audit posts the size reached against the goal as a comment on the epic.

## Chunked commands

A chunked audit runs its ledger through these commands, none with a model call. Each prints its counts and seconds.

- `python3 $OC/skills/audit/scripts/findings.py LEDGER report --brief --session S --epic N`: prints the verifier's brief that each fresh reader gets with its claim: the repeat rule with the epic's issue range, the owner-held kinds, the reading-only rule and the filed list
- `python3 $OC/skills/audit/scripts/findings.py LEDGER verdicts --from FILE --claims DIR --session S`: reads `ID | status | P | what I ran | smallest fix` lines, where each ID carries its batch (`B2-R1`), with each claim in `DIR/ID.txt`, and records each verdict from a fresh reader. Run it once per wave, with that wave's verdicts in one FILE, before the next wave starts
