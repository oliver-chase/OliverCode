---
name: audit
description: "The one audit for anything: a repo, suite, skill family, docs, commit range or plan. Verifies each finding against the code, files one rewrite story per scattered job, and fixes only when asked to audit and fix. Trigger on 'audit this', 'QA this', 'review tonight's work', 'are the docs accurate', 'audit my skills', 'audit my Claude config', 'is this over-engineered', 'is this shareable', 'pressure test this plan', 'find leftovers', 'what's outdated', 'remove old versions', 'do a cut', 'what can we cut' or 'audit for cuts'."
---

# Audit

An audit tells the owner what a target is meant to be, what it is today and what to change, with every claim checked against the files. Every route runs the same procedure and writes the same report. The gate before "The report" below says whether a target goes past the report, and the to-done phase is `references/done.md`. Script paths start at `$OC/skills/audit/scripts`. It runs alone, and filing needs the backlog skill beside it.

## Opening message

Send this first, in one turn, exactly as written, with no other line. A request that names its target (a repo, skill, skills or docs folder, commit range or plan file) skips it and audits that target.

> I read every line of what you point me at, check it against twelve lenses, the design lens and test necessity (autonomy and user flow, self-containment, accuracy, one home per concept, over-engineering and unused parts, cost in use, voice, documentation coverage, functionality gaps, portability and sharing, old versions, script candidates), verify each finding, and file one rewrite story per scattered job in your backlog, plus one for each broken thing no rewrite holds. Say "audit and fix" and I build them too.
>
> You can answer in any of these ways:
> 1. Say "audit this" inside a repo, and I will audit the whole repo.
> 2. Name a skill, a family of skills or a folder of docs, and I will audit that.
> 3. Ask me to review the work this session just did, and I will audit its commits before they close.
> 4. Give me a plan file, and I will test its claims before anyone runs it.

## Routes

Load the file of the route the request names. A request that fits two routes runs the wider one.

| The request names | Route | Load |
|---|---|---|
| A repo, a suite, a system, or nothing ("audit this") | Whole target; to done only on "audit and fix" | `references/system.md` |
| A skill, a skill family or a skills folder | Skills | `references/skills.md` |
| The Claude config (`~/.claude`) | Skills, then Docs | `references/skills.md`, `references/docs.md` |
| The docs, a README, or "are these accurate" | Docs | `references/docs.md` |
| This session's work, a commit range, "QA this" | Changes | `references/changes.md` |
| A plan file, or a plan about to run | Plan | `references/plan.md` |
| "Find leftovers", "what's outdated" or "remove old versions" | Leftovers: old versions and script candidates | `references/leftovers.md` |
| "Do a cut", "what can we cut" or "audit for cuts" | Cut pass, in any git repo | `references/cut.md` |
| "Security audit" | Security: proven boundary crossings only | `references/security.md` |

The whole-target, skills, docs, changes and leftovers routes also load `references/lenses.md`, and the whole-target route also loads `references/leftovers.md` and `references/cut.md`. The plan and security routes load neither. A target with a user interface also loads `references/frontend-ux.md`.

## The procedure

Run `python3 $OC/scripts/lib/standard.py audit` first and follow what it prints through every step.

