---
name: audit
description: "The one audit for anything: a repo, suite, skill family, docs, commit range or plan. Verifies each finding against the code, files every fix with a priority, and fixes them only when asked to audit and fix. Trigger on 'audit this', 'QA this', 'review tonight's work', 'are the docs accurate', 'audit my skills', 'audit my Claude config', 'is this over-engineered', 'is this shareable', 'pressure test this plan', 'find leftovers', 'what's outdated', 'remove old versions', 'do a cut', 'what can we cut' or 'audit for cuts'."
---

# Audit

An audit tells the owner what a target is meant to be, what it is today and what to change, with every claim checked against the files. Every route runs the same procedure and writes the same report, and a whole repo then goes on to step 9 unless the owner says "report only". Any other target stops at the report and the filed issues, and goes on to done (`references/done.md`) only on "audit and fix". Script paths start at `$OC/skills/audit/scripts`. It runs alone, and filing needs the backlog skill beside it.

## Opening message

Send this first, in one turn, exactly as written, with no other line. A request that names its target (a repo, skill, skills or docs folder, commit range or plan file) skips it and audits that target.

> I read every line of what you point me at, check it against twelve lenses, the design lens and test necessity (autonomy and user flow, self-containment, accuracy, one home per concept, over-engineering and unused parts, cost in use, voice, documentation coverage, functionality gaps, portability and sharing, old versions, script candidates), verify each finding, and file every one in your backlog with a priority. On a whole repo I fix them too, run them to zero and audit again. Say "report only" to stop at the filed issues.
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

