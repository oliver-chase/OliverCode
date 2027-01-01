---
name: backlog
description: >
  Owns the GitHub Project of a repo whose CLAUDE.md names a backlog-config.json. Files, closes and sweeps
  the board's items. Trigger on "file this", "add a story", "add an epic", "close this out", "backlog status", "where are we",
  "groom the backlog", "board hygiene", "heads down", "drain to 0", "I'll be away", "finish everything", "how's it going",
  or new scope a skill names to track.
---

# Backlog

Every script below runs from this skill's folder, and command shapes live in `references/project-fields.md`. Its tests run from `scripts/` with `python3 -m unittest discover -p "test_*.py"`.

## Which repo, which config

Before running anything, read the `CLAUDE.md` of the repo the work is in for the line that names its `backlog-config.json`. Never ask the owner for the path when that line exists, and never guess one. A `CLAUDE.md` with no such line means the repo has not adopted the backlog: say so and ask whether to run `backlog-setup`. On a yes, run `olivercode backlog-setup` (add `--apply` to create the Project and write `docs/backlog-config.json`) and name the file in `CLAUDE.md` in the same session.

Verify it with `python3 scripts/check_board_hygiene.py --config CONFIG --verify-config`. It stops a config in one of three states, and two actions cover them. On any stop, file, comment and edit nothing, then take the action for that state:

- **Placeholders or fork**: the config still holds the example's values, or its repo is not the git origin of its folder, a fork that inherited the owner's config. Run `olivercode backlog-setup --apply` with origin on the user's own repo, which creates its Project and writes the config
- **No push access**: the account cannot push to the repo, or its push access was not read. Run nothing; name the repo and the missing access, and ask the owner for a repo the account can push to

Never hardcode a repo, Project or field ID.

## Check the board against the baseline

Run `python3 scripts/check_board_hygiene.py --config CONFIG --verify-baseline`. It compares the Project's fields with `shared/kanban-baseline.json` (`docs/RULES.md`, "The backlog"), prints each difference with its fix and never edits a board. `references/project-fields.md` ("Baseline check") has the offline option and the repair path.

## Save every ask

The rule is in `docs/RULES.md`, "The backlog": every owner request that changes files becomes a story before work starts, and the procedure is "File a story or epic" below. A calling skill says "file via `backlog`" and does not repeat that procedure.

When you state a problem you will not fix in this turn, record it with `olivercode found add "TEXT"`. Close it with `olivercode found done ID --story N` once filed, or `--reason "TEXT"` when it needs no story. The Stop hook holds the turn until each is closed.

## File a story or epic

1. **Search first.** Search the open stories (command in `references/project-fields.md`, "Search before creating"). A request that duplicates an open story is added to it as a comment. Then search the closed ones for an idea the owner already rejected:
   `gh api -X GET search/issues -f q="repo:$REPO is:issue is:closed reason:\"not planned\" <topic>" --jq '.items[] | "\(.number) \(.title)"'`
   A match is shown to the owner with its number, title and the closing comment that gives the reason. File nothing until the owner decides whether the new request overturns it. Record what you searched and found on the story's `Existing coverage checked:` line.
