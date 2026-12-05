# Versioning

OliverCode has one version, MAJOR.MINOR.PATCH, held in `VERSION` and described in `CHANGELOG.md`. The version moves at most once per day of activity, and the daily cut decides every bump from this file with no owner step.

## How the version moves

`olivercode version-cut` (a launchd job runs it nightly, and `--schedule` installs the job) reads every commit that reached main since the previous cut and does one of two things:

- No commit since the previous cut makes no new version
- Any other run sets `VERSION` to the next number and writes that version's `CHANGELOG.md` section, headed with its date and grouped by story

Each number counts up on its own and never rolls over, so 1.9.0 is followed by 1.10.0. A MAJOR bump zeroes MINOR and PATCH, and a MINOR bump zeroes PATCH. The first cut set 1.0.0, because OliverCode is in daily use.

No ordinary commit edits `VERSION` or `CHANGELOG.md`. The `version-files` commit gate refuses one, and only the cut, which sets `OLIVERCODE_VERSION_CUT=1` for its own commit, may write them.

## What each number means

The cut picks the highest level any commit since the previous cut reaches.

| Level | A story did this | Example |
|---|---|---|
| MAJOR | Removed or renamed a command, skill, gate, config key or file layout that a user or fleet repo relies on | A story removes `olivercode land`, or renames `docs/AUDITED.txt` |
| MINOR | Added a command, skill, gate or file the reader uses | A story adds `olivercode drain` or a new skill under `skills/` |
| PATCH | Only fixed or trimmed something that already existed | A story makes `olivercode land` retry a push, or shortens a message |

A change that would move MAJOR is held to the next cut, which batches every breaking change since the previous cut into one MAJOR. The CHANGELOG section names the reason for the MAJOR and holds an upgrade note for each breaking story, taken from the `Upgrade:` line in the commit body when it has one.

## The rules the cut reads

The block below is the only rule list. The cut reads it as JSON, so an edit here changes the next cut. A commit counts as MAJOR only when it deletes or renames a file that matches a `major.paths` pattern, whatever its subject says. It counts as MINOR when its subject holds a `minor.words` entry or when it adds a file that matches a `minor.paths` pattern. Any other commit is PATCH. Patterns use shell wildcards, and a `*` crosses folders.

```cut-rules
{
  "major": {
    "paths": ["skills/*/SKILL.md", "core/hooks/gates/*", "scripts/lib/cmd_*.py", "docs/CONTRACT.md", "shared/*.json"]
  },
  "minor": {
    "words": ["add", "adds", "added", "brings back", "new"],
    "paths": ["skills/*/SKILL.md", "core/hooks/gates/*", "scripts/lib/cmd_*.py", "core/templates/project/*", "shared/*.json"]
  }
}
```

## How a release to main is cut

`olivercode promote` only fast-forwards main to staging's head, so it cannot move main to a release branch. Staging's own commits are never rewritten or force pushed. Build the release branch from main's head when no drain runs, so each commit holds one capability's share of the difference between main and staging's head, and work staging added then removed appears in none. The last tree equals staging's head tree.

Run the repo's validation on each commit's tree, and again on the final tree with only that commit reverted. A commit that fails either run is joined with the commit it depends on, and the two are tested again as one. Show the owner each commit with its capability, files, stories and both results, and move main only after the owner approves the list in words.

Then tag main's old head `archive/main-<date>`, the name `promote` uses, and push the release branch's head to main. Next, before any later `olivercode promote`, run `git merge -s ours <release branch>` on staging and push it: the tree stays staging's, and main becomes an ancestor of staging, which `promote` requires.

To undo one part for a main user, run `git revert <commit>` on main and then `olivercode update`.

## Where the version shows

`olivercode health` keeps printing how many commits a checkout is behind upstream, and the `stable` tag still marks the last commit the owner confirmed. `VERSION` tells a reader which release a checkout holds, and `CHANGELOG.md` tells them what changed and what to do about a MAJOR.

The cut and its docs check ship to fleet repos as managed files (`version_cut.py` and `docs_check.py` in `core/templates/project/scripts/`), so a fleet repo runs the same rules from its own `docs/VERSIONING.md`.