1. **Scope.** Run `python3 $OC/skills/audit/scripts/audit_ledger.py <target> --pending`. It lists the files no earlier audit read, or that changed since, with a line total, and says so when there is no ledger yet. That list is the read contract and the report names it. Audit everything only for a first audit or when the owner asks.
2. **Sweep.** Run `python3 $OC/skills/audit/scripts/sweep.py <target>` and `python3 $OC/skills/audit/scripts/fleet_check.py --time <target>`. They find unused code, orphan files, oversized files and voice violations with no model, and their rows are candidates to judge. Run `python3 $OC/skills/audit/scripts/cut_measure.py <target>` too: it prints each test file's size, repeats, text-only and document-reading tests, net new tests per commit and burst modules. The `== Tests` line that `fleet_check.py` prints is the audit's one test run.
3. **Read every line, in waves.** The audit session reads a scope of 3,000 lines or fewer itself with no agents, and a repo that size finishes in ten minutes. A larger scope runs `python3 $OC/skills/audit/scripts/audit_ledger.py <target> --batches 3000`, which splits the pending files into batches of about 3,000 lines with each folder's files together, and the batches go to `sonnet` readers, one per batch, briefed from `references/system.md`. Before each wave run `python3 $OC/skills/audit/scripts/load_guard.py`: it prints how many readers may run at once and whether mutation checks may run, and when it exits 2 the audit waits five minutes and asks again with the scope unchanged. Keep that many readers running, but in a chat never more than its helper limit, 1 unless `maxHelpers` is set (`$OC/docs/GATES.md`, Helper limit). The limit covers step 4's readers too, and a start refused for load counts as exit 2, whatever the script printed. When a reader returns, its batch is filed before the next batch starts: run step 4 on its candidate findings, file each confirmed one under the epic as step 6 says, then mark the batch with `python3 $OC/skills/audit/scripts/audit_ledger.py <target> --mark FILE`. A stopped audit resumes at the first unmarked batch with every earlier confirmed finding already filed. Start a batch only once the batch before it is filed and marked, until every batch is marked. When the last batch is marked, the report lists every finding with the issue that holds it from the filed batches. A reader only reads: no edits, no tests, no mutations, and it stops after 15 minutes, and any file it did not finish goes into a later batch. A whole repo reports only once `--pending` lists nothing. An audit that runs out of budget first ends its report with a Deferred line naming every unread file and claims no full coverage, and `python3 $OC/skills/audit/scripts/check_report.py --repo` accepts that.
4. **Verify.** Every candidate finding from every route gets a verdict from a fresh reader: a `sonnet` reader that did not write it, briefed only with the claim and the code, whose job is to refute it. Verification runs in waves by batch: one wave's candidates go to fresh readers together, and that wave's verdicts are saved before the next wave starts. Before the reader starts, run `python3 $OC/skills/audit/scripts/audit_ledger.py <target> --check-claim FILE --claim TEXT`: when it names an earlier rejection of the unchanged file, drop the claim. The reader reruns the evidence for every bug, security claim and recommended deletion, and checks accuracy by running each claimed path, command and count. A single-session audit records each verdict in the Findings table of the report (item 4 under The report); a chunked audit records it with `python3 $OC/skills/audit/scripts/findings.py LEDGER verdict`. Verdicts: **confirmed** (it survived refutation) takes its priority now and only then is filed, **unproven** (the reader can neither prove nor refute it) names the exact blocker, carries no priority, is not filed and appears in the report as unproven, and **rejected** leaves the report and is remembered with `python3 $OC/skills/audit/scripts/audit_ledger.py <target> --reject FILE --claim TEXT`, so a later audit of the unchanged file does not file it again. Only the audit session runs tests or mutations: one at a time, on the single test file that guards the code, at most 10 per audit, and only while `python3 $OC/skills/audit/scripts/load_guard.py` prints `mutations: yes`. Check test necessity by removing the guarded code in a scratch copy and watching whether that test fails.
5. **Report** in the ten-heading order below (What it is, Goal, Size today, Findings, Cuts and simplifications, Outcomes, Added to the board, Read and unknown, Coverage, Engine parts to cut or merge), which `python3 $OC/skills/audit/scripts/check_report.py` enforces, written per `docs/VOICE.md` in the target repo or `~/.claude/VOICE.md`. On a whole repo, print the full report in the thread (what it is, size, findings, over-engineering, cuts, simplifications and the engine parts to cut or merge) before anything is filed or fixed
6. **File everything** via `backlog`. Every finding and recommendation is filed, however small: one epic, and one story per boundary, with small fixes of one kind bundled into one story. Each story carries its priority (below), its size, the evidence and a command that shows the problem before the fix and its absence after. An owner decision is filed as a story that names what it blocks. When an earlier audit already filed stories, map each finding to one and file only what none covers. A stopped audit's batches file as they return (step 3), so a resumed audit counts those stories as earlier ones and maps to them. A chunked audit does this with `python3 $OC/skills/audit/scripts/findings.py LEDGER stories --epic N --session S` once its verdicts are in; `--dry-run` prints the plan first. Each story holds one boundary of at most 5 files, its body names each open story that shares one of its files, and it carries no line numbers. With "audit and fix", the drain starts once every story is filed (`references/done.md`).
7. **System map.** A whole-repo audit also rewrites `docs/SYSTEM-MAP.md` in the audit's worktree, per "The system map" in `references/system.md`. Run it before step 8, so the ledger and the map land in one commit
8. **Coverage check.** After the audit run `python3 $OC/skills/audit/scripts/audit_ledger.py <target> --mark FILE --findings N` with the files actually read and the finding count, which adds a dated run line. Run it from the audit's own story worktree: the ledger is written there and committed with the story, and the installed checkout is never written. List every finding and every recommendation the report makes, each with the issue that holds it. A finding with no issue gets one now, and the report ends with this list as its ninth section, headed "Coverage", followed by the tenth, "Engine parts to cut or merge". A chunked audit prints the whole report with `python3 $OC/skills/audit/scripts/findings.py LEDGER report --full --session S --prose PROSE.json --target TARGET`, which builds the Findings, Added to the board and Coverage tables from the ledger and each issue's live state, and takes every other section from PROSE.json word for word. Then deliver the report once, as one formatted message in the thread and never as a file or a file copy: pipe it to `python3 $OC/skills/audit/scripts/check_report.py -` on stdin, adding `--repo <target>` on a whole repo so the check fails while any file is still pending, fix every line it prints and run it again, and print the message only when it prints `report: complete.` Each method a `Codified:` line names gets its lens line or script rule in the skill in its fix story, so the next audit raises a repeat itself

## A chunked audit

An audit split across sessions stays one audit, run through `python3 $OC/skills/audit/scripts/findings.py` on one ledger, `<target>/docs/AUDIT-FINDINGS.json`.

- **One coordinator.** The session that starts the audit runs `python3 $OC/skills/audit/scripts/findings.py LEDGER start --target T --coordinator <its session> --chunks a,b,c` and owns it to the final report. It alone runs `cross`, `file` and `report`, and it is the only session that files issues
- **One ledger and one scale.** Each chunk session records every finding with `python3 $OC/skills/audit/scripts/findings.py LEDGER add --chunk C` in the one schema (lens, priority, `file:line`, defect, evidence, fix and, when a rule is broken, `--rule`), then runs `done --chunk C`. Ids run F1, F2 across all chunks and every priority is P0, P1 or P2
- **A cross-cutting pass.** Once every chunk is done, the coordinator runs `cross`. It merges duplicates across chunks, keeps the higher priority, joins one rule broken in several chunks into one finding and lists each rule seen in one chunk for the coordinator to check in the others
- **One report.** The coordinator files each finding with `file --id F3 --issue N`, then `report` prints one Findings table in one priority order for step 5

