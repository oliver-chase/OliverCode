---
name: olivercode-adoption
description: "Use when adopting OliverCode into a machine the user forked or cloned. Triggers: 'set up OliverCode', 'onboard my repos', 'point my CLAUDE.md files at OliverCode', 'fix my repo standards'. Also use when a fresh OliverCode checkout needs to get running. Walks the whole install: discover what exists, classify it, install activation, list the repos, install enforcement, prove the gates block. Works for a clean machine or a messy existing setup. Optimizes and points. Never amputates."
---

# OliverCode adoption

Drive the whole setup so the user does not have to read the documentation first. You read it.
They answer questions. `$OC/docs/SETUP.md` is the reference contract — consult it when you
need detail. The user never has to read it.

## The rule that governs everything here

**Optimize. Never amputate.** You are pointing existing rules at a shared home and keeping
them. A rule you cannot classify is a rule you keep and flag. Never delete a user's config
because it looks redundant — redundancy is their call.

`install` backs up what it replaces. Keep each backup until the user confirms the result.

## Run this before anything else

```bash
OC="$(dirname "$(readlink ~/.claude/CLAUDE.md 2>/dev/null)" 2>/dev/null)"
[ -f "$OC/docs/RULES.md" ] || OC="$(git -C "$(dirname "$(readlink -f ~/.claude/skills/olivercode-adoption/SKILL.md 2>/dev/null)" 2>/dev/null)" rev-parse --show-toplevel 2>/dev/null)"
[ -f "$OC/docs/RULES.md" ] || echo "Cannot find the OliverCode checkout. Ask the user where it is and set OC to that folder."
```

The OliverCode checkout stays as it was cloned: edit no file in it, commit nothing in it, and file no story on it. Its rehearsal and validation (`bash "$OC/scripts/qa/rehearse-install.sh"`, `bash "$OC/scripts/validate.sh"`) are maintainer-only, so do not run them for the user.

After install, point the user to "How work runs" in README.md and do not restate it. Then give the tour: run `olivercode guide tour` and show it one group at a time: commands, skills, scheduled jobs, gates, guards and settings. It marks each setting saved or default and prints no value. Offer the settings the user may want on, and change a setting only after the user's yes for that setting, one yes per setting. Store `auditMode` with `python3 "$OC/skills/audit/scripts/audit_mode.py" set full|gated`. Store any other by editing its key in `$OC/olivercode.local.json` in the form `docs/SETUP.md` ("Folder structure") gives, and keep every other key.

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
`discover` lists what exists. Only the user knows which repos are live, which they retired, and
which they do not want governed. Do not name a repo they did not confirm.

## What you discover and the user confirms

- **Each repo's validation command.** Read the repo: `scripts/validate.sh`, a `validate` or `check` script in `package.json`, or the command its `CLAUDE.md` names. Propose what you find, and ask only when you find none or several

## Procedure

Follow `docs/SETUP.md` Steps 0 to 8 in order, from the OliverCode checkout. It holds every command. Skip each line it marks maintainer-only. At each step, an agent also does this:

- **Step 1, inventory.** Pass every root the user's code lives under to `discover`. Then tell the user two things they rarely know. A rules file named `AGENTS.md` or `.cursorrules` never auto-loads in Claude Code. A real directory in `~/.claude/skills/` has no backup anywhere. Any repo under `~/Documents`, `~/Desktop` or a cloud-sync folder moves to `~/Developer/Repos` by a fresh clone plus its untracked files, because sync services evict working files when the disk fills. Ask the user to confirm each move before you make it, and leave the original in place until they confirm the new clone. Install nothing unasked
- **Step 2, install.** Run `olivercode install --show-allow` first and show the user the proposed allow rules with the one line each says it permits. Ask once: "Add these rules to your allow list?" Save the answer with `save_local` before install runs: `True` on a yes, `False` on a no, as `python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); from lib.local_config import save_local; save_local({"addAllowRules": False})' "$OC/scripts"`. On a yes, install writes them. On a no, run install and tell the user that `olivercode health` will fail until they are added. Run it only after the user sees decision 1, because their existing `~/.claude/CLAUDE.md` is often their whole ruleset. `install` makes its own backup, so never copy one first
- **Step 3, merge rules.** Write each rules file that applies to every project under `~/.claude/rules/` as a new file, and never overwrite or remove one that is there. Every path in a rules file must resolve from any directory, so write OliverCode's own files as `$OC/...`
- **Step 4, repo `CLAUDE.md` files.** Run `ls` on every path you leave in the file, because an agent silently proceeds past a pointer that does not resolve. Never invent repo content: when a file has none left, say so and ask
- **Step 5, find the repos.** Run `olivercode discover --root DIR`, name each private repo in `privateRepos`, and record each repo's validation command the user confirmed, since `discover` does not report it
- **Step 6, enforcement.** Tell the user plainly when hook enforcement fails open (`docs/GATES.md`), and point at `docs/SETUP.md` ("Troubleshooting")
- **Step 6, board.** Each of the user's repos gets its board with `olivercode backlog-setup DIR --apply`, one per confirmed repo. The OliverCode checkout gets none. Tell the user that filing a story adds its card, and closing it sets Status to Complete. For issues opened or closed elsewhere, they can turn on "Item closed" and "Auto-add to project" with the steps `backlog-setup --apply` prints, or ask for a board sweep, which changes a card only after they approve
- **Step 7, proof.** Quote the probe's actual output. A commit that succeeds means the hooks are not installed
- **Step 8, reconcile.** Ask before deleting any backup
- **Keep the machine awake.** Apply the sleep line `olivercode health` prints, because a Mac that sleeps stops every session while the owner is away. Name the System Settings path or the `caffeinate -dimsu` command it gives

