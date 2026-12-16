# Skills

A skill, a family of skills or a whole skills folder. Read every `SKILL.md`, every reference, script, test and config in scope, and the README rows that describe them.

## The mechanical checks

Run these before reading. Each scans every skill under `SKILL_FLEET_ROOT`, or the path given as an argument. A finding is a candidate to judge in context, and a phrase shared on purpose is not drift.

```bash
python3 $OC/skills/audit/scripts/check_skill_structure.py <path>            # a cited skill or file that does not exist
python3 $OC/skills/audit/scripts/check_skill_structure.py --weight <path>   # files, size, description words, unreferenced and uncalled files per skill
python3 $OC/skills/audit/scripts/check_skill_structure.py --routes <path>   # route rows that load more than 2,000 words for one task
python3 $OC/skills/audit/scripts/check_skill_structure.py --baseline <path>  # also the mechanical baseline rules and every portability skill finding
python3 $OC/skills/audit/scripts/check_skill_structure.py --with=<dir> <path>  # also compare trigger phrases with the skills in <dir>
python3 $OC/skills/audit/scripts/portability.py --skills <path>             # the portability rows: local paths, addresses, macOS-only commands, setup, cache folders, reads outside the folder
```

`--baseline` covers the mechanical part of rules 1 (local paths and addresses), 2, 3 and 12 (the setup step), 5, 6, 8, 13 (macOS commands, local paths and cache folders), 16 and 17. Each other part of those rules, and rules 4, 7, 9 to 11, 14, 15, 18, 19 and 20, is judged in context against the skill-creation SKILL.md.

A fleet with checks of its own runs them too. Its `<repo>/.githooks/pre-commit.local` names them.

## What to judge in each skill

- **Trigger and job.** Each phrase in the description has an operation in the body. Two skills that answer the same phrase overlap, so name which one keeps it
- **Words.** A sentence the model would follow anyway, a rule restated from its home, a hedge, or an example that only repeats the rule above it
- **Structure.** A route that loads a file it does not use, a reference that is one paragraph, two modes that overlap, a question no real user answers differently
- **Code.** A function with one caller, a wrapper that only forwards, a flag never set, an error path that cannot happen, a script nothing calls, a test that asserts a constant
- **Dedup.** Every path that writes the same record checks for an existing match the same way
- **Numbers.** Each threshold, cadence or cap cites where it came from
- **A missing connector.** Each skill that calls an optional connector has a real fallback: it prints the content to paste, skips the step and says so, or gives the manual step
- **Manual steps.** Each step a person does either could be automated or says why it stays manual
- **Output.** Each result names where it landed, in which format
- **Documentation.** Lens 8 for the skill: a person can learn from its own files what it does, how to start it, what it reads and writes and how it fails

## A session that just ran

When the request is about a task this session just ran, list its real tool calls in order. Flag duplicate calls, the wrong tool for a known path, an unbounded read, a retry loop with no stop, an unused result, and a switch to a costlier approach while the first still worked. Then name what the skill should have said and did not. An ended session's calls cannot be recovered, so ask the person to paste them.

## Before and after

Record these before the first fix and again after the last, in the story's comments:

```bash
python3 $OC/skills/audit/scripts/check_skill_structure.py --weight <path>
find <path> -name '*.md' | xargs wc -w | tail -1
find <path> -type f \( -name '*.py' -o -name '*.js' -o -name '*.sh' \) -not -name 'test_*' -print0 | xargs -0 cat | wc -l
```
