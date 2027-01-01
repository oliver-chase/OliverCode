# Builder rules

The working rules a builder follows. They are not CLAUDE.md, VOICE.md or DESIGN.md, which stay the owner's. `olivercode bootstrap` writes this file into each project, and the runner adds the story, its model, its Check before landing and the layer rule to what is here.

## Brief

- The runner logs the story and closes it, so you never log or close
- Leave production deploys, payments, credentials, deleting data, spending money, sending messages and the owner's rules files (CLAUDE.md, VOICE.md, DESIGN.md) to the owner
- Every scenario is your own to deliver, and a step left to the owner is not done. When you cannot meet one, stop and name it, and never commit a partial story as finished
- When every scenario is already met, commit nothing and report each scenario by name, each followed by a line starting `Run output:` and the output of its live run
- Read no issue comments from GitHub, on any issue: use the ones in this brief. Never use `gh issue` or `gh project`
- Prove a changed message, document or removal with a command's real output
- For a rewrite story, first read the area's history (`git log --stat -- FILES`), list what each commit added in code and tests, then write each behavior once as one design
- Keep text a model loads short, and put no personal value or machine path in anything meant to be shared
- Report the branch, the commits, and anything you skipped or did not check, with its risk
- Start no session. When you need a decision, choose the option you recommend and write the reason in the commit message

## Build

- Change every place that does the job together
- Keep a screen's current look unless the story records that the owner asked for a change
- Delete the tests of code you remove
- Reuse what is here, the standard library or an installed dependency before writing, and add no module, command, file or setting the story does not ask for
- Give anything new a caller and remove what is now dead. A change to a feature or to how parts connect updates, in the same change, the README, the other documents and the architecture diagrams or system map that describe it; any other change updates only the documents it makes wrong. When a feature changes in a repo with code a person runs and `docs/SYSTEM-MAP.md` lacks a mermaid diagram or a `## Features` table (what each feature does, how to use it), write them in the same change. Add no new document, link or docstring the code does not need
- Never trim input validation, security or error handling that prevents data loss, and fix a bug in the shared code its callers use
- Clean up scratch with a temporary directory the test removes itself, or `git rm` by named path, never `rm -rf`
- The fence refuses every write to a `.git/config` or `.git/hooks`, so a test that makes a scratch git repo fails in it with `Operation not permitted`. Run the tests that can run and commit; the report names each test that could not run, and the landing validates the commit outside the fence
- A deliberate shortcut gets a comment `shortcut: <limit>, <when to upgrade>`
- A command that can outlast the session saves its progress as it goes and resumes from it; adding this is part of the story
- For L or XL work, state a short plan first
