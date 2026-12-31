## Heads down

**Offer it once** when the owner says they will be away, or asks to finish all the open work, in a repo whose CLAUDE.md names a backlog config. Offer only when no run is in progress, the owner has not said no to heads down in this chat, and the session is not headless. A message that says neither gets no offer. The offer is one chat question that gives these four facts:

- **What it does:** it builds the open stories it can in the repos named, lands and pushes each that passes, files the stages of each closed stage 0 without asking and asks only the questions that are the owner's to answer
- **How to ask:** say heads down, with hours, a dollar cap, a goal, other repos, or none of these. With no hours it runs until no story is left
- **How it stops:** say stop or run `olivercode drain --stop`. It also ends at its time, its cap or an empty queue, after the work in progress
- **What it spends:** builds and reviews use the signed-in Claude subscription's limits. It stops new work at 100 US dollars at API prices unless a cap is named, and work in progress can pass that figure. Every run, a goal run too, holds that cap unless `--cap` names another or `--no-cap` removes it. Chat turns do not count against it

The offer also says the computer has to stay on, and that a Mac is kept from sleeping while the run lasts. Start a run only after the owner's yes.

When the owner says "heads down", with a time, a spending cap, both or neither, run each `python3` line from `$OC/scripts`.

1. **Start at once** with what was said, asking nothing first: `python3 -m lib.cmd_headsdown start REPO... [--hours H] [--cap DOLLARS | --no-cap] [--goal "TEXT"] [--ask]`. Name the owner's repos in their order, else this one. A run is autonomous by default: it answers an open owner item that has a recommendation with it, unless the item is owner-only or the recommendation holds a secret. Add `--ask` only when the owner wants those items left for them. An item of one of its repos with no recommendation holds its story, and every other item reaches the owner. Show a refusal as printed. Add `--no-cap` only when the owner says there is no cap. Then tell the owner the cap in force, or that there is none, and that stop ends the run. To raise the cap of the run in progress, run `python3 -m lib.cmd_headsdown cap DOLLARS`; it refuses an amount at or below the spend so far.
2. **Follow in the background** with no time limit, as a background command, never a Monitor: `python3 -m lib.cmd_headsdown follow`. It prints only a new question or the run's end, so never poll or add a watch. If the app stops it, run the same line again. Once it is running, end the turn and send no progress update, read, watch or drain until follow returns. For other work the run does not do, offer a fresh chat.
3. **On a question**, ask it in the chat with its recommendation and what waits on it, and follow again as the output says. The run carries on. At the end, say only that it ended and why. The report is given only if the owner asks.
4. **Record each answer** in the owner's words, in the background: `olivercode owner done ID --answer "TEXT"`. Its story gets one more judgement.
5. **On stop**, when the owner says stop while a run is in progress, run `olivercode drain --stop` and say the run ends after the work in progress.

**How a run plans its repos:** it opens a drain only while the open drains are under the builder limit, which it tunes at each look, and queues the other repos. It plans them once: repos with a P0 story first, then the longest chain of blocked stories, then the owner's order. It notifies at the start and on a changed plan (at most every 10 minutes), and when no story lands for 30 minutes; the status names what is building, what is queued and why the limit is low.

**Only the owner answers** a release, a permission, spending, deleting unproven work (a stash, branch or worktree not proven landed; maintenance bundles and removes a proven one), a public change, an account change or an outside write. Ask nothing else during the run. A run's groom, before its first drain, files the stages of each closed stage 0 whose table names them, without asking; it files no stage 0 itself, and every other sweep still asks.

When a drain stops a story, the chat rewrites nothing: the run judges and rewrites it.

A question asked in chat is one plain sentence under 40 words that ends in a question mark, with the recommendation after it.
