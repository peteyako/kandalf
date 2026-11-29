# A merge run carries on to the end

## Intent

On the dinkedin board, Merge finished sub-stories merged PLN-120 and then stopped at PLN-121. The
reason was logged only on the server's console. The likeliest cause is that the board still saw
PLN-121's old session as at work. Two minutes later a second press merged PLN-121. A run that
stops at the first sub-story it can't merge this moment makes the person press again and again.
Once pressed, a run should merge every sub-story in its batch that can be merged, in order, and
stop only when the batch is done.

## Goals

- **The next sub-story is at work, or pausing:** the run waits for it, looking again each time
  the board does, and sends its merge once it is idle or gone.
- **The next sub-story is no longer ready, paused, or out of In flight:** it is left out, with
  why, and the run goes on to the one after.
- **A sub-story already in Done when its turn comes** (merged from its own tile) is passed over,
  counted as merged.
- **A merge that doesn't land** (its session stops, is paused or is given another message with
  the tile still in In flight; or the tile leaves In flight for anywhere but Done) is left out,
  and the run goes on. A merge that didn't land left the trunk as it was, so the next merge is
  safe.
- **A reply that can't be sent** (pickup.reply's reason) leaves that sub-story out too.
- **When the batch is done,** a run that left nothing out is gone. One that left some out stays
  as `"finished"`, and the master's tile says what was merged and what was left out, with why.
  The note clears on the next press, or once every sub-story it left out is done.

## Non-goals

- Retrying a sub-story that was left out. Pressing again does that.

## Anti-goals

- Two merges against the trunk at once: still one at a time.
- A run that waits for ever on a sub-story that will never be ready: only "at work" (started or
  pausing) waits, and that ends when the session stops.

## Approaches

1. **One step function, used by the button and by tick** (picked). `_step_run` looks at the
   current sub-story. It sends its merge, waits on it, sees it land, or leaves it out, and moves
   on until it has sent one or the batch is done. `merge_finished` calls it once; tick calls it
   each look.
2. Keep the two paths and add more cases to each. Rejected: the button and tick would each need
   every case, and they drift apart.

## Design

- **The run:** `{"state": "merging" | "finished", "current", "sent": bool, "waiting": why or
  absent, "left", "merged", "skipped": [{"key", "why"}], "steps"}`. "stopped" goes, and with it
  `merges_stop`.
- **Ledger transitions:** `merges_start` (replaces a finished run), `merges_sent`,
  `merges_wait(why)`, `merges_landed`, `merges_skip(why)` (the last two move on to the next key,
  or finish), and `merges_drop` (a finished run).
- **Page:** "Merging PLN-121 into dev · 3 more to go", "Waiting for PLN-121 (at work) · 3 more
  to go", and once finished "Merged PLN-120, PLN-121. Left out: PLN-124 (its merge didn't land:
  its tile's Handoff line says why)", with the button when something is ready.
- **Docs:** the README and the existing CHANGELOG line (the feature is unreleased).
