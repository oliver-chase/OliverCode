---
name: olivercode-adoption
description: "Use when adopting OliverCode into a machine the user forked or cloned, or when a fresh OliverCode checkout needs to get running, on triggers such as 'set up OliverCode', 'set up this repo', 'onboard my repos', 'point my CLAUDE.md files at OliverCode', 'fix my repo standards' or 'optimize my setup', and it walks the install, then each repo to a landed first story, optimizing and pointing existing rules without ever amputating them."
---

# OliverCode adoption

Drive the whole setup so the user does not have to read the documentation first. You read it. They answer questions. `$OC/docs/SETUP.md` is the reference contract — consult it when you need detail. The user never has to read it.

## The rule that governs everything here

**Optimize. Never amputate.** You are pointing existing rules at a shared home and keeping them. A rule you cannot classify is a rule you keep and flag. Never delete a user's config because it looks redundant — redundancy is their call.

`install` backs up what it replaces. Keep each backup until the user confirms the result.

## Run this before anything else

```bash
OC="$(dirname "$(readlink ~/.claude/CLAUDE.md 2>/dev/null)" 2>/dev/null)"
[ -f "$OC/docs/RULES.md" ] || OC="$(git -C "$(dirname "$(readlink -f ~/.claude/skills/olivercode-adoption/SKILL.md 2>/dev/null)" 2>/dev/null)" rev-parse --show-toplevel 2>/dev/null)"
[ -f "$OC/docs/RULES.md" ] || echo "Cannot find the OliverCode checkout. Ask the user where it is and set OC to that folder."
```

The OliverCode checkout stays as it was cloned: edit no tracked file in it, commit nothing in it, and file no story on it. Its rehearsal and validation (`bash "$OC/scripts/qa/rehearse-install.sh"`, `bash "$OC/scripts/validate.sh"`) belong to the owner's own computer (`docs/MAINTAINING.md`), so do not run them for the user.

After install, point the user to "How work runs" in README.md and do not restate it. Then give the tour: run `olivercode guide tour` and show it one group at a time: commands, skills, modes, scheduled jobs, gates, guards and settings. It marks each setting saved or default and prints no value. Offer the settings the user may want on, and change a setting only after the user's yes for that setting, one yes per setting. Store each by editing its key in `$OC/olivercode.local.json` in the form `docs/REFERENCE.md` ("Folder structure") gives, and keep every other key.

## The two decisions only a human can make

Bring the user exactly these two, each with your recommendation and its evidence. Never decide one silently, and keep the full inventory out of the question.

**1. For each existing rules file: global, repo-specific, or personal?**
The whole adoption. Most setups tangle all three in one file.
- *every project* (applies everywhere) → `~/.claude/rules/`, one new file per topic, which Claude Code loads in each session
- *repo-specific* (true of one product only) → that repo's `CLAUDE.md`
- *personal/business* (voice, GTM, hiring) → their own user-skills area, outside the framework
- *cannot classify* → leave it exactly where it is and say so
Present as a table with your proposed bucket per item. Get agreement before moving anything.

**2. Which repos are live?**
`discover` lists what exists. Run `olivercode repos` to ask the user which of those repos OliverCode governs and whether to bring every included one to a working state; it excludes an archived repo with no question and saves the answers, so no later run asks again. Do not name a repo the user did not confirm.

## Procedure

Follow `docs/SETUP.md` Steps 0 to 5 in order, from the OliverCode checkout. It holds every command. Skip each step it sends to `docs/MAINTAINING.md`. At each step, an agent also does this:

- **Step 1, inventory.** Pass every root the user's code lives under to `discover`. Then tell the user two things they rarely know. A rules file named `AGENTS.md` or `.cursorrules` never auto-loads in Claude Code. A real directory in `~/.claude/skills/` has no backup anywhere. Any repo under `~/Documents`, `~/Desktop` or a cloud-sync folder moves under `repoRoot`, with `~/Developer/Repos` the suggested folder, by a fresh clone plus its untracked files, because sync services evict working files when the disk fills. Ask the user to confirm each move before you make it, and leave the original in place until they confirm the new clone. Install nothing unasked
- **Step 2, install.** Run `olivercode install --show-allow` first and show the user the proposed allow rules with the one line each says it permits. Ask once: "Add these rules to your allow list?" Save only a no, by editing the key `addAllowRules` to `false` in `$OC/olivercode.local.json` before install runs, and keep every other key, as `docs/REFERENCE.md` ("Folder structure") gives. On a yes, install writes them. On a no, run install and tell the user that `olivercode health` will fail until they are added. Run it only after the user sees decision 1, because their existing `~/.claude/CLAUDE.md` is often their whole ruleset
- **Step 3, merge rules.** Write nothing outside `~/.claude/rules/` without the yes from decision 1
- **Step 4, repos.** Run "Set up one repo" below for each repo the user confirmed
- **Step 5, reconcile.** Ask before deleting any backup
- **Keep the machine awake.** Apply the sleep line `olivercode health` prints, because a Mac that sleeps stops every session while the owner is away. Name the System Settings path or the `caffeinate -dimsu` command it gives

