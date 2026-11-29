# Merge finished sub-stories to dev

## Intent

When several sub-stories of a master are ready for review, merging them today means opening
each tile and sending Merge from its reply box, one at a time, waiting for each to land before
the next (each rebases onto the trunk). One action on the master should do that for every
sub-story that is ready, in a sensible order, and can be pressed again later when more are ready.

## Goals

- A **Merge finished sub-stories to dev** button on a master's tile (the label names the
  story's trunk or `Base:` branch), shown while at least one of its sub-stories has a session
  that is ready for review and not at work.
- It merges only the sub-stories ready at the moment it is pressed. Pressing it again later
  merges the ones that have become ready since.
- Merges run one at a time, never two against the trunk at once.

## Non-goals

- Waiting for unfinished sub-stories and merging them when they become ready.
- Sub-stories already in Done with an unmerged branch (outlined red): their sessions are
  usually closed. They are left out.
- A new way of merging. Each merge is the same reply the tile's own Merge checkbox sends.

## Anti-goals

- Two merges racing for the trunk.
- Carrying on past a conflict or a failed gate, so later merges land on top of a broken one.

## Approaches

1. **The server sends each sub-story's own session its merge, in turn** (picked). The ledger
   keeps a merge queue on the master; the server sends the first sub-story the reply its Merge
   checkbox sends (`pickup.reply`), and the look after its tile reaches Done sends the next.
   It reuses the review prompt as it is, the session that wrote the code resolves its own
   conflicts, and the "full suite only on the last sub-story" rule (`still_to_merge`) works
   unchanged. It costs N sessions waking one after another.
2. One one-shot session merges every branch, as Split and Organize run theirs. Rejected: it
   knows none of the stories, it is a second merge path to keep in step with the first, and its
   context fills with many sub-stories.
3. The server runs the git commands itself. Rejected: the first conflict has nobody to resolve
   it, tile updates and the full suite still need a session, and sessions doing git work in
   worktrees is the project's rule.

## Design

- **Order.** Key order, except that a sub-story another one in the batch is `Blocked by`
  goes before it.
- **Options.** A small dialog (or inline row) with **Squash** and **Push** checkboxes, as the
  reply box has; Merge is implied. The same steps go to every sub-story in the batch.
- **The queue.** Kept in the ledger (`board-pickup.json`) against the master: the keys still to
  merge, the steps, and the one being merged now. Changes go through a transition in `jobs.py`,
  as every other ledger change does.
- **Advancing.** `pickup.tick` sends the next reply when the current sub-story's tile has left
  In flight (its session moved it to Done). If its session stops with the tile still in flight
  (the `closing` flag is dropped, as now), the merge didn't go through: the queue stops, and the
  master's tile and the console say which sub-story it stopped at and that its tile says why.
- **Pressing again** while a queue is running is refused ("already merging PLN-91"); once it has
  finished or stopped, pressing again starts a new batch from whatever is ready then.
- **Refused** when no sub-story is ready, or when a ready one's session is at work, pausing or
  paused (it is skipped, not refused, if others are ready, and the page says which were left).
- **Full suite.** Unchanged: each reply already says whether its merge is the master's last.
- **Server.** One new POST action beside `reply` in `serve.py`, calling a new `pickup` function.
- **Page.** The button and its state ("Merging PLN-91, 2 more to go", "Stopped at PLN-92") on
  the master's tile in `board.html`, drawn from what the server sends (`summary()["merges"]`,
  from `ledger.merge_offers`). The page doesn't decide which sub-stories are ready, so this is
  not a twin rule and has no `view_cases.json` case; an older server sends no `merges` and the
  page shows no button.
- **Docs.** README's "Review and merge" and "Master stories" paragraphs; a CHANGELOG line.

## Left to the builder

- The exact ledger shape and the transition names.
- Whether the options are a dialog or an inline row, matched to how the tile's reply box looks.
- The console wording.
