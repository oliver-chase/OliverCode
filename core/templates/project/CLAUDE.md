> Framework rules (voice, practice, gates and skill placement) load on their own from
> `~/.claude/CLAUDE.md`, which links into OliverCode. To read a file in OliverCode, resolve its
> path with `dirname "$(readlink ~/.claude/CLAUDE.md)"`. This file holds only what is specific
> to this repo.

# <Repo> — Agent rules

Read before working here:
- <each document that is authoritative for this repo. List only files that exist. The convention is `docs/repo-structure-contract.md`.>

Backlog config: `docs/backlog-config.json` names this repo's board. <Delete this line when the repo has no GitHub Project.>

Run `bash scripts/validate.sh` before every commit. It is this repo's canonical validation.

Rules:
- An owner request that changes files is filed as a story with Gherkin criteria under an epic before work starts, per the `backlog` skill. A small change, as RULES.md "The backlog" defines it, needs no story and cites the open epic's number in its commit. There is no QA phase and no pull request: the builder makes a quick pass, runs validation, then commits and stops; the runner validates and lands it, per RULES.md "The backlog", and a different agent QAs only when the owner requests it
