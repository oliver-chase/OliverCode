---
name: backlog
description: >
  Owns the GitHub Project of a repo whose CLAUDE.md names a backlog-config.json. Files, closes and sweeps
  the board's items. Trigger on "file this", "add a story", "add an epic", "close this out", "backlog status",
  "groom the backlog", "board hygiene", "heads down", "I'll be away", "finish everything", "how's it going",
  "update", "status", "progress", or new scope a skill names to track.
---

# Backlog

Every script below runs from this skill's folder, and command shapes live in `references/project-fields.md`.

## Which repo, which config

Before running anything, read the `CLAUDE.md` of the repo the work is in for the line that names its `backlog-config.json`. Never ask the owner for the path when that line exists, and never guess one. A `CLAUDE.md` with no such line means the repo has not adopted the backlog: say so and ask whether to run `backlog-setup`. On a yes, run `olivercode backlog-setup` (add `--apply` to create the Project and write `docs/backlog-config.json`) and name the file in `CLAUDE.md` in the same session.

Verify it with `python3 scripts/check_board_hygiene.py --config CONFIG --verify-config`. It stops a config in one of three states, and two actions cover them. On any stop, file, comment and edit nothing, then take the action for that state:

- **Placeholders or fork**: the config still holds the example's values, or its repo is not the git origin of its folder, a fork that inherited the owner's config. Run `olivercode backlog-setup --apply` with origin on the user's own repo, which creates its Project and writes the config.
- **No push access**: the account cannot push to the repo, or its push access was not read. Run nothing; name the repo and the missing access, and ask the owner for a repo the account can push to.

Never hardcode a repo, Project or field ID.

## Check the board against the baseline

Run `python3 scripts/check_board_hygiene.py --config CONFIG --verify-baseline`. It compares the Project's fields with `shared/kanban-baseline.json` (`docs/RULES.md`, "The backlog"), prints each difference with its fix and never edits a board. `references/project-fields.md` ("Baseline check") has the offline option and the repair path.

## Save every ask

The rule is in `docs/RULES.md`, "The backlog": every owner request that changes files becomes a story before work starts, and the procedure is "File a story or epic" below. A calling skill says "file via `backlog`" and does not repeat that procedure.

## File a story or epic

1. **Search first.** Search the open stories (command in `references/project-fields.md`, "Search before creating"). A request that duplicates an open story is added to it as a comment. Then search the closed ones for an idea the owner already rejected:
   `gh api -X GET search/issues -f q="repo:$REPO is:issue is:closed reason:\"not planned\" <topic>" --jq '.items[] | "\(.number) \(.title)"'`
   A match is shown to the owner with its number, title and the closing comment that gives the reason. File nothing until the owner decides whether the new request overturns it. Record what you searched and found on the story's `Existing coverage checked:` line.
2. **Classify the work.** A quick fix the session finds on its own, such as a missing fallback or a stale word, is fixed inline with no Project item, and a repo's own quick-wins convention wins. Real new scope is filed before it is built. One request is one story, split only when it would name more than five code files; only code files count, and a change carries its tests and guide updates in its own story. A story that cuts code names a behavior a reader can check, such as one helper with every caller using it and every test still passing, and never a line count, because a builder cannot meet a line target without cutting test protections.
3. **Get a second opinion on a risky change only, before the body is written.** When the change touches a live account, money, security or anything that cannot be undone, start one fresh read-only reviewer (`subagent_type: Explore`) with a short brief: the owner's request, the repo path and the files to read. Never send it the chat's history or the session's answer, and never fork the session, since a fork inherits both. When the two answers differ on fit, size, overlap or approach, name each difference to the owner, recommend one with the reason, and write the story only after the owner picks. When they agree, record `second opinion agreed` on the `Existing coverage checked:` line. Any other change starts no second agent: record `second opinion skipped` and why on that line.
4. **Write the body** from `references/story-template.md`. Pick the open epic whose goal the request serves. When none fits, file an epic first with `Work type: Epic`: the container whose body lists its stories and carries no `Epic:` line. Answer the fit check in the body: adding to what exists is the default, so the body names what it extends (a new file states why no home fits), whether it is core or an add-on, what it replaces, its effect on size and always-loaded tokens, whether it passes `$OC/skills/audit/references/lenses.md`, and who it changes for: what changes for someone who only uses it, what changes for someone who maintains its code, what runs only for the maintainer, and how the person it affects learns of a failure. A story's `Repeatable:` line says `yes` with how its fix applies again, or `no` with why it is one time. Write the fewest scenarios that meet the request, and a `Left out:` line naming what a larger version would add and why it is left out.
5. **Check the body** with `python3 scripts/check_story_format.py BODY_FILE --title "TITLE" --new` and fix every part it prints. A story needs a `Files area:` line, and the check lists each open story that names one of the same files. Add the new scenarios to that story, or name its number in `Existing coverage checked:` and say why the work is separate. `--offline` is for a scan with no network only. In OliverCode, also run `python3 scripts/lib/repo_name_guard.py --text-file BODY_FILE` before any post.
6. **Check its fit, then file it.** Run `olivercode board fit BODY_FILE --title TITLE --config CONFIG`. It adds one `Related:` line for each open story whose Files area shares a file or folder with this one, and prints each Files area path that is not on origin's copy of the branch stories land on (main, or the `engineBranch` of an OliverCode checkout, fetched first) and that no `Creates:` line names, with the ref it read. Fix a printed path, or add a `Creates:` line for a new file, and file the story either way. It calls no model. Then create it with the batch command in `references/project-fields.md`.
7. **Set Status, Priority, Size and Work type every time.** Status is `Backlog` when the item needs a decision or has a hold that no `Blocked by:` line names, and `Ready` when the next action is clear and the only hold is the stories its `Blocked by:` line names, since the drain holds it until they close. A request the owner wants now goes in `Ready`, and the session starts it after filing. Priority is the audit's scale (P0 to P2, `skills/audit/SKILL.md`, "Priorities"). Priority and Size are a per-item judgment, never copied from a template or left blank. The queue coalesces these writes and accepts them during a hold.
8. **An XL or L item** gets an audit Story first, with a re-runnable command and a before and after count, then one fix Story per boundary (`references/story-template.md`, "Sizing an XL or L item").
9. **Filed from a plan doc?** Copy its reasoning into the issue body once, and delete the plan file in the same pass that files its last Step. Keep it while any Step or open question is unfiled or deferred.

