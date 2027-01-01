---
name: plan
description: "Use when the user says 'make a plan', 'write this up as a plan first', or 'don't start coding yet, just plan', or 'pressure test this plan' (tests a plan file's claims, see Pressure test). Writes a structured plan as a dated markdown file, <repo>/docs/plans/YYYY-MM-DD-<slug>.md. Does not execute. Distinct from Claude Code's built-in ephemeral Plan Mode, which writes no file."
---

# Plan — Markdown planning protocol

## Process

1. Read the code and docs first: what exists today
2. List the options with a recommendation. Editing what exists is the first option to consider
3. Write the plan file and stop there

## Questions

- Each open decision is asked as one question that states a recommended answer, so "yes" accepts it
- Before asking, read the answer from the repo's code or docs. Ask the owner only what they alone can decide

## Claims discipline

A claim across N named items is checked against all N, or the plan says how many were checked.

## Plan file location

Write the plan to `<repo>/docs/plans/YYYY-MM-DD-<slug>.md`, dated the day it is written, in the repo the work centers on. When the work spans several repos, ask the user which repo holds it.

## Plan headers

Every plan file needs:

```markdown
# Plan: <Title>
Date: YYYY-MM-DD
Related: <links to relevant docs, issues, or prior plans>

## What exists today
<What reading the code and docs found>

## Options
- <Option 1>: <trade-off>
- <Option 2>: <trade-off>

Recommendation: <chosen option and why>

## Goal
What we're trying to accomplish.

## Steps
1. <step> — <why>
2. <step> — <why>

## Risks
- <risk> → <mitigation>

## Definition of done
- [ ] Condition 1
- [ ] Condition 2

## Measure
How success is judged: <metric or test>
```

## After approval

1. An approved plan's steps are filed through the `backlog` skill as stories. The backlog filing check requires a Measure line on a story that adds a file, sizes M or more, is an epic, or repairs a function in the last 30 days. Write each story's number (#N) into the plan beside its step, so `olivercode maintain` can see when all its stories close and file the plan's removal
2. Run `olivercode drain REPO` to build the stories
3. A structural change that touches more than a few files first states the target in five lines (where each fact lives once, how a skill reaches it, what ships as one unit, what is verified and what is guessed), gets a yes, then runs as one scripted, re-runnable migration on a clean main

## Pressure test

A plan file tested before anyone runs it: some claims are guesses that read as facts because they are written down.

1. Read the whole plan: every step, risk, goal and the definition of done
2. List every checkable claim, meaning anything that names something real: a file, a function's behavior, a tool's default, a link, a cross-reference or a count. A judgment call is not checkable
3. Check each one live: list a file or link; read the source or run a case for a behavior; read X to confirm "this extends X" does what the new use needs; grep for an absence ("nothing else uses this"); find what depends on a removed thing
4. A claim that holds gets one line. A claim that fails says what the plan said, what is true and what the plan needs instead
5. Append a dated "Pressure-test findings" section just before the definition of done, leave the step text as written, and hand the findings to the plan's owner