1. **Scope.** Pick the read before anything else. With no ledger yet, `--pending` says so, and the audit reads every file with no question. With a ledger and no stated depth, send one question after the opening message and wait: "Read the N files changed since the last audit, or all M files? I recommend the N files." Take N and M from `python3 $OC/skills/audit/scripts/audit_ledger.py <target> --pending` and `--pending --all`. A stated depth skips the question: "audit everything", "the whole repo" or "ignore the ledger" runs `--pending --all`, and "only what changed" runs `--pending`. The list it prints is the read contract. The report's first line names the mode: "reading all M files at the owner's request" for `--all`, else "reading N of M files, the rest unchanged since the last audit".
2. **Sweep.** Run `python3 $OC/skills/audit/scripts/sweep.py <target>` and `python3 $OC/skills/audit/scripts/fleet_check.py --time <target>`. They find unused code, orphan files and voice violations with no model, and their rows are candidates to judge. Run `python3 $OC/skills/audit/scripts/cut_measure.py <target>` too: it prints each test file's size, repeats, text-only and document-reading tests, net new tests per commit and burst modules. Its `--map` flag runs every test, so the audit's two test runs are the `== Tests` line that `fleet_check.py` prints and the `cut_measure.py <target> --map` run.
3. **Read every line, in waves.** For small scopes the audit session reads alone; for larger scopes it batches files and sends each batch to a reader in a wave, with each wave's verdicts saved before the next starts. Each reader only reads, no edits or tests, reads from `references/system.md`, and stops after 15 minutes; any unfinished file goes into a later batch. Before the next wave starts, run step 4 on each returned batch's findings, then mark the batch. A stopped audit resumes at the first unmarked batch. The report lists every finding once every batch is marked. An audit that runs out of budget ends with a Deferred line for every unread file. See `findings.py` docstring for the batching, reader limit and load guard commands.
4. **Verify.** Every candidate finding gets a verdict from a fresh reader briefed with the claim and code. The reader's job is to refute the claim by running evidence, checking claimed paths and commands, and running the guarded test. Verdicts are **confirmed** (survived refutation, kept with a priority), **unproven** (blocker found, not filed), or **rejected** (never filed again for unchanged files). In a chunked audit, verdicts are saved to `findings.py` with the commands and logic in its docstring; a single-session audit records verdicts in the report's Findings table. Only the audit session runs tests or mutations: one at a time on the guarded test file, at most 10 per audit, checking whether removed code breaks its test. A test cut's fix names the duplicate test, then the kept test, each as `FILE::test`, and it is confirmed only when its evidence shows the kept test failing once the guarded line is removed (`verdict --evidence` records the run); the story that cuts it names it on its `Removes tests:` line.
5. **Report** in the ten-heading order below (What it is, Goal, Size today, Findings, Cuts and simplifications, Outcomes, Added to the board, Read and unknown, Coverage, Engine parts to cut or merge), which `python3 $OC/skills/audit/scripts/check_report.py` enforces, written per `docs/VOICE.md` in the target repo or `~/.claude/VOICE.md`. On a whole repo, print the full report in the thread (what it is, size, findings, over-engineering, cuts, simplifications and the engine parts to cut or merge) before anything is filed or fixed
6. **File by job** via `backlog`: one epic and the rewrite stories. A job is scattered when several places that do it repeat each other, and no rewrite is filed without that evidence. Each story has a line starting `Rewrite:` that names the job, and names its files, its lines with tests and the command that shows behavior is unchanged, with no line target. Read the history first (`git log --stat -- FILES`), so the story names what past commits added in code and tests and the rewrite states each once. It keeps every behavior and joins small features that do one job. Every confirmed finding, P2 included, ends held: one a rewrite holds is recorded with `file --id F3 --issue N` so `stories` skips it, one dropped is recorded with `file --id F3 --reason TEXT`, and any other is filed on its own, with its evidence and a command that shows the problem before the fix and its absence after. A P2 about style, wording, a file split or length is dropped with its reason, never filed. On the whole-target route, a broken finding outside every rewrite skips its story when it names one file or two, states a fix a reader could write exactly, names a command that proves it, and touches no send gate, safety check, account or deletion: the audit applies the fix, runs that command and the repo's validation, posts the before-and-after evidence on the epic and lists it in Coverage against the epic. An owner decision is a story that names what it blocks. Map findings to the open stories of an earlier audit and file only what none covers. A chunked audit files its confirmed findings with `python3 $OC/skills/audit/scripts/findings.py LEDGER stories --epic N --session S` (`--dry-run` plans first). A story names each open story that shares one of its files and carries no line numbers. With "audit and fix", the drain starts once every story is filed (`references/done.md`).
7. **System map.** A whole-repo audit also rewrites `docs/SYSTEM-MAP.md` in the audit's worktree, per "The system map" in `references/system.md`. Run it before step 8, so the ledger and the map land in one commit
8. **Coverage check.** After the audit run `python3 $OC/skills/audit/scripts/audit_ledger.py <target> --mark FILE --findings N` with the files actually read and the finding count, which adds a dated run line. Run it from the audit's own story worktree: the ledger is written there and committed with the story, and the installed checkout is never written. List every finding and recommendation the report makes, each with the issue that holds it, or "Dropped:" and its reason. The report ends with this list as its ninth section, headed "Coverage", followed by the tenth, "Engine parts to cut or merge". A chunked audit prints the whole report with `python3 $OC/skills/audit/scripts/findings.py LEDGER report --full --session S --prose PROSE.json --target TARGET`, which builds the Findings, Added to the board and Coverage tables from the ledger and each issue's live state, and takes every other section from PROSE.json word for word. Then deliver the report once, as one formatted message in the thread and never as a file or a file copy: pipe it to `python3 $OC/skills/audit/scripts/check_report.py -` on stdin, adding `--repo <target>` on a whole repo so the check fails while any file is still pending, fix every line it prints and run it again, and print the message only when it prints `report: complete.`

