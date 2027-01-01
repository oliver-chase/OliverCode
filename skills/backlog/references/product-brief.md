# Product brief template

Each repo keeps a docs/PRODUCT.md with its purpose, goal, metric, date and decision rights, drafted by the session and confirmed by the owner once. The roles judge every ask against the repo's goal.

## Format

A repo's docs/PRODUCT.md holds these sections in this order:

1. **Purpose**: The one output this repo exists to produce (what it makes or enables).
2. **Goal**: The outcome we want to achieve in a time frame (what success looks like).
3. **Metric**: How we measure progress toward the goal, with a target date.
4. **Users**: Who uses this repo and what they do with it.
5. **Data sources**: Read-only commands that print each metric, so a session can gather the facts the roles read. Each command is a shell line that produces output with the metric value and a timestamp or version.
6. **Constraints**: Limits on what we can do (time, budget, tech, compliance, dependencies).
7. **Decision rights**: Who makes each kind of decision (feature, priority, tech choice, roadmap).

## How the roles use this

1. **The session**: Drafts this brief from the repo code, its data, and the ask, and writes docs/PRODUCT.md, with the read-roles agent returning the open questions. The owner decides each section the repo cannot answer (goal, metric target, decision rights), asked as "When a field is unknown" below says.

2. **Any role reading a brief**: Judges the ask against the goal. If the ask helps the team reach the goal by the target date, it fits the product. If not, the brief is the reason to defer or decline.

3. **In a session**: When gathering facts the roles read, run each command under "Data sources" to get the current metric values and timestamps. Use those facts to inform the ask.

## When a field is unknown

If the goal, metric target, or decision rights cannot be read from the repo or its data, the session asks the owner for them in one round, each question with its recommended answer, so a yes accepts it. The read-roles agent returns those questions and writes no file; the session writes the answers into docs/PRODUCT.md. For example:

> I found [current metric]. The recommended target for end of Q2 is [target]. Reply yes to accept it, or give another number.

The owner's answer fills the brief. The brief is then confirmed once—the owner does not need to re-confirm each time a role reads it.
