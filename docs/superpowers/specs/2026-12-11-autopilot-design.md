# Autopilot: a story run to done without a person

## Intent

A person ticks **Autopilot** on a story and walks away. Pickup runs it and its sub-stories as it
does today, but nobody is needed along the way: sessions decide their own questions and write the
answers down, the board keeps stalled sessions going and lands finished sub-stories, and at the
end the master's session writes a report of what landed and every question it answered. The
person reads that, and changes any answer they disagree with by replying on the master's tile.

This is the board-driven version of the `autopilot` Claude Code skill (`~/.claude/skills/autopilot`).
Chosen over a supervising session (approach B) because it works for every agent kandalf runs, needs
no long-lived extra session, and is mostly rules pickup already half-follows.

## Goals

- One tile line, `Autopilot`, written and removed by a box in the tile dialog. A sub-story is on
  autopilot when it or a master above it says so (read from the family text, as Base is).
- A session on autopilot is told never to wait for a person: a question is decided with its own
  recommendation and written on its tile as a `**Decision YYYY-MM-DD:**` line; anything needing the
  person's permission is left undone and said on the Handoff line.
- The board, each look, for autopilot stories in flight:
  - an idle session without a Ready line (it stopped, perhaps to ask) is told to decide and carry on;
  - a lost or failed one is restarted (Continue);
  - a master's ready sub-stories are merged by the existing Merge finished sub-stories run, which
    lands them **one at a time**, each rebased onto the Base the last one moved, so two finished
    together never conflict past repair; a run is started only when none is going;
  - a ready story on its own is sent its merge;
  - never a push, never a squash.
- Landing happens on the story's **Base** branch only. Ticking the box on a tile with no Base (its
  own or a master's) writes `Base: autopilot/<key>`; the board cuts that branch from the trunk when
  the first session starts. A story on autopilot whose trunk is the store's trunk is never merged by
  the board: that merge is the person's.
- When the last sub-story has left In flight, pickup already starts a session on the master. On
  autopilot that session writes the report: the sub-stories' decision lines gathered into a numbered
  `## Questions answered by Claude` log (Q1, Q2…) in the plan doc, and an `## Autopilot report`
  section above it, then its Ready line. The board never merges a master with sub-stories.
- Changing an answer: the person replies on the master's tile ("Q3: the other option"). Its session
  marks the change in the log and files it as a new sub-story in In flight carrying the person's
  answer as a decision; pickup runs it, and autopilot lands it like any other. When every sub-story
  has landed again, the board tells the master's session to bring the report up to date.

## Non-goals

- No independent reviewer: each session's own gates are the review (approach B's strength, given up).
- No pushing, and no merge of Base into the trunk.
- The board doesn't write the question log itself; the master's session does.

## Anti-goals

- A loop that never ends: the board gives up on a story after eight nudges with nothing changing on
  its tile, or three merges that didn't land, and says so on the console. What it did is kept in the
  job ledger (state "autopilot"), so a server restart neither repeats nor forgets it.
- Stopping a session that is working: an idle session that asked nothing is nudged only after five
  minutes, and each action re-reads the job first and skips it if it moved on.
- Landing on the trunk because a Base line was missing: a story is merged only when every repo it
  works in was cut from its Base and that Base isn't the repo's trunk. Merge runs are given only the
  autopilot sub-stories (merge_finished's keys), and one merge per Base is under way at a time.

## Review fixes (2026-12-11)

A fresh review found ten defects in the first cut; each is fixed above: a failed merge re-sent forever,
a nudge cancelling a merge under way, the trunk check missing a repo's own trunk, non-autopilot siblings
merged, sub-stories of a master outside In flight merged in parallel without their Base, the prompt
naming the trunk as the landing branch, ready-but-gone sessions restarted, stale reads before acting,
the memo lost on restart, and the Autopilot line shown as description text on the page.

## Shape

- `tiles.py`: `AUTOPILOT_RE` and `autopilot(md)`, twin in `board.html`, cases in `tile_cases.json`.
- `pickup.py`: `entered` marks the job `autopilot`; `prompt` adds the autopilot paragraph; `start`
  cuts a missing Base branch for an autopilot job.
- `autopilot.py` (new): `look(store, snap, sessions)`, its memory in the ledger, run by the server's watch after each
  pickup tick, outside the ledger lock, acting only through pickup's own `reply`, `restart` and
  `merge_finished`.
- `board.html`: the Autopilot box beside Full suite on merge.
