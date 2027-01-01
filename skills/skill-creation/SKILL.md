---
name: skill-creation
description: "Intake walkthrough for a new skill. Checks overlap with existing skills first and holds the baseline every skill meets. Trigger on 'new skill', 'build a skill for X', 'should this be a new skill', 'I need a skill that does Y', 'repair this skill', 'update this skill', 'make this skill portable' or 'bring this skill up to the baseline'."
---

# Skill creation

## Opening message

Send this first, in one turn, exactly as written, with no other opening line and no closing recap. A request that already states the skill's job and inputs skips the message.

> A good skill does one job well and works on any machine you copy it to.
>
> First I check that no existing skill covers the job. Then we agree on a four-line target, and I build nothing until you approve it.
>
> The more you tell me, the fewer questions I ask. Rough notes are fine.
>
> You can answer in any of these ways:
> 1. Describe what the skill does in a sentence or two, and what a person would say to trigger it
> 2. Share an example input and the output you want, such as a file, message or list
> 3. List the skills or notes you use for this job today, so I can check overlap

A request to repair, convert or audit an existing skill against the baseline loads `references/repair.md` and skips the opening message and steps 0 to 2. Otherwise work through the steps below in order.

## Baseline: every new skill meets this

`python3 $OC/skills/audit/scripts/check_skill_structure.py` enforces the 150-word description cap and that each cited skill and file exists. `check_skill_structure.py --baseline` runs the mechanical part of the rules it prints; run the scan and checker from Portability, and the audit skill reads the rest. A skill inside OliverCode may read `$OC/` files and name siblings.

1. **Generic at creation.** No name, address, account ID, token or local path in code or prose. A needed value comes from one config file in its folder or a question in the chat. The portability scan checks for the company name the skill's org config holds (`company_name`, or `company.name` and `company.aliases`) and for names in the owner's settings.
2. **No read outside the folder.** No `../`, no other skill's script or config, no vault path. The skill carries any rule it needs as its own text
3. **Ask once, ask little.** Ask in the chat for a file, name or ID, once per chat. Each kind of context that must last between sessions (a value, list, tracker or log) lives in the named home from step 2, and each run reads it before asking again. A skill that ships an `.env.local.example` has a setup mode that walks through each value
4. **Walk each connector.** Check a connector with one call and name tools as `Server:tool`. When it is missing, set it up when a command or the browser can, else give the exact steps, name the fallback and continue. Never ask in the chat for a password or code
5. **Say what the skill does.** No decision ID, date, issue number, person, history, change log or Known gaps section. Reasons go in the commit message or the issue. One line per paragraph in markdown prose, with no hard-wrapping
6. **Placeholder names.** `Jane Doe`, `John Smith` and `Sally May` are the only example person names
7. **The folder holds only what the skill uses.** A script's test, when it has one, sits beside it as `scripts/test_<script>.py`. Cut each file the skill does not use
8. **Names a person says.** No number suffix, ticket ID or decision ID in a skill, folder or file name
9. **Open with a message that says what to send.** A skill needing input its trigger lacks has a `## Opening message` section that starts "Send this first, in one turn, exactly as written". The message says why the result matters, what the skill does, when the person approves and which answers help
10. **A script does what a command can do.** A script handles its own errors. It is tested only as the test rule in `$OC/scripts/lib/standard.py` calls for
11. **One reference per task.** A route row names one file, and a setup file loads only when a one-line `check` says setup is not done
12. **Self-installing.** A skill with a config file, a dependency, a connector, a schedule or a first-run choice has one setup mode that takes a fresh copy to working with no manual step: it installs dependencies, creates the config from the example file, connects each connector (rule 4), writes the schedule, such as a launchd or cron entry, for any recurring job, and records each first-run choice. It is safe to run twice and prints what works. A skill with none of these gets no setup mode, setup step or config file
13. **Portable.** Paths use forward slashes and come from the home folder or the skill's own folder, and the skill names any platform it needs. The clean-room copy in step 3 proves it
14. **One data file per kind.** No file per day, week or run. A reading taken over time rolls up to one row a week once the file passes 1,000 rows and 90 days, and the skill names the file and that point
15. **Written for the model that reads it.** The description is in the third person. Add only what Claude does not know, give one default in place of a menu, and use one term per idea. `SKILL.md` stays under 500 lines, references sit one level deep, and the name never contains `claude` or `anthropic`. Every numbered step ends on a criterion a second reader can verify: a step that ends "until it looks right" or similar goes back with a request for a checkable end
16. **Steps call scripts.** A skill that ships scripts names the script or command in each step it runs, and the script holds the logic. A step that must happen every time is code, and a rule that must hold is a check that fails
17. **Token-free by default.** A refresh, heartbeat or poll is a script with no model call, and a page refresh never starts a model. A recurring job that needs judgment runs a named gate script first and starts a model only when the gate finds work
18. **Two experiences.** The skill works for a person who only uses it and did not write it, on an install whose settings name no `engineBranch`. Any step that only a maintainer runs, on an install whose settings name an `engineBranch` (`$OC/docs/RULES.md`, "Users and maintainers"), is named as maintainer-only in `SKILL.md`
19. **Walked through use.** A skill that needs setup or input walks a person who did not write it through setup and then use, one step at a time. Each step ends with the next action or a suggestion, so the person needs no question to go on
20. **Every feature reachable.** `SKILL.md` leads to every mode, script and reference, and says how each connects to the next. An update or conversion compares them before and after, and names any feature the change removes or leaves unreachable before the work closes

