# Product brief template

Each repo keeps a docs/PRODUCT.md with its purpose, goal, metric, date and decision rights, drafted by the roles and confirmed by the owner once. The roles judge every ask against the repo's goal.

## Format

A repo's docs/PRODUCT.md holds these sections in this order:

1. **Purpose**: The one output this repo exists to produce (what it makes or enables).
2. **Goal**: The outcome we want to achieve in a time frame (what success looks like).
3. **Metric**: How we measure progress toward the goal, with a target date.
4. **Users**: Who uses this repo and what they do with it.
5. **Data sources**: Read-only commands that print each metric, so a session can gather the facts the roles read. Each command is a shell line that produces output with the metric value and a timestamp or version.
6. **Constraints**: Limits on what we can do (time, budget, tech, compliance, dependencies).
7. **Decision rights**: Who makes each kind of decision (feature, priority, tech choice, roadmap).

## Worked example

```markdown
# Product Brief

## Purpose

A platform for teams to design and deploy data pipelines without code.

## Goal

Enable 50 teams to run their first production pipeline by end of Q2.

## Metric

Teams with ≥1 successful pipeline run in production: counted from the pipeline_runs table where status = 'success' and created_at >= '2026-01-01'. Target: 50 by 2026-06-30.

## Users

- **Data analysts**: Use the UI to design pipelines.
- **Data engineers**: Review and approve designs before deployment.
- **Ops**: Monitor production pipelines.

## Data sources

```bash
# Active teams with successful pipelines
psql -h db.prod -c "SELECT COUNT(DISTINCT team_id) FROM pipeline_runs WHERE status = 'success' AND created_at >= '2026-01-01';"
```

```bash
# Pipeline success rate (last 7 days)
psql -h db.prod -c "SELECT ROUND(100.0 * COUNT(*) FILTER(WHERE status = 'success') / COUNT(*), 1) FROM pipeline_runs WHERE created_at >= CURRENT_DATE - INTERVAL '7 days';"
```

## Constraints

- Pipeline step execution is limited to 60 seconds per step.
- No data can be materialized beyond 10GB per pipeline run.
- Must comply with SOC2 audit requirements.
- Deployment window is 2 hours per week (Sunday 2-4 AM UTC).

## Decision rights

- **Product roadmap and priorities**: Product owner, with input from top 3 customers.
- **Tech choices (libraries, DB, cloud)**: Tech lead + 2 engineers, via design doc review.
- **Data model changes**: Data owner, proposed 1 week before launch.
- **Breaking API changes**: Product owner + all current customers.
- **On-call escalations**: Ops lead during business hours, tech lead after hours.
```

## How the roles use this

1. **Product owner role**: The session drafts this brief from the repo code, its data, and the ask, and writes docs/PRODUCT.md. The owner decides each section the repo cannot answer (goal, metric target, decision rights), asked as "When a field is unknown" below says.

2. **Any role reading a brief**: Judges the ask against the goal. If the ask helps the team reach the goal by the target date, it fits the product. If not, the brief is the reason to defer or decline.

3. **In a session**: When gathering facts the roles read, run each command under "Data sources" to get the current metric values and timestamps. Use those facts to inform the ask.

## When a field is unknown

If the goal, metric target, or decision rights cannot be read from the repo or its data, the session asks the owner for them in one round, each question with its recommended answer, so a yes accepts it. The read-roles agent returns those questions and writes no file; the session writes the answers into docs/PRODUCT.md. For example:

> I found [current metric]. The recommended target for end of Q2 is [target]. Reply yes to accept it, or give another number.

The owner's answer fills the brief. The brief is then confirmed once—the owner does not need to re-confirm each time a role reads it.
