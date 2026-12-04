# Leftovers

The route for "find leftovers", "what's outdated" and "remove old versions". It finds the code, config, docs and tests that still serve a replaced version, verifies each one and files it. It loads this file and `lenses.md`, and it changes nothing.

## Steps

1. **Scope and read.** Run the scope and wave steps of `SKILL.md` (procedure steps 1 and 3). Every line of every scoped file is read. A reader that stops early names the files it did not finish, and the report lists them as unread.
2. **Scan.** Run `python3 "$OC/scripts/lib/repo_checks.py" legacy <target>`. It lists each code line that serves a replaced version, with its file, line, kind and the `#story` or commit it cites as the replacement, or "none cited", then a count. Exit code 1 means the scan listed lines. A scan that errors stops the route, and the report names the scan.
3. **Read the scanned lines, then the docs and tests.** The reader checks every scanned line and reads every doc and test in scope for six kinds of old version:
   - an old format still read or written
   - a removed command, flag or option still named or handled
   - a deprecated name still accepted
   - a fallback for a record that lacks a newer key
   - a mode kept only for the previous behavior
   - a doc or test that describes a replaced design

   The scan reads code only, so the reader covers the docs and tests itself.
4. **Keep what still serves someone.** A fallback for a record a user may still hold, and a mode a live caller still selects, are not leftovers. The reader names the record or the caller and drops the line. A protection (lens 5) is never filed.
5. **Verify.** Every finding goes through procedure step 4: a fresh reader tries to prove that the old version still serves a live path. A confirmed finding names its replacement. An unproven finding carries no priority and is not filed.
6. **File.** The confirmed findings go to `backlog` as procedure step 6 says: one epic, and one story per boundary. Each story gives its `file:line` evidence, the replacement it cites or "none cited", and a command that shows the old version before the removal and its absence after, such as the scan's count.
7. **Report.** Print the findings table for lenses 11 and 12, each row with its issue number. Pipe it to `python3 $OC/skills/audit/scripts/check_report.py - --route changes`, fix each line it prints, and run it again. When it passes, print one line after the report:

   `Answer: N leftovers and M script candidates filed in epic #E. K candidates dropped.`

## On the whole-target route

The whole-target route runs steps 2 and 3 with its reading (`system.md`, step 6), and its readers apply lenses 11 and 12 as well. The findings sit in the same epic and the same full report, and are filed by the same step 6.
