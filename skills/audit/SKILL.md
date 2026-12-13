---
name: audit
description: "The one audit for anything: a repo, suite, skill family, docs, commit range or plan. Verifies each finding against the code, files one rewrite story per scattered job, and fixes only when asked to audit and fix. Trigger on 'audit', 'run the audit', 'run an audit', 'run a audit', 'run the olivercode audit', 'audit this', 'QA this', 'review tonight's work', 'are the docs accurate', 'audit my skills', 'audit my Claude config', 'is this over-engineered', 'is this shareable', 'pressure test this plan', 'find leftovers', 'what's outdated', 'remove old versions', 'do a cut', 'what can we cut' or 'audit for cuts'."
---

# Audit

An audit tells the owner what a target is meant to be, what it is today and what to change, with every claim checked against the files. Every route runs the same procedure and writes the same report, in the order `audit.py` holds, never by a session's own judgment. Any of five wordings, typed alone ("audit", "run the audit", "run an audit", "run a audit", "run the olivercode audit"), opens the audit: the prompt hook (`scripts/hooks/status_hint.py`) matches them itself and records it open for the session before the model sees the prompt, with no judgment call, and tells the session to send the opening message. A request that instead names a target in words, or any other trigger phrase in this file's `description` (`audit this`, `QA this`, and so on), starts the audit the usual way, by the skill match, and skips the opening message in favor of auditing that target directly. The gate before "The report" below says whether a target goes past the report, and the to-done phase is `references/done.md`. Script paths start at `$OC/skills/audit/scripts`. It runs alone, and filing needs the backlog skill beside it.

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

The whole-target, skills, docs, changes and leftovers routes also load `references/lenses.md`, and the whole-target route also loads `references/leftovers.md` and `references/cut.md`. The plan and security routes load neither. A target with a user interface also loads `references/frontend-ux.md`. A target whose `.olivercode/policy.json` declares a `kind` of `skills` or `files` reads only the lenses and routes that fit it: a `skills` repo is read by the Skills route and skips the code lenses (cost in use, script candidates) the audit cannot run with no code, and a `files` repo is read by the Docs route and skips every lens that judges code.

## The procedure

Run `python3 $OC/scripts/lib/standard.py audit` first. Then loop `python3 $OC/skills/audit/scripts/audit.py <session> next`: it prints the one step due, in the order `audit.py` holds, so no session tracks its own progress or skips ahead. Do what the step below names, mark it done with `audit.py <session> done --step <name>`, and run `next` again; a step out of order is refused, and `findings.py`'s `file`, `stories` and `report --full` refuse until `measures` is recorded. Once `next` prints "every step ran", deliver the full report in the twelve-heading order below through `check_report.py - --repo <target> --session <session>` until it prints "report: complete.", which closes the audit. Then rerun the `report --full` command with `--final` on a chunked audit, which deletes its ledger so the next audit of the repo starts.

1. **Scope.** On the whole-target route, first write the map and the history per "Before reading" in `references/system.md`: the purpose, the one output the target exists to produce, each journey with its feature or file, and what the target's own git log shows of its history. No later step is offered until this is recorded. Then, with no ledger, read every file. With one and no stated depth, ask the owner once, using `audit_ledger.py <target> --pending` and `--pending --all` for the counts: "Read the N files changed since the last audit, or all M files? I recommend N." A stated depth ("audit everything", "only what changed") skips the question. The report's first line names the mode chosen.
2. **Measures.** Run `sweep.py <target>`, `fleet_check.py --time <target>` and `cut_measure.py <target> --map`; each names its own output in its own docstring, with no model, as candidates to judge. Their test runs are the audit's only ones.
3. **Read**, every line, in waves per `findings.py`'s docstring. Each reader only reads, stops after 15 minutes, and an unfinished file goes to a later batch. Run `verify` on each returned batch before the next wave starts.
4. **Verify.** A fresh reader, briefed with the claim and code, gives each finding a verdict: **confirmed** (kept with a priority), **unproven** (blocker named, not filed) or **rejected** (not refiled while the file is unchanged). Only the audit session runs tests or mutations, one at a time on the guarded test, at most 10 per audit; a test cut is confirmed only once its evidence shows the kept test (`FILE::test`) failing with the cut line removed.
5. **File**, via `backlog`: one epic and the rewrite stories, filed by job (a job is scattered when several places repeat it). Each story's `Rewrite:` line names the job, its files, lines, tests and the command proving behavior is unchanged, read against `git log --stat -- FILES` first. Every confirmed finding, P2 included, ends held: filed (`file --id F3 --issue N`), dropped (`file --id F3 --reason TEXT`), held by the rewrite story the target design names for its file (`findings.py stories --design`, "The target design" in `references/system.md`), or, on the whole-target route only, a one- or two-file broken fix applied in place with its own proving command. A P0 held by a rewrite still gets one minimal, explicitly temporary patch story. Map findings to an earlier audit's open stories first. A chunked audit files with `findings.py LEDGER stories --epic N --session S`. With "audit and fix", the drain starts once every story is filed (`references/done.md`).
6. **Report.** Mark it once every finding is filed, dropped or still unproven, as `findings.py`'s `_ready` checks.
7. **Map.** Rewrite `docs/SYSTEM-MAP.md` in the audit's worktree, per "The system map" in `references/system.md`, before step 8.
8. **Coverage.** Run `audit_ledger.py <target> --mark FILE --findings N` with the files read and the finding count. List every finding and recommendation with the issue that holds it, or "Dropped:" and its reason, as the report's eleventh section. A chunked audit prints the whole report with `findings.py LEDGER report --full --session S --prose PROSE.json --target TARGET`, which builds the Findings, Added to the board and Coverage tables from the ledger and every other section from PROSE.json word for word. Then deliver it once, in the thread and never as a file, as the loop above says.