2. **Classify the work.** A quick fix is committed inline with no Project item, as `docs/RULES.md` ("The backlog") sets out, and a repo's own quick-wins convention wins. Where the repo's docs/PRODUCT.md has a Scope test, apply it before filing, rewriting or starting a story. Real new scope is filed before it is built. One request is one story for the whole job, at or below size M; a larger one is an epic of stages, with stage 0 naming the exact files (`references/story-template.md`, "A job over size M"). A story that needs Discovery, as `references/story-template.md` lists, earns the role read in step 3, below, and `check_story_format.py --new` fails its title when no `read-roles` brief names it. Two cases need no read brief: a headless session, and a machine whose `~/.claude/settings.json` lacks the `pretool_guard.py` hook (hooks not installed). A small story needs no read. A quick fix earns no story and no read and stays on its own path. File no story for a step only the owner can take (an account sign-in, a device in hand, a purchase): when a finding's whole work is such a step, create no story and name the step in one line in the reply. A finding with work the agent can do files that work alone.
3. **Run the role read for a story that needs Discovery, then a second opinion on a risky change, both before the body is written.** A small story that needs no Discovery skips the role read and records no read on its body. For each story or epic that needs one, gather the facts the roles will read, with no model call, into one facts file: run each read-only command the repo's docs/PRODUCT.md (`references/product-brief.md`) lists under its data sources and `check_story_format.recent_repairs` for the function the ask names, give the draft body a `Files area:` line naming the likely paths, since the body is not written yet and `map_rows` reads only that line, then call `brief.map_rows(body, repo, open_stories, that_output, facts_file)` to add the `docs/SYSTEM-MAP.md` job rows and the open stories whose Files area overlaps the ask, and write it all to the one facts file, since the roles run no command themselves. Start one agent, `read-roles`, with a short brief naming the ask, the exact story title (one brief may name several), the repo path and the facts file, and no chat history, and never a fork of the session. Write its return as one decision brief: the evidence read, how it works today, options with their reasons, the recommendation and the measure. Once the story is filed, post the decision brief as a comment on it. The story's `Discovery:` line is an inline brief (`references/story-template.md`) and names that comment only when the role read ran. When it returns open questions, ask the owner every one of them in one round before filing, each with its recommended answer so a yes accepts it, and file only after they are answered; when nothing is open, ask nothing and proceed. A design or architecture question that files no story is answered in chat from the decision brief, with no story filed until the owner says yes. A builder, a drain or a heads-down run builds the story it is given and starts no role agent, since this read runs only here, before filing. Separately, get a second opinion on a risky change only: when the change touches a live account, money, security or anything that cannot be undone, start one more fresh read-only reviewer (`subagent_type: Explore`) with a short brief: the owner's request, the repo path and the files to read. Never send it the chat's history or the session's answer, and never fork the session, since a fork inherits both. When the two answers differ on fit, size, overlap or approach, name each difference to the owner, recommend one with the reason, and write the story only after the owner picks. When they agree, record `second opinion agreed` on the `Existing coverage checked:` line. Any other change starts no second agent: record `second opinion skipped` and why on that line.
4. **Write the body** from `references/story-template.md`. What the chat and the owner settled is filed in that same turn, never as "look into this": read the code first and write its `Change:` and `Tests:` lines. Pick the open epic whose goal the request serves. When none fits, file an epic first with `Work type: Epic`: the container whose body lists its stories and carries no `Epic:` line. Answer the fit check and write the `Repeatable:` and `Left out:` lines as the template's item 6 says. Write the fewest scenarios that meet the request.
5. **Check the body** with `python3 scripts/check_story_format.py BODY_FILE --title "TITLE" --new --config CONFIG` and fix every part it prints. A story needs a `Files area:` line, and the check lists each open story that names one of the same files. Add the new scenarios to that story, or name its number in `Existing coverage checked:` and say why the work is separate. `--offline` is for a scan with no network only.
6. **Check its fit, then file it.** Run `olivercode board fit BODY_FILE --title TITLE --config CONFIG`. It adds one `Related:` line for each open story whose Files area shares a file or folder with this one, and prints each Files area path that is not on origin's copy of the branch stories land on (main, or the `engineBranch` of an OliverCode checkout, fetched first) and that no `Creates:` line names, with the ref it read. It also prints the `docs/SYSTEM-MAP.md` rows that name a Files area path or its folder and the existing modules beside each `Creates:` file, so the choice to edit or create is made on what is there. Fix a printed path, or add a `Creates:` line for a new file, and file the story either way. It calls no model. Then create it with the batch command in `references/project-fields.md`.
7. **Set Status, Priority, Size and Work type every time.** Status is `Backlog` when the item needs a decision or has a hold that no `Blocked by:` line names, and `Ready` when the next action is clear and the only hold is the stories its `Blocked by:` line names, since the drain holds it until they close. A request the owner wants now goes in `Ready`, and the session starts it after filing. Priority is the audit's scale (P0 to P2, `skills/audit/SKILL.md`, "Priorities"). Priority and Size are a per-item judgment, never copied from a template or left blank. The queue coalesces these writes and accepts them during a hold. A story that waits on anything other than a `Blocked by:` story in the same repo, such as work in another repo or a decision, is created with `-f 'labels[]=held-in-backlog'` on its create call and stays in Backlog, since a heads-down run never promotes it. When what it waited for is done, remove that label with `gh api -X DELETE repos/$REPO/issues/N/labels/held-in-backlog` and set the card to Ready.
8. **Filed from a plan doc?** Copy its reasoning into the issue body once, and delete the plan file in the same pass that files its last Step; daily maintenance files a story to delete any plan whose stories are all closed. Keep it while any Step or open question is unfiled or deferred.

## Work an item

A chat builds no story. It verifies the story or rewrites it, then starts the drain. Take items one at a time. Where the repo's docs/PRODUCT.md has a Scope test, apply it before rewriting or starting a story. Run `git fetch origin main` and list the branches and commits that name the story, since another session may have built it. Read the story in full and check it against the current code, tests and docs, since it may describe a state that has moved. On a conflict, show the owner the differences and wait for a decision. A match goes ahead to the drain. When the code has moved, rewrite the story with accurate Gherkin criteria and file prerequisite or follow-on stories through "File a story or epic", unless it is owner-gated, after an independent second reviewer's verdict is recorded as its second review. Write the version a reviewer names for an open P0 or P1 story through the hold below, run `check_story_format.py` without `--new` and `olivercode board fit` on it as in "File a story", comment the reason, release the hold as below, and record the reviewer's verdict as its second review. An open P2 story that is not Ready gets the finding as a comment only, and its builder makes the rewrite, because the code may move first. Then, once the story is Ready, start `olivercode drain REPO` in that turn with no owner confirm, which builds it in its own worktree. Follow it with `olivercode watch REPO --until-exit` in the background.

