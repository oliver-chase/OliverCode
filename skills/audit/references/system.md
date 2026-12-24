# Whole target

The default route: a repo, a suite or a system read end to end.

## Before reading

The driver's first step, `map`, includes the map and the history below, for the whole-target
route. `findings.py`'s `step` refuses to record a later step until it is recorded.

1. **The map.** State the purpose: the one output the target exists to produce (a workbook for a skill
   suite, a command's result or contract for a codebase, the owner's journeys of filing, draining,
   landing, auditing and health for OliverCode). List each journey and the feature or file that serves
   it, from the README's first lines and the entry skill, checked against the code
2. **The history**, from the target's own git log, needing no new tool:

```bash
git log --oneline | tail -20          # what the first commits set out to do
git log --stat -- <area> | head -200  # read per folder, to find the areas that grew fastest
git log --follow -- <file>            # a function patched three or more times, or a path a later feature took over
```

   Record what each area is now, the areas that grew fastest, each function patched three or more
   times, and each path a later feature took over and left in place
3. **The outcome.** A ledger step of its own, run with `findings.py LEDGER step --session S --step outcome` right after
   `map`. Read the target's docs/PRODUCT.md: the goal and the metric it names. When the file does not
   exist, the step tests the purpose the map states (step 1) in place of the goal, and adds one P2
   finding, `findings.py LEDGER add --lens "documentation coverage" --priority P2 --where docs/PRODUCT.md`,
   whose defect names the missing goal. Run what the metric names, or with no docs/PRODUCT.md what the
   stated purpose's output is (a command, a count, a report already in the target), against the target
   for the live figure, never a guess, and compare it with the goal or the purpose. When the target misses
   it, file one finding with `findings.py LEDGER add --kind strategic`, citing the live figure and the gap
   as its evidence; `add` refuses a strategic finding with no figure in its evidence
4. Count the files and lines per folder:

```bash
git ls-files | wc -l
git ls-files -z | xargs -0 wc -l 2>/dev/null | awk '$2 != "total" {n += $1} END {print n}'
for d in $(git ls-files | cut -d/ -f1 | sort -u); do printf "%-30s %5s files %7s lines\n" "$d" "$(git ls-files "$d" | wc -l)" "$(git ls-files "$d" | xargs cat 2>/dev/null | wc -l)"; done
```

5. Measure what loads: the `CLAUDE.md` chain and its imports, and each skill's description and body
6. Run `python3 "$OC/skills/audit/scripts/portability.py" <target>`, and hand its rows to the docs and self-containment readers
7. A reader judges the sweep rows and does not search for them again
8. Run the old-version scan in `references/leftovers.md` (step 2), and give its lines to the readers with the batch
9. The audit session runs mutations in a scratch copy, only while `load_guard.py` prints `mutations: yes`, and stops at 10 runs in all. It runs the `fail-open` rows first: it removes each row's gate and runs the test that covers it; a test that fails records the row as protected, and a gate no test covers, or whose test still passes, is filed as an unprotected gate. Then it runs the `edge` rows rule 4 covers: it moves each cutoff, and files a row whose mutation no test fails as a finding

## The reviewer brief

Give each reader this brief, one reader per batch from `python3 $OC/skills/audit/scripts/audit_ledger.py <target> --batches 3000`, run in waves as the procedure's `read` step says until no batch is left.

> You are auditing one slice of `<target>`, line by line. Make no edits.
>
> <what `python3 $OC/scripts/lib/standard.py audit` prints, pasted whole>
>
> The target is meant to be: `<one sentence>`. Your slice is this batch: `<the batch's files>`. Read every line of every file in full, and name any file you did not finish.
>
> Apply the twelve lenses in `<path to lenses.md>`, and verify each finding against the code before you report it. Check every count, exit code, and always, only or never claim against the code. Compare each test's name with what it asserts, name each test that touches the real home, `gh` or a system command. Use step 3 of `<path to leftovers.md>` for the old-version kinds. Read `<path to VOICE.md>` first.
>
> Report only defects with evidence, of every kind: bugs, over-engineering, inefficiency, dead code, optimization, missing, stale or wrong documentation, and functionality gaps. Return a ranked list, each with an id prefixed with its batch (B2-R1, B2-R2 and so on), the lens, `file:line`, the defect in one sentence, the command or code that proves it and the smallest fix. Then add a second list headed "Simplify": every file, function, export, flag, config key, test or gate in your slice that could be deleted, merged, shrunk or replaced by a standard tool with the same behavior, each with the lines it removes and the evidence of use. Then one map row per job in your slice: the job, what it does in one sentence, every file that does it, and the test files that run it (or "none"). Then list your clean files and your totals of files and lines read. Keep it under 1,500 words. The lead re-checks your claims, so cite the exact line and command. Read only: do not run tests, scratch repos or mutations. For a suspected bug or a test that cannot fail, cite the file and line and the one command the lead should run. Each duplicate-test claim names the other test's covering assertion. List each cutoff that rule 4 covers and no test reaches, with the mutation that proves it, for the lead to run.

