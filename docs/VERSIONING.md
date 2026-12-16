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

See `docs/MAINTAINING.md` under "Before a release" for the checks the owner runs and what `olivercode promote` does. The key rule: main moves only after the owner approves the release in words.

To undo one part for a main user, run `git revert <commit>` on main and then `olivercode update`.

## Where the version shows

`olivercode health` keeps printing how many commits a checkout is behind upstream, and the `stable` tag still marks the last commit the owner confirmed. `VERSION` tells a reader which release a checkout holds, and `CHANGELOG.md` tells them what changed and what to do about a MAJOR.