Every rewrite of an open story, a reviewer-named one included, is held while its new text waits: run `log_action.py --config CONFIG --story N --check-claim`; if another run or session claims it, leave the body unchanged and file the change as a story blocked by this one. Otherwise set the card to Backlog and comment that the story waits for its rewrite. Check the claim again before writing the body: if it is now claimed, write no body and file the change as a story blocked by this one. When the new text is written and checked, set the card to Ready, unless the story was in Backlog for another reason before the hold or something else blocks it. If the rewrite is refused or no longer wanted, say why on the story and return the card to the status it had. If the text waits for another story, a review or the write cap, the card stays in Backlog and the comment names what it waits for. A card write queued behind a GitHub hold or the write cap holds nothing until it is sent, and no code enforces this hold, so the claim check before each write still matters.

Skip a story that `log_action.py --config CONFIG --story N --check-claim` reports "claimed by" another run or session. The runner claims the story it builds.

Read and comment over REST, and spend GraphQL only as `references/project-fields.md` ("Spend GraphQL sparingly") states.

## Log every action

After each commit or finished piece of work, run `python3 scripts/log_action.py --config CONFIG --story N --agent NAME --role builder --commit HASH --files COUNT --result "one line"`. It posts one comment through `gh api`, and `--dry-run` posts nothing. Commit messages carry `(#N)`. Post a "landed in HASH" comment only after `git log -1` confirms the commit, never chained in the same command as the commit.

## Close a story or epic

1. **Complete it** with `python3 scripts/complete_story.py --story N --config CONFIG --evidence "files touched and what shipped"`. A refused check closes nothing and moves no card, and `references/project-fields.md` ("Complete a story") lists each check:
   - A story at or above `closeGateFromIssue` also needs `--evidence` to hold a `Run output:` line with the output of a live run of its own Gherkin scenario
   - The close posts the evidence, closes the issue through REST, sets Status to `Complete` and archives the card. The issue body is never rewritten, so the comment trail stays the record
2. **An owner action stays open.** An existing story only the owner can do (an account sign-in, a device in hand, a purchase) carries the `owner-action` label and a comment with the exact steps. No new one is filed (step 2 of "File a story or epic"). The audit's done check names it for the owner and counts every other open issue as unfinished.
3. **Update the parent epic.** Status does not follow sub-issue progress, so query `subIssuesSummary` (`references/project-fields.md`). A finished parent closes itself (`docs/RULES.md`, "The backlog"). A sub-issue deliberately deferred: the parent stays `In Progress` and the comment says why. Some complete, none deferred: move a `Backlog` or `Ready` parent to `In Progress`. Comment the real count either way.

## Heads down

See `references/heads-down.md` for details on heads down mode.

## Progress question

For "where are we", "how's it going" or "backlog status" in a repo whose CLAUDE.md names a backlog config, run `cd ROOT && olivercode where NAME` in the foreground, with ROOT from `git rev-parse --show-toplevel` and NAME its folder name. Report its lines as they are: what is building, what landed, the next Ready story, what needs the owner, today's drain spend and the problem line when it prints one. When the owner asks what was done, run `olivercode report --run` for the last heads down run, or `olivercode report --since HOURS` for a period they name, and answer with it in that chat. When the owner asks what was spent today, run `olivercode report` and give its first figure line: drain, chat and total dollars. Offer no watch command.

## Sweep the board

The sweep is read-only and changes nothing until the owner approves a fix. A stopped read (a reached limit, a failed call, a GraphQL rate limit) means it did not run, so say so and never report clean.

**After the last filing of a batch**, run only the required-fields and duplicate dimensions once: `python3 scripts/check_board_hygiene.py --config CONFIG --dimension fields --dimension duplicates --no-cache`. The full five-dimension sweep runs when the owner asks for it, when a person raises the backlog ("what needs triage", "groom the backlog", "board hygiene").

When the owner asks for a sweep, read the config path from the repo's `CLAUDE.md` and check all five dimensions unless the owner names one. Open with this message, word for word, with no other opening line and no closing recap.

> A tidy board shows at a glance what to work on next and where each item stands.
>
> I read your live GitHub Project board and report anything out of order across five dimensions. We go through each finding together, and I change nothing until you approve a fix.

`references/project-fields.md` ("Sweep dimensions") holds each rule in full.

Report every finding as one grouped list, or "Nothing due" when clean.

### Clear the findings

Clear required-fields and drift findings through `batch_project.py`, never a per-item edit loop. A drift finding is one of three kinds: for a closed issue whose card is not at the finished column, queue Status `Complete`; for an open issue whose card is at the finished column, queue its open status; for an open issue with no card, add the card. Then re-run `drift`.
