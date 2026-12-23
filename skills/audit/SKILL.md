---
name: audit
description: "The one audit for anything: a repo, suite, skill family, docs, commit range or plan. Verifies each finding against the code, files one rewrite story per scattered job, and fixes only when asked to audit and fix. Trigger on 'audit', 'run the audit', 'run an audit', 'run a audit', 'run the olivercode audit', 'audit this', 'QA this', 'review tonight's work', 'are the docs accurate', 'audit my skills', 'audit my Claude config', 'is this over-engineered', 'is this shareable', 'pressure test this plan', 'find leftovers', 'what's outdated', 'remove old versions', 'do a cut', 'what can we cut' or 'audit for cuts'."
---

# Audit

An audit tells the owner what a target is meant to be, what it is today and what to change, with every claim checked against the files. Every route runs the same procedure and writes the same report, in the order `audit.py` holds, never by a session's own judgment. Any of five wordings, typed alone ("audit", "run the audit", "run an audit", "run a audit", "run the olivercode audit"), opens the audit: the prompt hook (`scripts/hooks/status_hint.py`) matches them itself and records it open for the session before the model sees the prompt, with no judgment call, and tells the session to send the opening message. A request that instead names a target in words, or any other trigger phrase in this file's `description` (`audit this`, `QA this`, and so on), starts the audit the usual way, by the skill match, and skips the opening message in favor of auditing that target directly. The gate before "The report" below says whether a target goes past the report, and the to-done phase is `references/done.md`. Script paths start at `$OC/skills/audit/scripts`. It needs an OliverCode checkout, since its scripts run from `$OC/skills/audit/scripts` and its validation rule is `$OC/scripts/lib/agent_loop.py`'s `validation_command`; filing needs the backlog skill beside it. The map and history are set out in `references/system.md` under "Before reading", and the design rules under "The target design" and "The system map" in the same file.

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

Run `python3 $OC/scripts/lib/standard.py audit` first. The audit has four steps, in this order, on one command, `python3 $OC/skills/audit/scripts/findings.py LEDGER`, and each writes to the ledger. The whole-target route adds three more: the **outcome** step, right after `map`; the cut pass, between `read` and `file`; and the **plan** step, right after the cut pass; no other route runs any of them. The outcome step tests whether the target achieves its purpose: read docs/PRODUCT.md for its goal and metric, run what the metric names against the target for the live figure, and when the target misses the goal, file one `--kind strategic` finding citing the live figure and the gap to the goal (skip with a note when docs/PRODUCT.md does not exist). The plan step runs one fresh `read-roles` agent (`core/agents`) over the ledger's confirmed findings and docs/PRODUCT.md, with no chat history; it returns a filing plan, groups of finding ids by one root cause, each with its story title, the existing code it edits, options with a recommendation, a priority with its reason and a measure, which `findings.py LEDGER plan --session S --from FILE.json` records; a later pass adds groups for its new findings with the same plan command, and a finding an earlier group names is refused. An open question the roles return is never put to the owner: the recommended answer applies, and the group's story names it as an `Open question:` line, filed either way. Do a step, then record it with `step --session <session> --step <name>`; a step recorded out of order is refused, and the plan step records itself only through `plan` (with its groups), never the bare `step` command, so it is never marked done with no plan behind it. `file`, `stories` and `report --full` refuse until the ledger holds every step before them, the outcome step, the cut pass and the plan step included on the whole-target route; a confirmed finding no plan group names is refused by the report check too, until it is dropped with a reason or added to a group. The ledger holds the steps, so a chat resumed with no open audit is gated the same way. Findings are added at any point, and filing and the report merge duplicates. `report --full --session <session> --target <target>` records `report` itself and prints "report: complete." once no file is unread, which closes the audit; it exits 1 and keeps the audit open while a file is unread.