## Portability: every skill, every change

Every skill is portable unless its frontmatter holds `metadata:` with `portable: "false"`, the opt-out line. Creating, repairing, updating and converting a skill each end with the scan, `python3 $OC/skills/audit/scripts/portability.py --skills <skill folder>`, and creating and repairing also run the checker, `python3 $OC/skills/audit/scripts/check_skill_structure.py --baseline <skill folder>`. Creation must exit 0 on the scan, a repair, audit or conversion ends clean or lists what is left, and an update names each row it leaves. A failure shows in the chat with the finding and its fix.

An update ("update this skill" with a named change) loads the skill and skips the opening message and steps 0 to 2. It makes the requested change, keeps each baseline rule that change touches, and ends with the scan.

Creation writes the opt-out line only when the owner says the new skill is for this computer alone, and writes it in no other case. A conversion ("make this skill portable") removes that line first.

## 0. Does an existing skill already cover this?

Search skill names and descriptions for the trigger phrase, and run `backlog`'s search for the working name. Extend an existing skill with a reference or mode. A different verb or output justifies a new sibling named like its family.

## 1. Write the target in four lines

Before any file, write four lines and get a yes: what the skill does and the outcome it is judged on, which values and other context it keeps and where each lives, what the folder holds, and each platform limit tested or guessed. Test each guessed limit before building on it.

## 2. State and connectors

Every kind of context the skill keeps between sessions (values, lists, trackers, logs and state) needs a named home that a copy of the skill does not ship and an update does not overwrite, such as `.env.local` for values and a folder under the home folder for the rest. `SKILL.md` names each home and what it holds, setup creates each one, and each run reads it before asking again. A skill that appends checks for a match: merge a real match, flag and skip a near-duplicate, append only a new entry. List every connector, how setup connects it and what the skill does without it.

## 3. Build and close

Create the skill in its home (`$OC/docs/RULES.md`, "Skill placement"): a personal or business skill goes to `skillsRoot` in `olivercode.local.json` with no index row, and only an engineering-method or framework skill goes to `$OC/skills/` with its `skills/INDEX.md` row (`olivercode install` links it). Then run the scan and checker from Portability on the folder. Then run a clean-room copy: copy the skill alone into an empty skills folder, set `HOME` to a temporary folder, run its setup mode, then its main script. Read the folder for what the scan cannot judge: names, account IDs, personal folders, fixed times, job labels, required variables, a config file with no example, connectors and first-run choices. Fix each one found. Run one real request twice on the default model, once with the skill loaded and once without it, each in a fresh session. The skill ships only if its result beats the run without it on the outcome stated in step 1. Fix each gap a check names and run it again.
