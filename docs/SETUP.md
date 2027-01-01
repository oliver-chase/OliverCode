# Setup

Agents do the work with human approval. Point existing rules at a shared home. For the overview, read the README section "How it works" first.

You do not need to read this. Open the repo in Claude Code and say "Set this up for me". The `olivercode-adoption` skill drives every step below.

## Step 0: prove the clone is sound

Install Python 3.12+, git, GitHub CLI (`gh`), and Claude Code CLI (`claude`), all signed in. Clone to `~/Developer/Repos` outside sync folders.

```bash
mkdir -p ~/Developer/Repos && cd ~/Developer/Repos
git clone <your-fork> OliverCode && cd OliverCode
python3 scripts/olivercode --help
scripts/olivercode health
```

Each must exit 0. Steps for the owner's own computer, which develops OliverCode itself, are in [MAINTAINING.md](MAINTAINING.md). Skip them.

## Step 1: inventory before you touch anything

```bash
ls ~/.claude/ && cat ~/.claude/CLAUDE.md 2>/dev/null
ls -la ~/.claude/skills/ 2>/dev/null
```

Then run `scripts/olivercode repos` to choose which repos OliverCode governs; it warns about rules files that never load. Watch for:
- Rules files not named `CLAUDE.md` (`AGENTS.md`, `.cursorrules` don't auto-load)
- Repos with `hooksPath=unset` (no gates)
- Real directories in `~/.claude/skills/` (install leaves them alone)

## Step 2: back up, then install activation

```bash
cp -R ~/.claude/skills ~/.claude/skills.pre-olivercode 2>/dev/null || true
scripts/olivercode install     # symlinks CLAUDE.md, VOICE.md, DESIGN.md + skills
scripts/olivercode health
```

`install` links `CLAUDE.md` into every Claude Code session on the machine, and the agents it governs merge stories without asking, so read `CLAUDE.md` and [`docs/RULES.md`](RULES.md) first. It backs up existing `~/.claude/CLAUDE.md` and never deletes `~/.claude/skills/`. Before installing, run `scripts/olivercode install --show-allow` to review permissions.

The install turns auto memory off only on a fresh setup that keeps OliverCode's memory; otherwise it prints why it left the setting. It sets `autoCompactWindow: 250000` to manage chat context unless auto-compaction is already set. To use your own numbers, set `autoCompactWindow` (100000 or more) or `handoffSummaries` (5, the auto compactions before a young chat is asked for a handoff) in `olivercode.local.json`, then run `olivercode install`. It adds this checkout's status band mod to `env.CLAUDE_CODE_PLUGIN_DIRS`, and `uninstall` removes it. See `~/.claude/settings.json` to adjust.

## Step 3: merge your global rules in

Sort your old `~/.claude/CLAUDE.md` into `~/.claude/rules/` (rules for all projects), each repo's `CLAUDE.md`, or a skill. Write each file under `~/.claude/rules/` and never overwrite existing ones. Use `$OC/...` for OliverCode's files. The OliverCode checkout stays unchanged.

## Step 4: set up each repo

Run `scripts/olivercode repos` once to say which repos under `repoRoot` OliverCode governs and whether to bring every included one to a working state. It excludes an archived repo with no question and saves your answers, so `update` and `maintain` never ask again; run it again to change them or to ask about a repo that appeared since.

Take repos in order. `<repo>` is its folder under `repoRoot` (see [REFERENCE.md](REFERENCE.md)).

### 4.1 Origin

Create a GitHub repo if the folder has no origin, then set the remote:

```bash
gh repo create <owner>/<name> --private          # or --public
git -C <repo> remote add origin https://github.com/<owner>/<name>.git
```

### 4.2 Rules

Start from `core/templates/project/CLAUDE.md`. Keep only repo-specific rules and verify pointers. Merge `AGENTS.md` or `.cursorrules` into `CLAUDE.md`. Keep the original unless the user confirms they want it deleted.

### 4.3 Bootstrap

```bash
scripts/olivercode bootstrap <repo> --dry-run    # preview changes
scripts/olivercode bootstrap <repo>              # apply
```

The manifest stamps files as `presence` (create if absent) or `strict` (overwrite). An entry with `requires` writes only when the repo holds listed paths.

### 4.4 Validation command

Confirm the repo's validation command. The runner uses `scripts/validate.sh` or npm scripts. Name the command in `CLAUDE.md`.

### 4.5 Board

```bash
scripts/olivercode backlog-setup <repo> --apply
```

### 4.6 Commit and push

```bash
git -C <repo> add -- <setup files>
git -C <repo> commit -m "Set up OliverCode (#N)" -- <setup files>
git -C <repo> push -u origin HEAD
```

### 4.7 Probe

```bash
OC="$(dirname "$(readlink ~/.claude/CLAUDE.md)")"   # the OliverCode checkout that Step 2 linked
cd <repo> && bash "$OC/scripts/qa/probe-secret-gate.sh"
```

The probe writes a fake secret, commits, and expects a block. If it succeeds, hooks are not installed.

### 4.8 Repo fixes

`health` lists failing standards with fixes. The adoption skill guides the order.

### 4.9 Health

```bash
scripts/olivercode health
```

Repo is set up when health passes. Close the setup story.

### 4.10 privateRepos

List private repos in `olivercode.local.json` after their setup commits land on origin.

### 4.11 First story

File a story on the board with a Size and a `Files area:` line.

## Step 5: reconcile

Confirm moved files exist, tell the user what could not be classified, and remove backups only after human confirms.

## Staying current

To track the `stable` tag, run `git fetch --tags && git checkout --detach refs/tags/stable` in the OliverCode checkout. From then on `olivercode update` moves the checkout to the tag by checking it out. On a branch, it fast-forwards. Either way it re-runs install and re-syncs hooks.

## Keep the machine awake

If `pmset -g` shows a sleep timer, open System Settings > Battery or Energy and turn off sleep on power, or run `caffeinate -dimsu`.

## Quieting notifications and the status band

Both are on by default. To turn one off, set `"notifications": false` or `"statusBand": false` in `olivercode.local.json`, then run `olivercode install` (or `update`) to drop the status band mod from `env.CLAUDE_CODE_PLUGIN_DIRS`; a notification stops on its own, with no reinstall.

## Backing out

```bash
scripts/olivercode uninstall
```

It removes what `install` wrote in `~/.claude` and restores the newest backup of each file it replaced. Only the OliverCode home folder (`~/.olivercode`) goes to the Trash on macOS, so only it can be restored from there.

## Restoring on a new machine

Clone OliverCode and repos, copy `olivercode.local.example.json` to `olivercode.local.json`, fill machine paths, name private repos under `privateRepos`. Run Steps 0 and 2, then `sync-hooks` and the probe.

## Troubleshooting

If commits pass gates that should block them, check `core.hooksPath`:

```bash
git config --get core.hooksPath      # expect: .githooks
scripts/olivercode health
scripts/olivercode sync-hooks
```

Use relative `.githooks`, never absolute paths.

A repo unpacked from an archive has no `.git`, and `validate.sh` and `run-tests.sh` need a repo with a commit. In the unpacked folder, run `git init && git add -A && git commit -m "Import"`.

For gate edits, run `scripts/olivercode sync-hooks` or `update` to re-sync adopted repos.

## Commands

`--help` gives the arguments. `maintain` and `gh-limit` take `--schedule` and `--unschedule` to install and remove their launchd job.

| Job | Commands |
| --- | --- |
| Install and update | `olivercode install`, `olivercode uninstall`, `olivercode update`, `olivercode bootstrap`, `olivercode sync-hooks`, `olivercode place`, `olivercode clean`, `olivercode worktree`, `olivercode commit-check` |
| Check a machine or a repo | `olivercode health`, `olivercode maintain`, `olivercode limits`, `olivercode never-ship` |
| Run and land work | `olivercode drain`, `olivercode stop`, `olivercode resume`, `olivercode where`, `olivercode watch`, `olivercode report`, `olivercode land`, `olivercode promote`, `olivercode wip`, `olivercode validated` |
| Backlog and boards | `olivercode backlog-setup`, `olivercode board fit`, `olivercode gh-limit` |
| Owner and decisions | `olivercode owner`, `olivercode found` |
| Fleet and policy | `olivercode repos`, `olivercode policy` |
| Orientation | `olivercode guide` |

## Reference

See [REFERENCE.md](REFERENCE.md) for facts behind these steps.
