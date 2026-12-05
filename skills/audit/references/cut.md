# The cut pass

Runs on "do a cut", "what can we cut" or "audit for cuts", in any git repo, with or without OliverCode's backlog. It reports and files; it removes nothing unless the owner says "audit and fix". It loads `lenses.md` lens 5 for test necessity and the protections rule.

1. **Start size.** Run `olivercode limits check --root DIR` and count the tests. Open the report with both numbers.
2. **Four usage checks.** Count the evidence a person can check, never a guess.
   - *A command nobody typed.* Count each launcher or script command in the shell history and in the skills. Without OliverCode's launcher, count the repo's own entry points: package scripts, CLI commands, routes and scheduled jobs. Example: `status usage` typed 0 times against 118 for plain status.
   - *A block built in a burst.* Read a large module's history for many stories in a few days on one area, then look for use since.
   - *A state file with no reader.* Match each file in the state folder to the code that names it and to its last write date. A file a live feature last wrote long ago counts.
   - *A job written for a flow a later one replaced.* For each job or command that writes, check where it writes against today's rule.
3. **History of the largest modules.** Read the history (`git log --follow -p`) of each of the largest modules for a path a later story took over and left in place: a return, a one-time cleanup or a measurement with no caller that still needs it.
4. **Same job twice.** Read functions, commands and settings that do the same job. Name the pair and the one to keep.
5. **Tests, one at a time.** Judge every test on its own. Cut a test whole when it repeats a named test or checks wording, a constant or argument parsing, and name the kept test that covers the repeat. Keep a test you are unsure of.
6. **Confirm each sign** in the code (grep for callers, rerun the command) before reporting it. A sign that fails the check is dropped.
7. **Report.** One row per cut: file and lines, evidence a person can check, lines removed, and safe or the owner's call. End with the size expected once every cut lands.
8. **File.** A cut only the owner can judge (a working feature with no evidence of use) is filed in Backlog with its evidence and one yes or no question. Leave alone a feature with evidence of use and anything that protects against lost work.