## A chunked audit

An audit split across sessions stays one audit, run through `python3 $OC/skills/audit/scripts/findings.py` on one ledger, `~/.olivercode/audits/<owner>__<repo>/AUDIT-FINDINGS.json` (owner and repo from the target's `docs/backlog-config.json`). The ledger stays outside the repo, and after the `report --full` that prints the report, a dated record of that run is saved in `~/.olivercode/audits/<owner>__<repo>/runs/` with the commit, line count, and counts by lens and priority, so audits can be compared.

- **One coordinator.** The session that starts the audit runs `python3 $OC/skills/audit/scripts/findings.py LEDGER start --target T --coordinator <its session> --chunks a,b,c` and owns it to the final report. It alone runs `cross`, `file` and `report --full`, and it is the only session that files issues
- **One ledger and one scale.** Each chunk session records every finding with `python3 $OC/skills/audit/scripts/findings.py LEDGER add --chunk C` in the one schema (lens, priority, `file:line`, defect, evidence, fix and, when a rule is broken, `--rule`), then runs `done --chunk C`. Ids run F1, F2 across all chunks and every priority is P0, P1 or P2
- **A cross-cutting pass.** The coordinator runs `cross` as each chunk finishes; it waits only for a chunk that already holds a finding and is not yet done, so one batch's verdicts and filing go ahead while a later batch is still being read. A chunk still reading may add a finding after `cross`, which then runs again. It merges duplicates across chunks, never into a finding already filed or dropped, keeps the higher priority, joins one rule broken in several chunks into one finding and lists each rule seen in one chunk for the coordinator to check in the others
- **One report.** The coordinator files each finding with `file --id F3 --issue N --session S`, then `report --full` prints the whole report, with the Findings table in one priority order

## Priorities

- **P0.** Data loss or a leak, a safety gate that can be bypassed, or a first use that fails
- **P1.** A wrong result, a broken command, a wrong document for a shipped part, or waste of 10% or more in size, tokens or time
- **P2.** Everything else. It gets a story like any finding, or the ledger records why it is dropped (`file --reason TEXT`); the report check fails a confirmed finding held by neither

Fix nothing during the audit itself. The exceptions: the whole-target route's step 5, which applies a small known fix in place of filing it (step 5 above), the whole-target route's to-done phase, which runs the stories in order (`references/done.md`), the changes route, which fixes its findings before the commit, and the plan route, which appends its findings to the plan. Every target stops at the report and the filed issues unless the owner says "audit and fix", and then the to-done phase starts (`references/done.md`).

## The report

A plan, docs or changes audit is small: its report is a findings list with each finding's `file:line`, evidence and fix, or "Checked, nothing found" with what was checked, and `python3 $OC/skills/audit/scripts/check_report.py - --route plan|docs|changes` checks only that the list is not empty. Every other audit prints these headings in this order, which `python3 $OC/skills/audit/scripts/check_report.py` enforces. A heading with nothing to say reads "Checked, nothing found" with what was checked.

1. **What it is.** What the target is meant to be and for whom, in one or two sentences, and its sharing verdict (portable, portable after fixes, or personal) with the reason
2. **Map and history.** The purpose, the one output the target exists to produce, each journey with its feature or file, and the history: what the first commits set out to do, what each area is now, the areas that grew fastest, each function patched three or more times and each path a later feature took over and left in place, per "Before reading" in `references/system.md`. Written first, before reading starts; `check_report.py` fails a whole-target report with no such section
3. **Goal.** The result this audit aims at
4. **Size today.** The per-folder file and line counts from `references/system.md`, the verdict on whether it is the right size and the test runtime from step 2's fleet check Tests line. Only those two runs in step 2 run the tests. State what loads in every session and what loads on use
5. **Findings.** One table per lens (the twelve in `references/lenses.md`, the design lens and test necessity) with `file:line`, the evidence, the smallest fix and the issue that holds it, if any. Each lens opens with one or two plain sentences before its table, saying what its findings mean for the owner and what to do next; `python3 $OC/skills/audit/scripts/check_report.py` fails a lens with none
6. **Target design.** The system built today for the same journeys: its modules, commands and shared data, per "The target design" in `references/system.md`. Opens with a **Removed** block naming each module the design marks delete or merge: what it is, the evidence it is unused or duplicated, who or what loses it, and what replaces it. Every other module is marked keep or "merge into NAME", with the order to migrate in; `check_report.py` fails a module with no single label and a delete or merge with no Removed entry
7. **Cuts and simplifications.** A table of every deletion, merge and tool swap: what goes, lines removed, feature kept, story, and the total against today's size. Each row references the rewrite story that holds it, including each merge candidate the target design names. Estimates are labeled. It names each rewrite candidate (a scattered job) with the evidence, ranked by the lines it could save. It ends with the measured ceiling in lines and percent and the size expected once every cut lands. A ceiling under 10% names a "Larger change:" story or "none filed" and why, and each test area `cut_measure.py` flags (300 or more lines, a fifth repeated) names its rewrite story or "tests stay" and why; `check_report.py --repo` fails otherwise
8. **Outcomes.** What the target is after the fixes, before and after in files, lines, skills and bytes, whether a new user reaches a result by talking, and whether the fixes reach the goal. When they only trim, name the structural move that would reach it
9. **Added to the board.** The epic and every story with number, title, priority, size, status and a Why column holding the finding in one sentence, then the open items that work against the goal for the owner to keep, defer or close
10. **Read and unknown.** What was read, what the ledger skipped, what the audit session re-checked and what could not be verified
11. **Coverage.** Each finding with the issue that holds it, or Dropped: and its reason
12. **Engine parts to cut or merge.** The parts of the engine to cut or merge, each with the issue that holds it. For an OliverCode checkout these are OliverCode's own parts; for another repo, that repo's own parts, never OliverCode's

A plan, docs, changes or leftovers audit needs none of these sections at all; `check_report.py --route plan|docs|changes` checks only that its findings list is not empty. A security audit prints the standard headings but skips Map and history and Target design, which only the whole-target route needs; `check_report.py --route security` runs the full check without requiring those two.

## Rules

- An audit weighs over-engineering, dead code and tests that cannot fail as heavily as bugs, and keeps every used feature and safety check. A feature that nothing runs, tests only or mentions as planned goes, unless an open story plans to use it, it is a documented manual tool the owner runs by hand, or it is a safety check; the audit asks the owner when unsure. Each rewrite story says what it removes or merges, what behavior stays, and the command that shows both. The epic lists those stories in order and carries no bare line figure. The audit posts the size reached against the start as its own comment on the epic
- A finding is a defect with evidence. A style preference outside the voice, a hypothetical and a "consider" are not findings, and neither is the length of a file or function.
- A layout or design fix is judged by whether the composition holds up to realistic longer content, not only the sample shown: uniform margins, deliberate element placement and real slack for longer text
- An example or source file (a template, fixture, deck-copy example or transcript) may break a content rule on purpose, so it is never filed as a defect. Text a build copies into a finished document as written is output and keeps its rules
- Owner data in a shipped file is a finding even when no list of names exists: a person's or business's name, an ID, a color, a motif or a niche written as the default
- A question about how a job works starts from `docs/SYSTEM-MAP.md` when the target has one: its row says what the job does, where it is done and what guards it, and the answer reads code only for what the row omits, and says so
- Count each voice violation by kind and name the file of every competing writing rule. `python3 $OC/skills/audit/scripts/fleet_check.py` prints each violation it finds and every board difference from `shared/kanban-baseline.json`