## A chunked audit

An audit split across sessions stays one audit, run through `python3 $OC/skills/audit/scripts/findings.py` on one ledger, `~/.olivercode/audits/<owner>__<repo>/AUDIT-FINDINGS.json` (owner and repo from the target's `docs/backlog-config.json`). The ledger stays outside the repo, and after the `report --full` that prints the report, a dated record of that run is saved in `~/.olivercode/audits/<owner>__<repo>/runs/` with the commit, line count, and counts by lens and priority, so audits can be compared.

- **One coordinator.** The session that starts the audit runs `python3 $OC/skills/audit/scripts/findings.py LEDGER start --target T --coordinator <its session> --chunks a,b,c` and owns it to the final report. It alone runs `cross`, `file` and `report`, and it is the only session that files issues
- **One ledger and one scale.** Each chunk session records every finding with `python3 $OC/skills/audit/scripts/findings.py LEDGER add --chunk C` in the one schema (lens, priority, `file:line`, defect, evidence, fix and, when a rule is broken, `--rule`), then runs `done --chunk C`. Ids run F1, F2 across all chunks and every priority is P0, P1 or P2
- **A cross-cutting pass.** The coordinator runs `cross` as each chunk finishes; it waits only for a chunk that already holds a finding and is not yet done, so one batch's verdicts and filing go ahead while a later batch is still being read. It merges duplicates across chunks, keeps the higher priority, joins one rule broken in several chunks into one finding and lists each rule seen in one chunk for the coordinator to check in the others
- **One report.** The coordinator files each finding with `file --id F3 --issue N --session S`, then `report` prints one Findings table in one priority order for step 5

## Priorities

- **P0.** Data loss or a leak, a safety gate that can be bypassed, or a first use that fails
- **P1.** A wrong result, a broken command, a wrong document for a shipped part, or waste of 10% or more in size, tokens or time
- **P2.** Everything else. It gets a story like any finding, or the ledger records why it is dropped (`file --reason TEXT`); the report check fails a confirmed finding held by neither

Fix nothing during the audit itself. The exceptions: the whole-target route's step 6, which applies a small known fix in place of filing it (step 6 above), the whole-target route's to-done phase, which runs the stories in order (`references/done.md`), the changes route, which fixes its findings before the commit, and the plan route, which appends its findings to the plan. Every target stops at the report and the filed issues unless the owner says "audit and fix", and then the to-done phase starts (`references/done.md`).

## The report

A plan, docs or changes audit is small: its report is a findings list with each finding's `file:line`, evidence and fix, or "Checked, nothing found" with what was checked, and `python3 $OC/skills/audit/scripts/check_report.py - --route plan|docs|changes` checks only that the list is not empty. Every other audit prints these headings in this order, which `python3 $OC/skills/audit/scripts/check_report.py` enforces. A heading with nothing to say reads "Checked, nothing found" with what was checked.

1. **What it is.** What the target is meant to be and for whom, in one or two sentences, and its sharing verdict (portable, portable after fixes, or personal) with the reason
2. **Goal.** The result this audit aims at
3. **Size today.** The per-folder file and line counts from `references/system.md`, the verdict on whether it is the right size and the test runtime from step 2's fleet check Tests line. Only those two runs in step 2 run the tests. State what loads in every session and what loads on use
4. **Findings.** One table per lens (the twelve in `references/lenses.md`, the design lens and test necessity) with `file:line`, the evidence, the smallest fix and the issue that holds it, if any. Each lens opens with one or two plain sentences before its table, saying what its findings mean for the owner and what to do next; `python3 $OC/skills/audit/scripts/check_report.py` fails a lens with none
5. **Cuts and simplifications.** A table of every deletion, merge and tool swap: what goes, lines removed, feature kept, story, and the total against today's size. Each row references the rewrite story that holds it. Estimates are labeled. It names each rewrite candidate (a scattered job) with the evidence, ranked by the lines it could save. It ends with the measured ceiling in lines and percent and the size expected once every cut lands. A ceiling under 10% names a "Larger change:" story or "none filed" and why, and each test area `cut_measure.py` flags (300 or more lines, a fifth repeated) names its rewrite story or "tests stay" and why; `check_report.py --repo` fails otherwise
6. **Outcomes.** What the target is after the fixes, before and after in files, lines, skills and bytes, whether a new user reaches a result by talking, and whether the fixes reach the goal. When they only trim, name the structural move that would reach it
7. **Added to the board.** The epic and every story with number, title, priority, size, status and a Why column holding the finding in one sentence, then the open items that work against the goal for the owner to keep, defer or close
8. **Read and unknown.** What was read, what the ledger skipped, what the audit session re-checked and what could not be verified
9. **Coverage.** Each finding with the issue that holds it, or Dropped: and its reason
10. **Engine parts to cut or merge.** The parts of the engine to cut or merge, each with the issue that holds it. For an OliverCode checkout these are OliverCode's own parts; for another repo, that repo's own parts, never OliverCode's

## Rules

- An audit weighs over-engineering, dead code and tests that cannot fail as heavily as bugs, and keeps every used feature and safety check. A feature that nothing runs, tests only or mentions as planned goes, unless an open story plans to use it, it is a documented manual tool the owner runs by hand, or it is a safety check; the audit asks the owner when unsure. Each rewrite story says what it removes or merges, what behavior stays, and the command that shows both. The epic lists those stories in order and carries no bare line figure. The audit posts the size reached against the start as its own comment on the epic
- A finding is a defect with evidence. A style preference outside the voice, a hypothetical and a "consider" are not findings, and neither is the length of a file or function.
- A layout or design fix is judged by whether the composition holds up to realistic longer content, not only the sample shown: uniform margins, deliberate element placement and real slack for longer text
- An example or source file (a template, fixture, deck-copy example or transcript) may break a content rule on purpose, so it is never filed as a defect. Text a build copies into a finished document as written is output and keeps its rules
- Owner data in a shipped file is a finding even when no list of names exists: a person's or business's name, an ID, a color, a motif or a niche written as the default
- A question about how a job works starts from `docs/SYSTEM-MAP.md` when the target has one: its row says what the job does, where it is done and what guards it, and the answer reads code only for what the row omits, and says so
- Count each voice violation by kind and name the file of every competing writing rule. `python3 $OC/skills/audit/scripts/fleet_check.py` prints each violation it finds and every board difference from `shared/kanban-baseline.json`
