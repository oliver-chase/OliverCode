# Product brief

Confirmed by the owner: not yet. The goal and the metric target wait for the owner, and the roles judge each ask against this brief once it is confirmed.

## Purpose

OliverCode turns an owner's request into a story, then builds, reads and lands each change as one whole job in any repo, under gates that refuse secrets, personal data and unsafe pushes.

## Goal

Waiting for the owner. Proposed: every open story in an adopted repo is built and landed by the drain, with no commit refused by the gates, within the owner's spending cap.

## Metric

Waiting for the owner. Proposed: stories landed on the staging branch, where the runner lands work, in the last 30 days, counted from commits that name a story as (#N). Target: waiting for the owner.

## Users

- **Owner**: files requests in chat, answers the decisions the queue holds and confirms this brief.
- **Builder, reader and audit agents**: build each story, read the change before it lands and audit a repo's jobs against this brief.
- **Anyone who installs OliverCode on their own repos**: files requests in chat and runs the drain on their own project, with their own stack, hooks and habits.

## Data sources

```bash
# Stories landed on origin's staging branch in the last 30 days, with the date; stops if the branch is missing
git fetch -q origin staging && git rev-parse --verify -q origin/staging >/dev/null || { echo "origin/staging is missing, stop" >&2; exit 1; }
echo "$(date -u +%F) $(git log --since='30 days ago' --format=%s origin/staging | grep -c '(#')"
```

## Constraints

- Runs on the owner's signed-in Claude Code subscription, with no API key and no per-token billing.
- A drain stops starting work after 100 US dollars of spend at API prices, or the cap the owner sets, and every heads down run, a goal run too, holds that cap unless the owner says `--no-cap`.
- Runs on macOS and Linux with git, bash, python3 3.12 or newer, gh and the Claude Code CLI.
- GitHub calls stay within the shared budget.
- Machine paths and personal values stay out of shared files, and go in `olivercode.local.json`, which is gitignored.

## Decision rights

- **Goal, metric and priorities**: owner.
- **Feature and rewrite stories**: owner files the request, the drain builds it, and a fresh reader checks each medium or larger change.
- **Tech choices inside a story**: the builder chooses the recommended option and records the reason in the commit message.
- **Production deploys, payments, credentials and the owner's rules files (CLAUDE.md, VOICE.md, DESIGN.md)**: owner only.
- **Deleting data, spending money, sending messages and owner-gated work**: owner, through the owner queue.

## Scope test

OliverCode is for anyone who installs it on their own projects. Their stacks, hooks, computers and habits differ from the maintainer's, and the maintainer's repos are only test cases. Before filing, rewriting or starting a story, name which differently set-up user hits the problem. If only the maintainer does, fix that repo or setting and change nothing in OliverCode. An edge case earns code when it loses work, leaks data, spends money or leaves a user stuck. A fault that stops OliverCode's own build or release passes.
