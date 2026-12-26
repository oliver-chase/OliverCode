# Changes

The review of the work a session produced, run when the owner asks for QA (`docs/RULES.md`, "Execution"). It covers the session's whole range, which catches duplication across units and drift between them.

## The review

1. **Scope the range.** `git log --oneline <base>..HEAD`, where the base is the session's first commit. Review only this session's commits when other sessions commit to the same repo
2. **One reviewer agent on `sonnet`** for a diff over 3,000 changed lines, and the audit session for a smaller one, reads the full diff of each file with its surrounding code. Brief it tightly: name the commands to run and the edge cases that matter, with one fresh fixture per code path. It hunts, in order:
   - Correctness: logic errors, missing-file and empty handling, races, references broken by a rename, wiring whose selectors no longer match
   - Security: injection, auth and scope leaks, secrets in the diff, a guard that fails open
   - Regressions: what the old code did that the new code silently drops
   - What the local tests cannot exercise, such as row-level security, container limits or deploy-only settings. Mark each "passes locally, unverified on the real deploy"
3. **Simplify while the reviewer works.** Look for duplicated functions, helpers nothing calls, and code the session's own changes made redundant. Fix what is safe and file the rest
4. **Apply findings** in order of severity, each with its own live check. A finding whose fix would change intended behavior is filed, with the reason
5. **Remove legacy the review finds.** Check that nothing references it, then delete it, since git holds the history. Keep any file that records current state, such as the backlog. When unsure, ask the owner
6. **Verify on the real environment** anything marked unverified, or file it at the top of the open items
7. **Check closed issues** where the repo names a backlog: the cited paths still say what the close claims, the commit exists, and the fix is in the code today
