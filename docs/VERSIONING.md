# Versioning

OliverCode has one version, MAJOR.MINOR.PATCH, held in `VERSION` and described in `CHANGELOG.md`. The owner decides every bump.

## How the version moves

The version moves by hand, in the release commit the owner approves. That commit sets `VERSION` to the next number and adds that version's `CHANGELOG.md` section, one paragraph per capability. No job or command writes either file.

Each number counts up on its own and never rolls over, so 1.9.0 is followed by 1.10.0. A MAJOR bump zeroes MINOR and PATCH, and a MINOR bump zeroes PATCH.

## What each number means

The release takes the highest level any change in it reaches.

| Level | A story did this | Example |
|---|---|---|
| MAJOR | Removed or renamed a command, skill, gate, config key or file layout that a user or fleet repo relies on | A story removes `olivercode land`, or renames `docs/AUDITED.txt` |
| MINOR | Added a command, skill, gate or file the reader uses | A story adds `olivercode drain` or a new skill under `skills/` |
| PATCH | Only fixed or trimmed something that already existed | A story makes `olivercode land` retry a push, or shortens a message |

The CHANGELOG section for a MAJOR names the reason and holds an upgrade note for each breaking story.

## How a release to main is cut

`olivercode promote` only fast-forwards main to staging's head, so it cannot move main to a release branch. Staging's own commits are never rewritten or force pushed. Build the release branch from main's head when no drain runs, so each commit holds one capability's share of the difference between main and staging's head, and work staging added then removed appears in none. The last tree equals staging's head tree.

Run the repo's validation on each commit's tree, and again on the final tree with only that commit reverted. A commit that fails either run is joined with the commit it depends on, and the two are tested again as one. Show the owner each commit with its capability, files, stories and both results, and move main only after the owner approves the list in words.

Then tag main's old head `archive/main-<date>`, the name `promote` uses, and push the release branch's head to main. Next, before any later `olivercode promote`, run `git merge -s ours <release branch>` on staging and push it: the tree stays staging's, and main becomes an ancestor of staging, which `promote` requires.

To undo one part for a main user, run `git revert <commit>` on main and then `olivercode update`.

## Where the version shows

`olivercode health` keeps printing how many commits a checkout is behind upstream, and the `stable` tag still marks the last commit the owner confirmed. `VERSION` tells a reader which release a checkout holds, and `CHANGELOG.md` tells them what changed and what to do about a MAJOR.