## After the reviewers return

- Re-check the biggest claims yourself and drop any that do not reproduce
- Merge duplicates across readers, and add findings only visible across areas, such as one rule in two areas. An audit split across sessions has `findings.py` do this when it files, as "A chunked audit" in `SKILL.md` describes
- Run the cut pass in `cut.md` on the whole target in the same run, and put every cut it confirms in its job's story. Each confirmed cut appears in the report's "Removed and cut" section
- A finding that proposes cutting a test names the kept test that makes the same assertion. Its mutation check (the procedure's `read` step) must show that kept test fails on what the cut test caught. A cut with no kept test named is dropped, and one whose check cannot run within the cap of 10 mutations goes to the owner as one yes or no question

## The target design

From the map, the history and the readers' findings, name the system built today for the same journeys: its
modules, commands and shared data. Judge the shape, which no reviewer sees from one slice: name each small
skill that its nearest neighbor could absorb, and what a core with add-ons off by default would hold. For
every gate, check, rule and audit, name what it produces, the file that enforces it and any other part that
does the same job.

Mark every current module, including a gate or rule with no enforcing file or a part that duplicates
another's job, with exactly one label:

- **Keep.** It serves a journey as it is
- **Merge into NAME.** Another module does its job; NAME is the module it joins
- **Delete.** No journey reaches it

Give each module exactly one of these as a `--design` row (`findings.py stories --design`). A delete or
merge row names, in plain words, what it is, the evidence that shows it unused or duplicated, who or what
loses it, and what replaces it; `stories` refuses a row without them, and the report's "Removed and cut"
section lists each one with its story. State the order to migrate in, so a keep never waits on a delete.

Judge how the modules connect from the sweep's `import-loop`, `upward-import`, `tool-spread` and `long-function` rows. Write a verdict (sound, weak or tangled), the rows that are the evidence, and the order to untangle: break each loop first, then each upward import, then one home for a tool run from many files, then split a long function. Put it in `docs/SYSTEM-MAP.md` under `## Architecture`, in three short parts the owner reads: what is sound, what is wrong, and what it costs the owner. Each structural finding gets one story like any finding. A target with no code skips the section, and the report says so.

The audit session writes that section at the report step, when it rewrites `docs/SYSTEM-MAP.md`, before `report --full`. For a target with code the section also holds the architect role's five parts, each labelled with its name: **Today**, **Existing candidates**, **Options**, **Recommendation** and **Measure**. `report --full` refuses the section when any one is missing.

Redesign the repo, not only its modules. Three more parts go in the same `## Architecture` section:

- **One home per job.** For each job the job table shows in more than one place, name the one home, list every place that moves there (code, tests, rules, guides, settings) and file the move as stages at size M or below. The last stage is not done until a command, named in the story, that lists the job's places finds only the home
- **Missing parts.** Check each journey for a part the repo lacks, such as a way to stop unattended work or one owner for saved data. Name the part, what its absence costs the owner today and what it would replace, and file it as a story in Backlog, as a finding with its own job
- **Tests.** For each module, say which behaviors its tests cover, which they cover twice and which not at all, and the test layout that stays. Each large test area (report item 7) gets a proposal with its line count, such as merge into a table, cut or keep with a reason, never a question to the owner

Every redesign story waits in Backlog until the owner moves it. A repo with no earlier audit, plan or map gets the same redesign in the same report as its findings.

A deletion or merge the design names becomes its own rewrite story, filed in Backlog and not "Ready", labelled
`held-in-backlog` so a heads-down pass never promotes it, with the Removed entry as its first lines
(`findings.py`'s `stories --design`); nothing is deleted until the owner moves it to Ready. A finding on a file the design marks delete or merge is held by that rewrite
story, and only a P0 there is filed on its own and gets one minimal, explicitly temporary patch
story naming the rewrite that will remove it.

## The system map

`docs/SYSTEM-MAP.md` is the record of how the system works, so a later question is answered from it, never
from a fresh read. It is also the map step's home: the purpose, the journeys and the history above are
written here first, before reading starts, and the job table below is filled in once the readers return,
so neither is written twice.

- One table, one row per job the target does: `| Job | What it does | Places | Guarded by |`. Places names every file that does the job, code, tests, rules, guides and settings, so a job done in more than one place shows
- The audit session writes the table from the readers' job rows. It rewrites only the rows with a file in `audit_ledger.py --pending` and keeps every other row as it was. A job that no longer exists loses its row
- "What it does" is one sentence, with no line-by-line commentary
- A repo with code a person runs also gets, in the same file, a mermaid diagram of how a request or a run travels through it and a `## Features` table (`| Feature | What it does and how to use it |`). Write them when missing and correct them when they no longer match the code; a miss the audit does not fix is a finding. A repo of only content or settings gets neither

## Filing

Build a ledger first: one row per finding and per "Simplify" item (each cut), each with its job, before the report goes out. One epic named for the result, such as "Every job has one home", holds the rewrite stories (the procedure's `file` step) and carries no bare line figure.
