# Command shapes

`CONFIG` below is the path this repo's own `CLAUDE.md` names, per `SKILL.md`'s "Which repo, which config" section. Load it once, at the start of a run.

## Config shape

A new repo and every fork start from `$OC/shared/backlog-config.example.json`, whose `_comment` explains each key.

If a field or option is missing, re-fetch with `gh project field-list <number> --owner <owner> --format json` and update that repo's own config in the same session. Never guess an ID or skip setting a field because the ID isn't there yet.

## Load

```bash
REPO="$(jq -r '.repoOwner' "$CONFIG")/$(jq -r '.repoName' "$CONFIG")"
```

## Create + add + set

```bash
number=$(gh api -X POST "repos/$REPO/issues" -f title="<title>" -F body=@BODY_FILE --jq .number)
jq -n --argjson n "$number" '{issues: [{number: $n, fields: {status: "Backlog", priority: "P2", size: "S", workType: "Story"}}]}' |
  python3 "$OC/skills/backlog/scripts/batch_project.py" --config "$CONFIG" --input -
```

Create every issue first, then send one batch. `batch_project.py` validates config options, coalesces requests, adds missing cards, and updates up to 15 fields per mutation. During a hold it only queues work in `~/.olivercode/gh-project-queue.json`, and the gh-replay job sends the queued writes once the hold ends, with no rerun. Do not loop `gh project item-edit`.

## Search before creating

```bash
gh api -X GET search/issues -f q="repo:$REPO is:issue <topic>" --jq '.items[] | "\(.number) \(.state) \(.title)"'
```

## Spend GraphQL sparingly

`gh project`, `gh issue` and `gh api graphql` share one 5,000-point hourly GraphQL budget across every agent on the machine. The REST commands use the core budget, so read an issue, its comments and post a comment through `gh api repos/$REPO/issues/N` (and `.../comments`). Set a story's Status, Priority, Size and Work type in one `batch_project.py` run per story, and move its card once. `olivercode gh-limit report` prints the hour's GraphQL points and REST requests as separate lines, then each by session and command. `gh api rate_limit` costs nothing. `check_board_hygiene.py` reuses a board list under 10 minutes old (`--no-cache` reads live over REST).

## Check a parent Epic's real completion

```bash
gh api graphql -f query="{ repository(owner: \"$(jq -r '.repoOwner' "$CONFIG")\", name: \"$(jq -r '.repoName' "$CONFIG")\") { issue(number: <parent>) { subIssuesSummary { total completed } } } }"
```

GitHub allows 100 sub-issues per parent, and a link past that fails with GitHub's own error. The audit's `findings.py stories` opens a part-2 epic itself at 100, links the story there, and comments on the full parent. By hand, file or reuse a follow-on epic, link the story there, and name the follow-on epic in a comment on the full parent.

```bash
gh api -X POST "repos/$REPO/issues/<follow-on>/sub_issues" -F sub_issue_id="$(gh api "repos/$REPO/issues/<story>" --jq .id)"
```

## Find one issue's board item

This query reads the item ID for one known issue and costs one GraphQL call. Pick the node whose `project.number` equals `projectNumber` in the config.

```bash
gh api graphql -f query="{ repository(owner: \"$(jq -r '.repoOwner' "$CONFIG")\", name: \"$(jq -r '.repoName' "$CONFIG")\") { issue(number: <n>) { projectItems(first: 5) { nodes { id project { number } } } } } }"
```

## Complete a story

`complete_story.py` refuses a close that fails any check the skill lists, and a refused check closes nothing and moves no card. A failed write names what landed.

- **OliverCode repo:** a story in the OliverCode repo closes only when the installed checkout at `$OC` holds its commits. A checkout that is behind is updated once with `olivercode update` and checked again. A story that changes a hook needs that hook entry in `~/.claude/settings.json`
- **Launchd job:** a story whose files define or schedule a launchd job (a `launchd.job` or `launchd.schedule` call, or a plist `Label`) needs that job loaded. A label listed only as data, such as in the feature register, is not demanded, and a job is demanded only when its plist is in the LaunchAgents folder on this machine. Proving a story with a scheduled job needs macOS
- **Live line:** the closing comment has a `Live:` line naming the installed commit and each hook entry or job label that proves the fix is active. Every close by `complete_story.py` then ends its comment with `Closed by complete_story.py.`, after the Live line, which the sweep's `close-gate` dimension reads for a story at or above `closeGateFromIssue`
- **Entry and sub-issues:** a story needs a builder entry by an owner, member or collaborator. An epic (an issue with sub-issues) closes once every sub-issue is closed, at least one as completed, and `--evidence` names each sub-issue closed any other way. An open sub-issue refuses the close, and so does a run output line starting `FAILED (`. Every commit the builder entries name must be on origin's default branch, or on the owner's `engineBranch` for an OliverCode checkout: push first
- **Push and epic evidence:** `log_action.py --role builder` refuses an unpushed commit too, and an epic's `--evidence` holds `Run output:` as a story's does
- **Report close:** the drain adds `--report` for a story whose work was already met, once a fresh reader passed its report. No builder entry or commit is needed, `Run output:` is, and a branch `story/N` with a commit the default branch lacks refuses it
- **Unlogged build:** the close logs the builder entry itself when a commit on the landing branch names `(#N)` in its subject. Log it by hand with `log_action.py --role builder --agent-from-commit --commit HASH` only when no landed commit subject carries `(#N)`

## Baseline check

`python3 "$OC/skills/backlog/scripts/check_board_hygiene.py" --config CONFIG --verify-baseline` reads the Project's field list from `gh`. `--fields-file FILE` compares a saved `gh project field-list --format json` output with no network call. A config with no option ID for a baseline lane such as QA stays valid: add the lane to the Project, then copy its option ID from the field list into the config. `olivercode backlog-setup DIR --apply` makes the changes the check asks for and keeps every item's field values. Built-in workflows do not appear in the field list, so a pull-request workflow on the Project is turned off by hand.

## Sweep dimensions

Each dimension's `--dimension` name is in brackets.

- **Required fields** (`fields`): every open item has Status, Priority and Size, plus Work Type where the config defines it
- **Status drift** (`drift`): the finished column, such as `Complete` or `Done`, holds only closed issues, and no open column holds one. The board's own column names decide. Every open issue of the config's own repo is on the board
- **Duplicate cards** (`duplicates`): no issue has more than one card on the board, counted per repo and number, so the same number in two repos is two issues
- **Close gate** (`close-gate`): every Complete item numbered at or above the config's `closeGateFromIssue` has a comment ending in `Closed by complete_story.py.`, which only `complete_story.py` writes. A story closed through the API, `gh issue close` or the web has none and is listed with the fix: reopen it and run `complete_story.py`. A story closed as not planned has no such comment; its last comment by the repo's own people must name a replacement story (`#N`) or a finding, else it is listed as closed as not planned with no reason. A null or absent key switches the dimension off
- **Grooming** (`groom`): a Backlog or Ready item with a builder entry belongs in QA. An epic whose sub-issues are all closed belongs in the finished column, and one with some closed belongs in In Progress. Two open stories that are not epics may duplicate each other when their titles share at least three content words and at least 70% of all the words in both titles together

The board list, issue lists and comment history are read with explicit limits and pagination. Without `--config`, or with a path that holds no file, the script stops with one line that names `olivercode backlog-setup --apply` as the fix.
