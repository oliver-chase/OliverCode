---
name: plan
description: "Use when the user says 'make a plan', 'write this up as a plan first', or 'don't start coding yet, just plan'. Writes a structured plan (What exists today/Options/Goal/Steps/Risks/Definition of done/Measure) as a dated markdown file, <repo>/docs/plans/YYYY-MM-DD-<slug>.md. Does not execute. Distinct from Claude Code's built-in ephemeral Plan Mode, which writes no file."
---

# Plan — Markdown planning protocol

## Process

1. Read the repo first: use the product and architecture roles to understand what exists today
2. Understand what the user is asking for
3. List options and state the recommended route. Editing what exists is the first option to consider
4. Break the work into sequential steps
5. For each step, say what it does and why. Put risks under Risks
6. State how success is measured
7. Write it to a markdown file and stop there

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
<The read's answer: what the product and architecture roles found in the code and docs>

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

1. An approved plan's steps are filed through the `backlog` skill as stories. The backlog filing check requires a Measure line on a story that adds a file, sizes M or more, is an epic, or repairs a function in the last REPAIR_DAYS days
2. Run `olivercode drain REPO` to build the stories
3. A structural change that touches more than a few files first states the target in five lines (where each fact lives once, how a skill reaches it, what ships as one unit, what is verified and what is guessed), gets a yes, then runs as one scripted, re-runnable migration on a clean main