## Work an item

Take items one at a time. Before building, run `git fetch origin main` and list the branches and commits that name the story, since another session may have built it. Read the story in full and check it against the current code, tests and docs, since it may describe a state that has moved. On a conflict, show the owner the differences and wait for a decision. A match goes ahead. When the code has moved, rewrite the story with accurate Gherkin criteria, file prerequisite or follow-on stories through "File a story or epic", and build it in that turn with no owner confirm, unless it is owner-gated, after an independent second reviewer's verdict is recorded as its second review. Write the version a reviewer names for an open P0 or P1 story through the hold below, run `check_story_format.py` without `--new` and `olivercode board fit` on it as in "File a story", comment the reason, release the hold as below, and record the reviewer's verdict as its second review. An open P2 story that is not Ready gets the finding as a comment only, and its builder makes the rewrite, because the code may move first.

Every rewrite of an open story, a reviewer-named one included, is held while its new text waits: run `log_action.py --config CONFIG --story N --check-claim`; if another run or session claims it, leave the body unchanged and file the change as a story blocked by this one. Otherwise set the card to Backlog and comment that the story waits for its rewrite. Check the claim again before writing the body: if it is now claimed, write no body and file the change as a story blocked by this one. When the new text is written and checked, set the card to Ready, unless the story was in Backlog for another reason before the hold or something else blocks it. If the rewrite is refused or no longer wanted, say why on the story and return the card to the status it had. If the text waits for another story, a review or the write cap, the card stays in Backlog and the comment names what it waits for. A card write queued behind a GitHub hold or the write cap holds nothing until it is sent, and no code enforces this hold, so the claim check before each write still matters.

Run `log_action.py --config CONFIG --story N --check-claim` and skip a story "claimed by" another session. Before editing, set it In Progress and replace `--check-claim` with `--agent SESSION --role claim`.

Read and comment over REST, and spend GraphQL only as `references/project-fields.md` ("Spend GraphQL sparingly") states.

## Log every action

After each commit or finished piece of work, run `python3 scripts/log_action.py --config CONFIG --story N --agent NAME --role builder --commit HASH --files COUNT --result "one line"`. It posts one comment through `gh api`, and `--dry-run` posts nothing. Commit messages carry `(#N)`. Post a "landed in HASH" comment only after `git log -1` confirms the commit, never chained in the same command as the commit.

## Close a story or epic

1. **Complete it** with `python3 scripts/complete_story.py --story N --config CONFIG --evidence "files touched and what shipped"`. A refused check changes nothing, and each check is listed in `references/project-fields.md` ("Complete a story"):
   - It needs a builder entry on the story, except on an epic (an issue with sub-issues), which closes once every sub-issue is closed, at least one as completed, and `--evidence` names each sub-issue closed any other way.
   - An open sub-issue refuses the close, and so does a run output line starting `FAILED (`.
   - Every commit the builder entries name must already be on origin/main, or on the owner's `engineBranch` for an OliverCode checkout. Push first.
   - A story at or above `closeGateFromIssue` also needs `--evidence` to hold a `Run output:` line with the output of a live run of its own Gherkin scenario.
   - The close posts the evidence, closes the issue through REST, sets Status to `Complete` and archives the card. The issue body is never rewritten, so the comment trail stays the record.
