# Maintaining OliverCode

Steps and settings for the install that develops OliverCode itself. Its settings name an `engineBranch`. Other installs need none of this.

## Setup

- `bash scripts/validate.sh` checks the OliverCode checkout itself
- On a second owner computer, run `scripts/olivercode install --maintainer` to set staging and main checkouts

## Settings

- `engineBranch`: the branch of OliverCode this install's stories start from and land on. Unset, the install runs no OliverCode test and files no OliverCode fault

## Daily run

With `engineBranch` set, `maintain --fix` also:
- adds the tested commit and the suite's exit code and test count to its run-log row, from the clean-clone suite it runs;
- reads and files in the OliverCode checkout: hook crashes, worker crashes, landing queue crashes and bugs whose root cause is in OliverCode's code

## Before a release

A maintainer releases with `olivercode promote`, which puts one commit of staging's files on main's head, tags the released staging head `released/staging-SHA`, and merges main into staging with the ours strategy, so main is an ancestor of staging again and the next release labels only the stories since that tag. Main's old head keeps its `archive/main-DATE` tag. Before a release the maintainer runs each check below, and promote runs only the checks marked yes. The others depend on the maintainer reading this list and running each one.

| Check | How to run it | Promote runs it |
|-------|---------------|:---:|
| Removed capability | Read each commit since the last release that removes a command, file, gate or config key, and name its replacement | — |
| Validation | `bash scripts/validate.sh` | yes |
| Install rehearsal | `bash scripts/qa/rehearse-install.sh`. CI runs it on staging's head, and promote requires CI to pass | yes (through CI) |
| Upgrade rehearsal | `bash scripts/qa/rehearse-upgrade.sh REPO REF`, where REPO is a clone with origin/main fetched and REF is staging's head. It tests the update a main user runs | yes |
| Update | Run `olivercode update` on a user install and on a maintainer install, and confirm each finishes with no error | — |
| Live run | Run `olivercode drain REPO`, `olivercode land` and `olivercode watch REPO` on a real story | — |
| Daily record | Seven daily rows in a row with the suite passing and no OliverCode health failure or warning | — |

If a check in this list stops working or is missing, file a P0 story for it. That story holds the release until it lands.

`olivercode promote` moves nothing unless all of these hold: no drain is running in the repo, no P0 story is open, the audit has read every file changed since its last read, main is an ancestor of staging, CI has passed on staging's head, the upgrade rehearsal passes, `CHANGELOG.md` was edited after the last change that landed on staging (when staging holds one), and one validation of staging's head passes in 300 seconds or less, a wait for a turn not counted. A refusal leaves main, staging and every story label as they were.
