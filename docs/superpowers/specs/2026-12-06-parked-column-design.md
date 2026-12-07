# A Parked column for finished stories that aren't merged yet

## Intent

Sometimes a story's work is done but the person isn't ready for the feature: it shouldn't be in
the trunk yet. Today such a story has nowhere to go. It stays in In flight with its green
`Ready for review` outline, mixed in with the stories being worked on, or it is dragged to Done
and outlined red as a mistake. And while it waits, the trunk moves on: its branch stays on an
old commit, so the day it is wanted the rebase may be large and may conflict.

A **Parked** column is where such a story waits. It keeps its branch, worktree and session. The
server keeps its branch rebased on the tip of the branch it will merge into, so that the merge,
whenever the person asks for it, is a clean fast-forward. Squash, Merge and Push stay what they
are: steps the person asks for from the tile, when the story is really going in.

"The trunk" below means the branch the story merges into: the store's `trunk`, or the tile's
`Base:` branch (`pickup.story_trunk`), per repo.

## Goals

- **A Parked column on the Build board.** A column whose name says parked or on hold (see The
  decided parts) is a parked column. A tile in it is a parked story.
- **Parking is a move.** Dragging a tile into the column parks it; dragging it out unparks it.
  A **Park** button on the card of a story that is ready for review in In flight does the same
  move, and makes the column first when the board has none.