## Priorities

- **P0.** Data loss or a leak, a safety gate that can be bypassed, or a first use that fails
- **P1.** A wrong result, a broken command, a wrong or missing document for a shipped part, or waste of 10% or more in size, tokens or time
- **P2.** Everything else. It is filed and fixed last, and never dropped

9. **Zero, then again.** A whole repo only, once the report and every issue are filed. Start a heads down run on the repo as the backlog skill's Heads down section says, with no hours or cap set. It ends only when open issues are 0, or each open issue left is an owner question with its yes or no. Only at 0, audit the repo again with fresh readers, aiming at the smallest test suite that keeps every function and every safety check, and judge each test cut by `references/system.md`. Repeat until a pass files nothing new.

Fix nothing during the audit itself. The exceptions: the whole-target route's step 9, which runs the stories to zero, the whole-target route's to-done phase, which runs the stories in order (`references/done.md`), the changes route, which fixes its findings before the commit, and the plan route, which appends its findings to the plan. A whole repo runs step 9 once the report and every issue are filed, unless the owner says "report only". Any other target stops at the report and the filed issues unless the owner says "audit and fix", and then the to-done phase starts (`references/done.md`).

## The report

A plan, docs or changes audit is small: its report is a findings list with each finding's `file:line`, evidence and fix, or "Checked, nothing found" with what was checked, and `python3 $OC/skills/audit/scripts/check_report.py - --route plan|docs|changes` checks only that. Every other audit prints these headings in this order, which `python3 $OC/skills/audit/scripts/check_report.py` enforces. A heading with nothing to say reads "Checked, nothing found" with what was checked.

1. **What it is.** What the target is meant to be and for whom, in one or two sentences, and its sharing verdict (portable, portable after fixes, or personal) with the reason
2. **Goal.** The result this audit aims at, with a size goal in lines
3. **Size today.** The per-folder file and line counts from `references/system.md`, the verdict on whether it is the right size and the test runtime from step 2's fleet check Tests line. No other step runs the tests. State what loads in every session and what loads on use
4. **Findings.** One table per lens (the twelve in `references/lenses.md`, the design lens and test necessity) with `file:line`, the evidence, the smallest fix and the issue that holds it. Each lens opens with one or two plain sentences before its table, saying what its findings mean for the owner and what to do next; `python3 $OC/skills/audit/scripts/check_report.py` fails a lens with none
5. **Cuts and simplifications.** A table of every deletion, merge and tool swap: what goes, lines removed, feature kept, issue, and the total against today's size. Estimates are labeled. It ends with the measured ceiling in lines and percent and the size expected once every cut lands
6. **Outcomes.** What the target is after the fixes, before and after in files, lines, skills and bytes, whether a new user reaches a result by talking, and whether the fixes reach the goal. When they only trim, name the structural move that would reach it
7. **Added to the board.** The epic and every story with number, title, priority, size, status and a Why column holding the finding in one sentence, then the open items that work against the goal for the owner to keep, defer or close
8. **Read and unknown.** What was read, what the ledger skipped, what the audit session re-checked and what could not be verified. Then a `Codified:` line that names each method the audit used that no lens or script held, with the file in the skill that now holds it, or `Codified: none, every method was already in the skill`
9. **Coverage.** Each finding with the issue that holds it
10. **Engine parts to cut or merge.** The parts of the engine to cut or merge, each with the issue that holds it

## Rules

- An audit aims at a smaller, simpler target that keeps its features, and weighs over-engineering, dead code, oversized files and tests that cannot fail as heavily as bugs. The epic writes its size as `Size goal: at most N lines`. The goal is a figure the work aims at: it appears in no scenario and never holds an epic or a story open, so the epic closes on working features, and the audit posts the size reached against the goal as its own comment on the epic
- A finding is a defect with evidence. A style preference outside the voice, a hypothetical and a "consider" are not findings
- A layout or design fix is judged by whether the composition holds up to realistic longer content, not only the sample shown: uniform margins, deliberate element placement and real slack for longer text
- An example or source file (a template, fixture, deck-copy example or transcript) may break a content rule on purpose, so it is never filed as a defect. Text a build copies into a finished document as written is output and keeps its rules
- Owner data in a shipped file is a finding even when no list of names exists: a person's or business's name, an ID, a color, a motif or a niche written as the default
- A question about how a folder works starts from `docs/SYSTEM-MAP.md` when the target has one: its row says what the folder does and which tests guard it, and the answer reads code only for what the row omits, and says so
- Count each voice violation by kind and name the file of every competing writing rule. `python3 $OC/skills/audit/scripts/fleet_check.py` prints each violation it finds and every board difference from `shared/kanban-baseline.json`
