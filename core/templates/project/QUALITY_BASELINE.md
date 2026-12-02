# Quality baseline

This repo runs OliverCode's quality files and hooks, and OliverCode is their one source. Change one there, never here, because `olivercode sync-hooks` replaces a local edit.

- What every repo must match: OliverCode's `docs/CONTRACT.md`
- The gates and what each blocks: OliverCode's `docs/GATES.md`
- `olivercode bootstrap` writes the quality files; `scripts/olivercode sync-hooks` updates the hooks and test runner
