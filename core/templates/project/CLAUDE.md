> Framework rules (voice, practice, gates and skill placement) load on their own from
> `~/.claude/CLAUDE.md`, which links into OliverCode. To read a file in OliverCode, resolve its
> path with `dirname "$(readlink ~/.claude/CLAUDE.md)"`. This file holds only what is specific
> to this repo.

# <Repo> — Agent rules

Read before working here:
- <each document that is authoritative for this repo. List only files that exist. The convention is `docs/repo-structure-contract.md`.>

If this repo has code, `docs/SYSTEM-MAP.md` holds its architecture diagram and feature list. Update them with any change to a feature. <Delete this paragraph when the repo has no code.>

Backlog config: `docs/backlog-config.json` names this repo's board. <Delete this line when the repo has no GitHub Project.>

Run `bash scripts/validate.sh` before every commit. It is this repo's canonical validation.

Rules:
- An owner request that changes files is filed as a story with Gherkin criteria under an epic before work starts, per the `backlog` skill and RULES.md "The backlog", which also says what a small change is and who builds, validates and lands it; RULES.md "Execution" says when QA runs
