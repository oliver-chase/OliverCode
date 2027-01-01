# OliverCode

An autonomous software engineering system powered by Claude Code.

OliverCode is an engineering orchestration framework that turns Claude Code into a structured, governed system for building and maintaining software across multiple repositories.

It connects the entire engineering workflow: project intake, requirements, planning, implementation, testing, review, Git operations and delivery.

You define what needs to be done. OliverCode organizes the work, dispatches isolated Claude Code sessions, enforces engineering standards, validates changes and manages completion.

Rather than relying on individual AI conversations to manage an entire development process, OliverCode provides the infrastructure, shared context and controls that make sustained autonomous engineering possible.

## How it works

OliverCode operates through a structured, story-driven workflow.

1. **Define:** Work is captured as structured stories with requirements, scope and acceptance criteria. Larger initiatives can begin with a read-only investigation and decision brief.
2. **Dispatch:** The execution engine selects eligible work and launches fresh Claude Code sessions in isolated Git worktrees.
3. **Implement:** Each agent receives the relevant project context, engineering rules and skills, then works against its assigned specification.
4. **Validate:** Changes pass through the repository's validation command and applicable engineering gates. Failed checks prevent completion.
5. **Review and land:** Eligible changes receive independent review before being integrated through controlled Git operations.

The owner retains control of consequential decisions, while routine engineering work proceeds autonomously.

## Core capabilities

### Autonomous execution

A headless execution engine orchestrates Claude Code sessions using the owner's authenticated Claude Code environment. It manages story selection, isolated worktrees, model selection, execution limits, retries and completion.

Each story runs in a fresh session, avoiding dependence on accumulated conversational context.

For longer runs, heads-down mode works through selected repositories until their backlogs are empty or the run reaches its time or spending limit. It recovers from interruptions, retries work where appropriate, and produces a report of what was completed and what remains.

### Multi-repository orchestration

OliverCode manages a fleet of independent repositories through one shared framework.

It handles repository discovery, registration, onboarding, synchronization, project boards, execution and health checks. Each repository retains its own code, configuration and validation requirements.

### Engineering governance

Shared engineering standards are enforced through Git hooks, Claude Code hooks, repository policies and deterministic checks.

Controls cover secrets, sensitive information, Git operations, commit requirements, push restrictions, permissions and protected working directories.

Actions involving account changes, spending, deleting data, public changes and external writes can be held for owner approval. Production deployments, payments, credentials and the owner's rules files remain under the owner's control.

### Validation and quality assurance

Every governed repository defines its own validation command. OliverCode coordinates execution and enforces the required checks before work can be accepted.

The framework also maintains its own automated tests, installation rehearsals, documentation checks and governance validation.

### Persistent engineering context

Structured records preserve project state, execution history, decisions, owner actions and lessons learned across independent agent sessions.

This provides continuity without relying on a single long-running AI conversation.

### Shared skills and standards

OliverCode distributes reusable Claude Code skills and common engineering standards across managed projects.

The skills cover planning, debugging, auditing, backlog management, onboarding and skill development. Shared voice and design standards apply across projects.

### Usage and cost

OliverCode runs Claude Code through the owner's signed-in subscription, with no separate API key or per-token billing. It tracks usage at API-equivalent prices and supports spending caps.

## Architecture

OliverCode separates shared engineering infrastructure from individual project implementations.

| Component | Responsibility |
| --- | --- |
| CLI and execution engine | Command interface, orchestration and agent lifecycle |
| Repository integration | Git worktrees, project boards and fleet management |
| Governance layer | Hooks, policies, permissions and security controls |
| Validation system | Test coordination, quality gates and acceptance |
| Shared templates | Project instructions, engineering rules and standards |
| Skills | Reusable workflows for specialized engineering tasks |
| Persistent state | Decisions, lessons, execution records and operational context |

The framework is implemented primarily in Python and integrates with Git, GitHub CLI and Claude Code.

## Getting started

### Requirements

- macOS or Linux
- Python 3.12+
- Git
- GitHub CLI (`gh`)
- Claude Code CLI (`claude`)
- Authenticated GitHub and Claude Code sessions

### Install

Clone the repository first, with `git clone <repo-url-or-fork-url> OliverCode`.

Then open the cloned OliverCode folder in Claude Code and say:

> Set this up for me

The `olivercode-adoption` skill runs each step in [docs/SETUP.md](docs/SETUP.md) and checks the result with `python3 scripts/olivercode health`.

### Onboard repositories

Use the repository onboarding and bootstrap workflow to register projects and install their managed engineering infrastructure.

See [docs/SETUP.md](docs/SETUP.md) for installation, configuration, onboarding and recovery instructions.

### Run engineering work

Once a repository is configured and its board contains eligible stories:

```bash
python3 scripts/olivercode drain REPO
```

The execution engine processes eligible work through the governed engineering workflow.

For available commands:

```bash
python3 scripts/olivercode --help
```

## Project structure

| Directory | Contents |
| --- | --- |
| `scripts/` | CLI, execution engine, hooks and validation |
| `core/` | Shared hook implementations, project templates, agents and the status-band plugin |
| `shared/` | Shared framework registries and bootstrap information |
| `skills/` | Reusable Claude Code skills |
| `docs/` | Engineering rules, contracts and technical documentation |
| `tests/` | Automated framework tests |
| `.github/` | GitHub workflows |
| `.githooks/` | This repo's own commit gates |
| `.olivercode/` | This repo's permission policy |
| `.claude/` | Link to the adoption skill |

## Development and validation

Run the framework's complete validation suite:

```bash
bash scripts/validate.sh
```

Rehearse installation and governance changes:

```bash
bash scripts/qa/rehearse-install.sh
```

## Documentation

- [Setup and installation](docs/SETUP.md)
- [Engineering rules](docs/RULES.md)
- [Repository contract](docs/CONTRACT.md)
- [Engineering gates](docs/GATES.md)
- [Voice standards](docs/VOICE.md)
- [Design standards](docs/DESIGN.md)
- [Versioning](docs/VERSIONING.md)
- [Sharing and portability](docs/SHARING.md)
- [Reference](docs/REFERENCE.md)
- [System map](docs/SYSTEM-MAP.md)
- [Builder rules](docs/BUILDER-RULES.md)
- [Product brief](docs/PRODUCT.md)
- [Accepted audit findings](docs/AUDIT-ACCEPTED.md)
- [Skills catalog](skills/INDEX.md)
- [Changelog](CHANGELOG.md)

## Design principles

- **Autonomy:** Agents execute defined engineering work independently.
- **Isolation:** Every story receives a dedicated execution environment.
- **Verification:** Completion requires passing validation, not an agent's assertion.
- **Governance:** Critical engineering and security requirements are enforced deterministically.
- **Continuity:** Decisions, lessons and execution state persist across sessions.
- **Consistency:** Shared standards apply across repositories without compromising project independence.

## License

MIT. See [LICENSE](LICENSE).