1. **Map.** On the whole-target route, first write the map and the history per "Before reading" in `references/system.md`: the purpose, the one output the target exists to produce, each journey with its feature or file, and what the target's own git log shows of its history. With no ledger, read every file. With one and no stated depth, ask the owner once, using `audit_ledger.py <target> --pending` and `--pending --all` for the counts: "Read the N files changed since the last audit, or all M files? I recommend N." A stated depth ("audit everything", "only what changed") skips the question. The report's first line names the mode chosen. Then run `sweep.py <target>`, `fleet_check.py --time <target>` and `cut_measure.py <target> --map`; each names its own output in its own docstring, with no model, as candidates to judge. Their test runs are the audit's only ones.
2. **Read**, every line, in waves per `findings.py`'s docstring. Each reader only reads, starts as the `audit-reader` agent type (file reading and search tools, no connectors), stops after 15 minutes, and an unfinished file goes to a later batch. Verify each returned batch before the next wave starts: a fresh `audit-reader`, briefed with the claim and code, gives each finding a verdict: **confirmed** (kept with a priority), **unproven** (blocker named, not filed) or **rejected** (not refiled while the file is unchanged). Only the audit session runs tests or mutations: at most 10 per audit to confirm findings, and the cut pass's screen runs under load_guard.py alone. A test cut names its kept test in `add --red FILE::test`, and is confirmed only once its evidence shows that test failing with the cut line removed. Mark each batch read with `audit_ledger.py <target> --mark FILE --findings N`.
3. **File**, via `backlog`: one epic and the rewrite stories, filed from the plan step's groups on the whole-target route, by job elsewhere (a job is scattered when several places repeat it; `findings.py`'s `group` falls back to one story per job for a finding no plan group names). Each story's `Rewrite:` line names the job, its files, lines, tests and the command proving behavior is unchanged, read against `git log --stat -- FILES` first; a plan-grouped story also carries its group's Discovery, Options considered, Existing candidates and Measure lines. Every confirmed finding, P2 included, ends held: filed (`file --id F3 --issue N`), dropped (`file --id F3 --reason TEXT`), held by the rewrite story the target design names for its file (`findings.py stories --design`, "The target design" in `references/system.md`), or, on the whole-target route only, a one- or two-file broken fix applied in place with its own proving command. A P0 held by a rewrite still gets one minimal, explicitly temporary patch story. Map findings to an earlier audit's open stories first. A chunked audit files with `findings.py LEDGER stories --epic N --session S`: one story for each plan group or `--job`, holding every confirmed finding of it with its evidence and test; a finding with no job gets its own story. With "audit and fix", the drain starts once every story is filed (`references/done.md`).
4. **Report.** Once every finding is filed, dropped or still unproven, as `findings.py`'s `_ready` checks, rewrite `docs/SYSTEM-MAP.md` in the audit's worktree, per "The system map" in `references/system.md`, then run `report --full`. Deliver the report once, in the thread and never as a file.

## A chunked audit