## Set up one repo

Run this for each repo in a first setup, and again for any later repo. "Set up this repo" means the repo the chat is in; when `~/.claude/CLAUDE.md` does not link into OliverCode, do Steps 0 to 3 first. In an unattended or headless session, change nothing: report what each step would do. Take the steps in order, with the commands under the same names in `docs/SETUP.md` Step 4. At a step that fails, stop and say why.

1. **Origin.** Ask once which tag the repo has: PII free and portable, the default, or private only, which needs a reason. Private only goes in `docs/PII-GATE.json` as `"privateOnly": "<reason>"`, committed with the setup, and a repo GitHub reports public still runs the PII scan. With no origin, ask whether the repo is private or public. Only after the yes, create the GitHub repo by name and add it as origin, before bootstrap. Stop for an origin outside GitHub or a repo that belongs to another device. A repo outside `repoRoot` moves first, as in Step 1
2. **Rules.** Draft the merge of the repo's other rules files (`AGENTS.md`, `.cursorrules` and the like) into its `CLAUDE.md`. Never invent repo content: when a file has none left, say so and ask
3. **Bootstrap.** Show the dry run and the rules merge, naming each OVERWRITE. After one yes for both, merge, bootstrap and fill each `<...>` placeholder in a new `CLAUDE.md`. Run `ls` on every path you leave in it. Write `docs/SYSTEM-MAP.md` with a mermaid diagram and a `## Features` table when the repo has code a person runs, or name both to the user as still to write. A repo of only content or settings needs neither
4. **Validation command.** Read the repo for its real one: `scripts/validate.sh`, a `validate` or `check` script in `package.json`, or the command its `CLAUDE.md` names. Ask only when you find none or several. Call one the runner would miss from `scripts/validate.sh`. Name the command and the backlog config in `CLAUDE.md`, then run it. It must exit 0. When it fails naming a gap in OliverCode ("no test runner was found"), or the repo holds more than one of the stack files `scripts/validate.sh` checks for (`package.json`, a pytest config, `go.mod`, `Cargo.toml`, `pom.xml`, `build.gradle`, `Gemfile`, `Rakefile`, a `.sln`/`.csproj`, `composer.json`, `Package.swift`, a `Makefile` test target), ask the user once for this repo's test commands, write them to `tests.commands` in `.olivercode/policy.json`, run `olivercode gap "OliverCode's test-runner detection does not know this repo's stack" --fix "tests.commands in .olivercode/policy.json names the repo's own test commands" --undo "remove tests.commands from .olivercode/policy.json"`, show the draft it prints, and post it only on the user's yes
5. **Board.** Check that the default branch is checked out and level with origin. Name in your question any commit the push would send besides the setup commit, as in a new repo with history. Show the board dry run, say that you will set up the board, file a setup story, commit the setup files and push them to that branch, and ask once. After the yes, set up the board. Tell the user that filing a story adds its card, and closing it sets Status to Complete. For issues opened or closed elsewhere, they can turn on "Item closed" and "Auto-add to project" with the steps the command prints, or ask for a board sweep. The OliverCode checkout gets no board
6. **Commit and push.** File the setup story via `backlog` with Status Backlog, so no run builds it. Commit the setup files alone, by explicit path, and push. Leave the user's other changes. When a gate refuses, report it and do not bypass it
7. **Probe.** Run `bash "$OC/scripts/qa/probe-secret-gate.sh"`. Quote its actual output. Anything but PASS means the gates are not proven, so say that hook enforcement fails open (`docs/GATES.md`), fix it and probe again
8. **Repo fixes.** Continue into "Fix failing repo standards" for this repo, citing the setup story, then "Public repo protections". Push the fix commits after the user's yes
9. **Health.** The repo is set up only when `olivercode health` reports no failure for it. Name each one left. Then close the setup story via `backlog`
10. **privateRepos.** List a private repo the user wants listed only after its setup commit is on origin, keeping the other entries. Tell them its main checkout then takes landed work only: changes are made in a worktree and landed with `olivercode land`
11. **First story.** Ask what to build. File it via `backlog` as Ready with a Size and a `Files area:` line. Say that a drain builds it in a headless session and pushes to the repo's default branch, and ask. After the yes, run `olivercode drain REPO`, which detaches at once with "Drain started", then give the repo's own Issues link, `https://github.com/OWNER/REPO/issues?q=sort%3Aupdated-desc` from its origin, to follow it on GitHub, and wait with `olivercode watch REPO --until-exit` in the background yourself, without offering it to the user. Setup ends when the story has landed. Otherwise say why, from the drain output and the story's comment