- **A parked story keeps its work and gives up its session.** Its branch, its worktrees and its
  session line stay as they were. Its session writes a handoff on the tile and is then removed
  (stopped and taken off the agent's list), so nothing of it lingers while the story waits. No
  session works on it while it is parked unless the person asks (a message, a review step, or
  Resolve), and that is a new session taking over from the handoff.
- **Merge at any time.** A parked story's card has the session block it had in In flight: Status,
  the message box, and for one that is ready for review the **Squash**, **Merge into** and
  **Push** boxes (or **✓ Close** when there is nothing to merge). They do what they do today.
- **The server keeps it current.** While `kandalf serve` runs with pickup on, it looks every few
  minutes at each parked story, and rebases its branch onto the trunk when the trunk has moved.
  It is plain git in the story's worktree: no agent, no tokens.
- **Rebase now.** A **Rebase** button on a parked card does that story's rebase at once, and a
  **Rebase all** button in the column's header does every parked story's.
- **A conflict is the person's call.** A rebase that doesn't apply cleanly is aborted, so the
  branch is exactly as it was. The card says it conflicts with the trunk, and has a **Resolve**
  button that sends the story's session in to rebase and resolve it.
- **The card says where the branch stands.** One line: on the tip of the trunk, how many
  commits behind it, that it conflicts, or why it wasn't rebased.
- **Parked reads as parked.** A parked tile has neither the green ready outline nor the red
  unmerged outline, and it isn't one of the map's pulsing Next up stories: nothing is waiting on
  the person.

## Non-goals

- Fetching or pulling. The rebase is onto the local trunk branch as it is; the server never
  talks to a remote.
- Pushing a rebased branch. A parked branch that was pushed before will differ from its remote
  after a rebase; the server leaves the remote alone until the story is merged, when it deletes
  the remote branch.
- Running tests after a rebase. The merge, when it comes, has the session run the tests for
  what the story changes, as it does today.
- Squashing while parked. The story's commits are kept as they are until the person ticks Squash.
- A command line for it (`kandalf rebase`). The board's buttons and the timer are the way in.
- Parking on the Plan board. Only the Build board has sessions and branches.
- A `Hold` line that parks a tile where it is (Approaches, B).

## Anti-goals

- **A branch left mid-rebase.** Whatever happens (a conflict, a failed command, the server
  stopped half way), the worktree must never be left with a rebase in progress by the server's
  own doing, and no commit may be lost. A worktree found mid-rebase that the server didn't
  leave so is not touched.
- **A rebase under someone's feet.** Never while the story's session is at work, never in a
  worktree with uncommitted changes, never in the person's own checkout.
- **An agent started by the timer.** The timer only ever runs git. A session starts on a parked
  story only when the person presses something.
- **The same failed rebase over and over.** A conflict is tried again only when the trunk or the
  branch has moved since, or when the person presses Rebase.
- **Board churn.** A rebase writes nothing to `build.md` and commits nothing to the store. Where a
  branch stands is the server's state and git's, not board text.
- **A parked story merged by anything but its own review steps.** A master's **Merge finished
  sub-stories** leaves a parked sub-story out.

## Approaches

Where a held story lives:

- **A. A Parked column (picked).** A column between In flight and Done. Parking is a drag, the
  held stories are out of In flight, and the column's header is the place for Rebase all. It
  costs a new twin rule (the column's name, in both readers) and existing boards need the column
  made, which the Park button does.
- **B. A `Hold` line on a tile that stays in In flight.** No new column, and it works on every
  board at once. But held stories stay mixed in with the ones being worked on, which is the
  clutter this is meant to remove.
- **C. Park in Done.** Done already puts up with an unmerged branch. But Done would mean two
  things, and Clear, the stats and the map's Hide done would each have to tell them apart.

Who rebases:

- **1. The server, with plain git (picked).** It checks whether the trunk moved and rebases in
  the story's worktree. A conflict is aborted and shown, and the person decides whether to send
  the session in. Nothing is spent unless they do.
- **2. The story's session, every time.** It could resolve conflicts and run the tests again on
  its own, but every move of the trunk would wake one session per parked story.

The person picked A and 1: 1 for the cost, and because a timer that starts agents is the kind
of surprise the board avoids.

## The decided parts

Decided by the person: a holding area off In flight; merge at any time from it; the branch
kept rebased on the tip of the branch it merges into, on a timer or a button; squash and merge
unchanged and separate from it; a Parked column; the server doing the rebase with plain git, a
conflict aborted and shown, and the session sent in only when asked.

Everything below is this design's call, for the person to check.

### The column

- **Its name.** A column is a parked column when its name matches `PARKED_COL_RE`: `parked`,
  `parking`, `on hold`, `holding`, `held`, `shelved`, with the same "never one that says not"
  guard as `IN_FLIGHT_RE` and `DONE_COL_RE`. It is a twin rule: `tiles.py` and `board.html` both
  have it, with cases in `tile_cases.json`. A name that matches more than one of the three
  (pickup, parked, done) is read as pickup first, then done, then parked; `pickupColumn` in
  `board.json` still wins for pickup.
- **Only on the Build board.** A column of that name on the Plan board is an ordinary column.
- **Not in the template.** `templates/build.md` is unchanged: a board gets the column when it
  is first wanted. The **Park** button adds `## Parked` directly before the first Done column
  (at the end when there is none) and moves the tile to its top, in one save. A person may also
  just type the heading.
- **The Park button.** On the card of a keyed story in In flight whose tile has a
  `Ready for review` line and a session line, beside its review boxes, whatever state its job is
  in. Any tile with a branch may be dragged in by hand, ready or not.

### What parking does to the session

Today a tile that leaves In flight ends its job once its session is seen idle, and the card of a
tile outside the pickup column shows no session. For a parked column:

- **Leaving In flight for Parked** (decided by the person: parking writes a handoff and
  deletes the session). A session at work or idle is stopped and resumed once, told the story
  is parked and to write its handoff in full and stop, as the Pause button does with its own
  wording. Once it stops, the story is paused and its session is removed (`pickup.retire`:
  stopped and taken off the agent's list). A session that can't be resumed for the handoff, or
  is already gone, is paused at once with the `Handoff:` line the tile has, and removed if it
  is still listed. One told to merge just before is left to finish. A queued story that is
  parked loses its place in the queue, as any tile that leaves does. So a parked story at rest
  is always paused, with a handoff and no session.
- **After a reply.** A session started by a message, a review step or Resolve on a parked
  story works until it stops. If it stops waiting for the person (a question, an error) it
  stays, so the message box can answer it. Otherwise it is removed and the story is paused
  again, with the `Handoff:` line it was told to keep current; it is not resumed a second time
  for another handoff.
- **A parked story holds no slot.** It doesn't count towards "stories at once" (`parallel`) or
  a master's `sessions`, and it isn't a sub-story "in flight" for the rule that keeps a master
  from being picked up.
- **Pickup never starts on a parked tile by itself**: not at the server's start, not on a look,
  not when `No pickup` goes.
- **The card in Parked** shows the session block as a card in In flight does, for the parked
  job: the session line, Status, the message box with the review boxes when the story is ready
  for review. It has no Pause and no Continue (move it back to In flight to carry on), shows
  its handoff, and offers the attach command only while a session is there to attach to.
- **A tile parked with no live job.** A tile dragged into Parked whose job ended earlier (it
  left In flight some time ago), or that never had one, but whose session line names a branch
  and worktree, is a parked story all the same: the rebase goes by the session line
  (`pickup.tile_cuts`), and its card shows the session block as a paused parked story's. A job
  that ended keeps the board's own session id, and a session of that id still on the agent's
  list is removed. One built from the tile's session line alone is marked `adopted`: the board
  didn't start that session, so parking never stops or removes it, and the card keeps Copy
  attach. A tile that opts out of pickup (`No pickup`, a task) gets no job in Parked at all.
- **A message or a review step** from a parked card goes through `pickup.reply` as it does in
  In flight: the session is resumed, or taken over in its worktree when it can't be. A parked
  story that is paused, or whose job ended, is not refused as a paused one is in In flight: a
  new session takes over in its worktree, given the reply after its take-over prompt, as for a
  conversation that can't be resumed. So merge at any time holds for every parked story. While that
  session is at work the story is still parked; it is not paused for being outside In flight
  (as a session told to merge isn't today).
- **After a Merge**, the session closes the story to Done as today. Its prompt's "leave the tile
  in In flight" becomes "leave the tile where it is".
- **Back to In flight.** A parked story dragged back keeps its job. A paused one is taken over
  from its handoff, as a paused tile coming back is today. One that is ready for review just
  sits there ready; no new session starts on it.
- **To Done, Archive or Delete.** As from In flight today: Done unmerged is outlined red,
  archiving tidies only when nothing would be lost, deleting asks.
- **A master.** A parked sub-story is left out of **Merge finished sub-stories** ("parked"),
  and is still one of the master's sub-stories not yet done, so the full suite's "last of its
  master's" rule waits for it. A master may be parked itself; its sub-stories are not parked by
  that.
- **`Blocked by` a parked story** stays blocked: parked is not done.

### The rebase

One rebase of one story, per repo the story works in (each cut on its session line):

1. Skip, with the reason, when: the story's session is at work or pausing (one told to merge
   is at work); the worktree isn't
   there; it isn't on the story's branch; it has uncommitted changes (untracked files that
   aren't ignored count); a rebase, merge or cherry-pick is already in progress there; the
   trunk branch isn't in that repo.
2. If the trunk's tip is an ancestor of the branch, it is current: nothing to do.
3. Otherwise `git rebase <trunk>` in the worktree, non-interactive, with no editor and no
   prompt (signing or a hook that asks must fail, not hang; a time limit ends a rebase that
   hangs, and is treated as a failure).
4. If it fails for any reason, `git rebase --abort`, and check the branch is at the commit it
   was at before. The result is "conflicts", with the files git named when it named any. Only
   the rebase this look started is aborted (its head-name and orig-head say so); one someone
   began beside it is left alone.

The look checks the story again just before git runs and claims the rebase in the ledger
(`"rebasing"`) in one transaction: a session started since the look began skips it. While the
claim stands nothing starts, resumes or tidies a session in the story's worktrees: a reply,
Continue or Start now is refused ("its branch is being rebased: try again in a moment"), and
pickup's look leaves the story for a later one. The repo's own checkout is never rebased.

The target is always `pickup.story_trunk` for that story and repo: the store's trunk, or the
`Base:` branch a story or its master names. A sub-story is not rebased onto its master's
branch, since it wasn't cut from it.

A story in several repos is rebased repo by repo; one repo's conflict doesn't stop the others,
and the card says which repo each line is about.

**When.** `"parkedRebase"` in `board.json`: minutes between looks, default `10`; `0` turns the
timer off, leaving the buttons. It is in the settings panel and the README's config table. Each
look does the rebase above for every parked story whose trunk tip or branch tip changed since
the last look that settled it (current, rebased or conflicted), so a quiet repo costs a
`rev-parse` per story and nothing else. The buttons skip that memory and always try. Rebases run
one at a time, never two in one repo at once, on the server's watch thread or one like it, never
on a request's thread: the button's request returns at once and the card follows the state.

**With pickup off** (`"pickup": false`, or no app): no timer and no buttons; parked tiles are
ordinary tiles.

**State.** What the server remembers per parked story and repo (the trunk tip and branch tip of
the last attempt, its result, the conflicting files, when) is server state beside the ledger's,
not board text, and reaches the page with the pickup view. It follows `view_cases.json` where
the page reads it.

### What the card shows

Under the session line of a parked card, one line per repo (the repo's name only when the story
has several):

- `on the tip of dev`
- `3 behind dev` (the timer is off, or the next look hasn't come)
- `on the tip of dev, rebased Dec 6 14:02` once the server has rebased it, for as long as it
  is parked: the gate results on its `Ready for review` line are from before that rebase
- `conflicts with dev: kandalf/pickup.py, README.md` with **Resolve**
- `not rebased: uncommitted changes` (or the other skip reasons)

and a **Rebase** button. The column's header has **Rebase all** when the column has a parked
story with a branch. A parked tile with no session line and no branch shows none of this.

**Merge after a rebase.** The Merge reply for a story the server has rebased since it was
parked says so, and has the session run the tests for what the story changes before it
fast-forwards the trunk.

**Resolve** sends the story's session a message through `pickup.reply`: rebase the branch onto
the trunk, resolve the conflicts, run the tests for what the story changes, bring the
`Ready for review` line up to date, and stop without merging or pushing.

### Merging, and what follows (decided by the person, after the first plan)

- **Squash waits for the merge.** A parked branch is never squashed while it waits. On a
  parked card the **Squash** box counts only with **Merge** ticked, and the server refuses a
  squash without a merge for a parked story.
- **Two ways to merge.** Ticking **Merge** (with **Squash** and **Push** as wanted) on the
  story's card, as today: when the steps are done the session moves the tile to Done. Or
  dragging the tile to Done: for a story on the Build board that can take a reply (parked, or
  ready in In flight, not at work) and has something to merge, the drop asks "PLN-74 isn't
  merged into dev. Merge it now?" with **Squash** and **Push** boxes, and **Merge**, **Just
  move it** and **Cancel**. Merge sends the same reply the card's boxes send and leaves the
  tile where it is; the session moves it to Done when the merge has landed. Just move it is
  the plain move there was before (the tile is outlined red in Done until merged).
- **A merge that doesn't land** leaves the tile where it was, with why on its `Handoff:` line,
  as today. Nothing is deleted.
- **After a merge from the board lands** (the tile is in Done and its session has stopped),
  the server tidies the story at once instead of waiting for the archive: it removes the
  session, removes the worktree and deletes the branch, in every repo, under the rules
  archiving has (`pickup.tidy`: the branch is in the trunk, nothing uncommitted, the session
  not at work, all or nothing across the repos). "In the trunk" goes by git alone (an ancestor,
  or a merge that would change nothing), never by a commit message naming the branch, since a
  story reopened after its merge gets its old branch name back. The mark goes when the board
  starts a new session for the story, or its tile leaves Done after it was there. `"tidy": false` keeps everything, as it does
  for archiving. Archiving still tidies what is left.
- **The branch on the remote goes too**, when the story's branch was pushed (it has a
  remote-tracking ref): run by the server, only after the local tidy went through, and only
  when the remote branch itself can be shown to be in the remote's trunk, going by the
  remote-tracking refs as they stand (the server never fetches): it is an ancestor of
  `<remote>/<trunk>`; or merging it into `<remote>/<trunk>` would change nothing (a rebase or
  a squash); or it is an ancestor of the local branch as it stood when it was tidied, and the
  trunk that held the merge then is in `<remote>/<trunk>`. The delete is conditional on the
  remote branch still being at the commit that was checked (`git push
  --force-with-lease=<branch>:<sha> <remote> :<branch>`), so a branch someone pushed to since
  is left alone. It never names any branch but the story's, and never the trunk. When it can't
  be shown, or the delete is refused, the remote branch stays, the console says why once, and
  it is tried again now and then (not more than every ten minutes). A branch that stays is
  never a loss; deleting one that wasn't merged would be.
- **A story merged by hand**, outside the board, is not tidied this way; archiving does it.

### Elsewhere on the board

- **Outlines.** No green ready outline and no red unmerged outline in a parked column. The
  parked card's own look (a muted outline or a `parked` tag) is the builder's.
- **The map.** A parked story is drawn as its own state, not done and not in flight, doesn't
  pulse as Next up, and stays when Hide done is on.
- **Stats.** A **parked** count beside ready for review and not merged; a parked story isn't
  counted as ready for review.
- **Clear and Sort** are unchanged; Clear is Done's.

### Docs

README: a **Parked** part under "Review and merge", the tile conventions table (the column),
the config table (`parkedRebase`), Safety (the server rebases parked branches in their
worktrees). A line under `## Unreleased` in `CHANGELOG.md`.

## Left to the builder

- Where the code goes. A module of its own for the rebase (the git steps, the look, its state)
  seems right, with `pickup.py` and `jobs.py` changed only for what a parked job is; all git
  goes through the helpers there are.
- How the ledger says a job is parked (a state of its own, or a mark on idle, lost and paused),
  as long as the behaviour above holds and old ledgers load.
- The names of the page's functions and the server's routes, and the wording of the card's
  lines beyond the examples.
- The time limit on a rebase, and how a hung one is ended.
- Which tests are cases in `tile_cases.json` and `view_cases.json` and which are unit tests; the
  rebase itself is tested against throwaway repos in temp dirs.