2. **An owner action stays open.** A story only the owner can do (an account sign-in, a device in hand, a purchase) carries the `owner-action` label and a comment with the exact steps. The audit's done check names it for the owner and counts every other open issue as unfinished.
3. **Update the parent epic.** Status does not follow sub-issue progress, so query `subIssuesSummary` (`references/project-fields.md`). A finished parent closes itself (`docs/RULES.md`, "The backlog"). A sub-issue deliberately deferred: the parent stays `In Progress` and the comment says why. Some complete, none deferred: move a `Backlog` or `Ready` parent to `In Progress`. Comment the real count either way.

## Heads down

**Offer it once** when the owner says they will be away, or asks to finish all the open work, in a repo whose CLAUDE.md names a backlog config. Offer only when no run is in progress, the owner has not said no to heads down in this chat, and the session is not headless. A message that says neither gets no offer. The offer is one chat question that gives these four facts:

- **What it does:** it builds the open stories it can in the repos named, lands and pushes each that passes, tidies the backlog without asking and asks only the questions that are the owner's to answer
- **How to ask:** say heads down, with hours, a dollar cap, a goal, other repos, or none of these. With no hours it runs until no story is left
- **How it stops:** say stop or run `olivercode drain --stop`. It also ends at its time, its cap or an empty queue, after the work in progress
- **What it spends:** builds and reviews use the signed-in Claude subscription's limits. New work stops at 100 US dollars at API prices unless another cap is named, and work in progress can pass that figure. Chat turns do not count against it

The offer also says the computer has to stay on, and that a Mac is kept from sleeping while the run lasts. Start a run only after the owner's yes.

When the owner says "heads down", with a time, a spending cap, both or neither, run each `python3` line from `$OC/scripts`.

1. **Start at once** with what was said, asking nothing first: `python3 -m lib.cmd_headsdown start REPO... [--hours H] [--cap DOLLARS] [--goal "TEXT"]`. Name the owner's repos in their order, else this one. Show a refusal as printed. Then tell the owner the cap in force and that stop ends the run.
2. **Follow in the background** with no time limit (a persistent Monitor, where a background command has one): `python3 -m lib.cmd_headsdown follow`. It prints only a new question or the run's end, so never poll or add a watch. If the app stops it, run the same line again.
3. **On a question**, ask it in the chat with its recommendation and what waits on it, and follow again as the output says. The run carries on. At the end, give the report.
4. **Record each answer** in the owner's words, in the background: `olivercode owner done ID --answer "TEXT"`. Its story gets one more judgement.
5. **On stop**, when the owner says stop while a run is in progress, run `olivercode drain --stop` and say the run ends after the work in progress.

**Only the owner answers** a release, a permission, spending, deleting, a public change, an account change or an outside write. Ask nothing else during the run. A run's groom, before its first drain and once its backlog grows by a quarter, applies its P1/P2 moves, blocker changes and exact duplicates without asking; every other sweep still asks.

When a drain stops a story because its builder shows a named file, caller or claim is false, the session rewrites that story at once through "Work an item" (the rewrite hold, then set it to Ready), with no question to the owner. A rewrite is not on the owner-only list above.

A question asked in chat is one plain sentence under 40 words that ends in a question mark, with the recommendation after it.

## Progress question

For "how's it going", "update", "status" or "progress" in a repo whose CLAUDE.md names a backlog config, run `olivercode watch` from ROOT, with ROOT from `git rev-parse --show-toplevel`, read its opening lines and stop it. Report what is building, what landed and the next Ready story, and what needs the owner from `olivercode owner list`.

Offer the watch line only when status names a run holding the repo: a `Run:` line, or a story under Building. Name the repo by its folder name, NAME, and write the line as `cd ROOT && olivercode watch NAME --until-exit`, last and on its own line. A session that runs it does so in the background, as the watch guard requires.

When this chat has already given the watch line, repeat it and say the live view needs no further asking. With no run holding the repo, status is the whole answer.

## Sweep the board

The sweep is read-only and changes nothing until the owner approves a fix. A stopped read (a reached limit, a failed call, a GraphQL rate limit) means it did not run, so say so and never report clean.

**After the last filing of a batch**, run only the required-fields and duplicate dimensions once: `python3 scripts/check_board_hygiene.py --config CONFIG --dimension fields --dimension duplicates --no-cache`. The full five-dimension sweep runs when the owner asks for it, when a person raises the backlog ("backlog status", "what needs triage", "groom the backlog", "board hygiene").

When the owner asks for a sweep, read the config path from the repo's `CLAUDE.md` and check all five dimensions unless the owner names one. Open with this message, word for word, with no other opening line and no closing recap.

> A tidy board shows at a glance what to work on next and where each item stands.
>
> I read your live GitHub Project board and report anything out of order across five dimensions. We go through each finding together, and I change nothing until you approve a fix.

`references/project-fields.md` ("Sweep dimensions") holds each rule in full.

Report every finding as one grouped list, or "Nothing due" when clean.

### Clear the findings

Clear required-fields and drift findings through `batch_project.py`, never a per-item edit loop. For a closed issue shown open, close it and queue Status `Complete`, then re-run `drift`.