## Fix failing repo standards, one repo at a time

Use when the user asks to fix their repo standards, or when `olivercode health` fails a repo standard. Walk each failing repo in turn. Change nothing in a repo until the user approves it.

1. Run `olivercode health` and list each failure under "Repo standards" by repo, with its requirement, its reason and its fix line
2. For the repo, show its `git -C REPO status --short -- .githooks`, each hook that differs from its template, and what each fix would write or replace
3. Ask for one choice: apply, record an exception, or leave it. Wait for the answer. With no answer, or in an unattended run, change nothing in that repo and go to the next

On apply, change only that repo, in this order:

a. Bootstrap, only when health names managed files: `olivercode bootstrap REPO`. It keeps the hooks the user changed by hand
b. Run `olivercode health` again, then run the ignore and validation fix lines it prints
c. Policy, when health names permission-policy: `olivercode policy init REPO`
d. Hooks: `olivercode sync-hooks REPO --commit --story STORY`, with the story reference the user gives. It commits that repo's hook files and no other repo
e. Commit the remaining files by explicit path with the story reference, through the repo's own gates. If a gate refuses, report the refusal, do not bypass the gate, and do not push
f. Run `olivercode health` again and report that repo's result

On an exception, only on the user's choice: add one line under "Contract exceptions" in that repo's `docs/repo-structure-contract.md`, in the form `- <id>: <reason>. Expires YYYY-MM-DD`, with the user's reason and expiry date. Commit it with the story reference. Health then prints it as an exception.

## Public repo protections

After bootstrap, for each live repo, read `gh api repos/OWNER/REPO --jq .visibility`. For a public one, also read `gh api repos/OWNER/REPO/interaction-limits`, where `{}` means no limit. When a read fails, say that protection was not checked and offer no change.

**Privacy.** On a public repo, say that commits, author addresses, issues and comments are visible to anyone, and to commit with a noreply address and keep secrets and personal data out. For any repo, public or private, never change its visibility, and say how the user can: on GitHub, the repo's Settings, General, Danger Zone, "Change repository visibility".

**Comment limit.** Offer one only when none is set or the one set ends within 30 days. Ask about one repo at a time, and state:
- the current limit and its end date, or that none is set
- the new level and length: the current level, or `collaborators_only` when none is set, for `six_months`, the longest GitHub allows
- who could no longer comment, open issues or open pull requests: with `collaborators_only`, everyone but collaborators. With `contributors_only`, anyone who is neither a collaborator nor has a commit on the default branch. With `existing_users`, accounts under 24 hours old that have not contributed and are not collaborators

Only after the user's yes for that repo, set exactly what you stated, once: `gh api -X PUT repos/OWNER/REPO/interaction-limits -f limit=LEVEL -f expiry=LENGTH`. Then read it back and report the level and end date. If the write or the read back fails, report it and do not retry.

Change no setting on a no, on no answer, in an unattended run, or where the limit in place lasts longer or is stricter than the new one.

## Tune the user's setup

Use when the user asks to optimize their setup. Read `olivercode health`, `olivercode guide tour` and their repos' rules and validation commands. Offer one change at a time, with its evidence. Each changes the user's repos, their board or their own settings, never an OliverCode file that git tracks. Make it only after a yes for that change. In an unattended session, change nothing.

## Output

Report what moved (from where, to where, verified at the destination), what stayed and why, what you could not classify with the question they need to answer, the quoted enforcement probe, and where the backups are.

## Closing lines

As the last step, run `olivercode guide status` and show the user its output. It gives the two ways to follow work, in the chat or on GitHub, so the user never needs a terminal.