An audit split across sessions stays one audit, run through `python3 $OC/skills/audit/scripts/findings.py` on one ledger, `~/.olivercode/audits/<owner>__<repo>/AUDIT-FINDINGS.json` (owner and repo from the target's `docs/backlog-config.json`). The ledger stays outside the repo, and after the `report --full` that prints the report, a dated record of that run is saved in `~/.olivercode/audits/<owner>__<repo>/runs/` with the commit, line count, and counts by lens and priority, so audits can be compared.

- **One coordinator.** The session that starts the audit runs `python3 $OC/skills/audit/scripts/findings.py LEDGER start --target T --coordinator <its session> --chunks a,b,c` and owns it to the final report. It alone runs `verdict`, `file` and `report --full`, and it is the only session that files issues
- **One ledger and one scale.** Each chunk session records every finding with `python3 $OC/skills/audit/scripts/findings.py LEDGER add --chunk C` in the one schema (lens, priority, `file:line`, defect, evidence, fix, the `--job` it belongs to, and, when a rule is broken, `--rule`; a test cut also `--red`, its kept test), then runs `done --chunk C`. Ids run F1, F2 across all chunks and every priority is P0, P1 or P2
- **Findings at any point.** A chunk adds a finding while verdicts and filing are under way, until its own `done`. Filing and the report merge duplicates across chunks first, never into a finding already filed or dropped, keeping the higher priority and joining one rule broken in several chunks into one finding
- **One report.** The coordinator files each finding with `file --id F3 --issue N --session S`, then `report --full` prints the whole report, with the Findings table in one priority order

## Priorities

- **P0.** Data loss or a leak, a safety gate that can be bypassed, or a first use that fails
- **P1.** A wrong result, a broken command, a wrong document for a shipped part, or waste of 10% or more in size, tokens or time
- **P2.** Everything else. It gets a story like any finding, or the ledger records why it is dropped (`file --reason TEXT`); the report check fails a confirmed finding held by neither

Fix nothing during the audit itself. The exceptions: the whole-target route's File step, which applies a small known fix in place of filing it, the whole-target route's to-done phase, which runs the stories in order (`references/done.md`), the changes route, which fixes its findings before the commit, and the plan route, which appends its findings to the plan. Every target stops at the report and the filed issues unless the owner says "audit and fix", and then the to-done phase starts (`references/done.md`).

## The report

Every route ends in one command, `python3 $OC/skills/audit/scripts/findings.py LEDGER report --full --session S --target T`, which writes the report from the ledger, so it cannot disagree with the findings. It prints:

1. **Summary.** The findings, stories, dropped and unproven counts, unread files, and what was checked when nothing was found
2. **Stories.** Each story with its priority, size, live status, and its findings' file, evidence and fix
3. **Dropped and unproven.** Each finding no story holds, with its reason or blocker
4. **Removed and cut.** Each delete or merge the target design named and each confirmed cut, with its story or reason
5. **Unread.** Each file no reader marked. The audit stays open and the command exits 1 until none is left
6. **Architecture.** The `## Architecture` section of `docs/SYSTEM-MAP.md`: what is sound, what is wrong and what it means for the owner, then the redesign (one home per job, missing parts, test layout), or why it is skipped for a target with no code. For a target with code, the section must hold the architect role's five parts, Today, Existing candidates, Options, Recommendation and Measure; the report refuses when one is missing
7. **Large test areas.** Each test file `cut_measure.py` flags (300 or more lines, a fifth repeated), each with the design's proposal (its line count, and the rewrite or the reason to keep), never a question to the owner

The map and history, the target design and the system size are in `docs/SYSTEM-MAP.md`, which the report links to. A plan, docs, changes, leftovers or security audit records its findings in a ledger the same way, so its report shows each finding's `file:line`, evidence and fix, or "Checked, nothing found" with what was checked. A security audit's report carries the principal and boundary in each finding's defect.

## Rules

- An audit weighs over-engineering, dead code and tests that cannot fail as heavily as bugs, and keeps every used feature and safety check. A feature that nothing runs, tests only or mentions as planned goes, unless an open story plans to use it, it is a documented manual tool the owner runs by hand, or it is a safety check; the audit asks the owner when unsure. Each rewrite story says what it removes or merges, what behavior stays, and the command that shows both. The epic lists those stories in order and carries no bare line figure. The audit posts the size reached against the start as its own comment on the epic
- A finding is a defect with evidence. A style preference outside the voice, a hypothetical and a "consider" are not findings, and neither is the length of a file or function. A strategic finding (`--kind strategic`), that the target misses its own purpose, is a finding only when it cites a figure read from the target; one with no figure is opinion and `findings.add` refuses it
- A layout or design fix is judged by whether the composition holds up to realistic longer content, not only the sample shown: uniform margins, deliberate element placement and real slack for longer text
- An example or source file (a template, fixture, deck-copy example or transcript) may break a content rule on purpose, so it is never filed as a defect. Text a build copies into a finished document as written is output and keeps its rules
- Owner data in a shipped file is a finding even when no list of names exists: a person's or business's name, an ID, a color, a motif or a niche written as the default
- A question about how a job works starts from `docs/SYSTEM-MAP.md` when the target has one, per "The system map" in `references/system.md`
- Count each voice violation by kind and name the file of every competing writing rule. `python3 $OC/skills/audit/scripts/fleet_check.py` prints each violation it finds and every board difference from `shared/kanban-baseline.json`
- On an install whose settings name no `engineBranch`, a finding in OliverCode's own code is reported as "run `olivercode update`, and if it stays, run `olivercode gap` with the fault and any local fix". File no story and make no fix or rewrite there, even on "audit and fix". The owner's own repos are audited as above