## Fix failing repo standards, one repo at a time

Use when the user asks to fix their repo standards, or when `olivercode health` fails a repo standard. Walk each failing repo in turn. Change nothing in a repo until the user approves it.

1. Run `olivercode health` and list each failure under "Repo standards" by repo, with its requirement, its reason and its fix line.
2. For the repo, show its `git -C REPO status --short -- .githooks`, each hook that differs from its template, and what each fix would write or replace.
3. Ask for one choice: apply, record an exception, or leave it. Wait for the answer. With no answer, or in an unattended run, change nothing in that repo and go to the next.

On apply, change only that repo, in this order:

a. Bootstrap, only when health names managed files: `olivercode bootstrap REPO`. It keeps the hooks the user changed by hand.
b. Run `olivercode health` again, then run the ignore and validation fix lines it prints.
c. Policy, when health names permission-policy: `olivercode policy init REPO`.
d. Hooks: `olivercode sync-hooks REPO --commit --story STORY`, with the story reference the user gives. It commits that repo's hook files and no other repo.
e. Commit the remaining files by explicit path with the story reference, through the repo's own gates. If a gate refuses, report the refusal, do not bypass the gate, and do not push.
f. Run `olivercode health` again and report that repo's result.

On an exception, only on the user's choice: add one line under "Contract exceptions" in that repo's `docs/repo-structure-contract.md`, in the form `- <id>: <reason>. Expires YYYY-MM-DD`, with the user's reason and expiry date. Commit it with the story reference. Health then prints it as an exception.

## Public repo protections

After Step 6b, for each live repo, read `gh api repos/OWNER/REPO --jq .visibility`. For a public one, also read `gh api repos/OWNER/REPO/interaction-limits`, where `{}` means no limit. When a read fails, say that protection was not checked and offer no change.

**Privacy.** On a public repo, say that commits, author addresses, issues and comments are visible to anyone, and to commit with a noreply address and keep secrets and personal data out. For any repo, public or private, never change its visibility, and say how the user can: on GitHub, the repo's Settings, General, Danger Zone, "Change repository visibility".

**Comment limit.** Offer one only when none is set or the one set ends within 30 days. Ask about one repo at a time, and state:
- the current limit and its end date, or that none is set
- the new level and length: the current level, or `collaborators_only` when none is set, for `six_months`, the longest GitHub allows
- who could no longer comment, open issues or open pull requests: with `collaborators_only`, everyone but collaborators. With `contributors_only`, anyone who is neither a collaborator nor has a commit on the default branch. With `existing_users`, accounts under 24 hours old that have not contributed and are not collaborators

Only after the user's yes for that repo, set exactly what you stated, once: `gh api -X PUT repos/OWNER/REPO/interaction-limits -f limit=LEVEL -f expiry=LENGTH`. Then read it back and report the level and end date. If the write or the read back fails, report it and do not retry.

Change no setting on a no, on no answer, in an unattended run, or where the limit in place lasts longer or is stricter than the new one.

## Output

Report what moved (from where, to where, verified at the destination), what stayed and why, what you could not classify with the question they need to answer, the quoted enforcement probe, and where the backups are.

## Closing lines

As the last step, run `olivercode guide status` and show the user its output. It gives the steps to follow a run from a terminal, which cost no model turn, so the user never has to ask a thread for status.
