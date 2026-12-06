# Task tiles and due dates

## Intent

The board tracks code stories that an agent picks up. The person also has things to do that no
agent should touch: file for an LLC, renew a domain, call someone, general reminders. Today the
only way to keep one on the board is a tile that says `No pickup`, which still looks and acts
like a code story (Split, Draft options, Model, Base, Repos, the red unmerged outline) and has
no notion of when it is due. A **task** is a tile the board treats as plain to-do: never given
to an agent, with none of the code parts, and with an optional due date the board shows and the
server reminds about on the day with a desktop notification.

The person watches the board as their status page, so tasks live in the same boards and columns
as code stories, not on a board of their own.

## Goals

- **A task tile.** A tile with a line of its own, `Task`, is a task. The tile's dialog has a
  box, **Not for an agent (task)**, that writes and removes the line.
- **No agent ever touches a task.** Pickup never picks it up, in any column, at server start or
  on a look; nothing on its card or dialog starts a session or asks an agent anything.
- **No code parts on a task.** Its card has no Split…, Draft options, Status, Continue, Pause,
  Merge, reply box or session block; its dialog hides Model, Base, Repos and Full suite on merge;
  it is never outlined red for an unmerged branch. A pickup hint ("will be picked up") never
  shows on it.
- **A task looks like one.** Its face has a small `task` tag, so a column that mixes tasks and
  code stories reads at a glance.
- **A due date on any tile.** A line of its own, `Due: 2026-12-15`, gives a tile a due date.
  The dialog has a **Due** date field (every tile, task or not) that writes and removes it.
- **The due date shows.** The tile's face shows the date (`due Dec 15`). It is amber from three
  days before the date through the day itself (`due today` on the day), and red once the date
  has passed (`overdue · Dec 15`). A tile in a Done column shows no colour.
- **Sort by due date.** The Sort menu has **Due date, soonest first**; tiles with no date go last.
- **A desktop reminder on the day.** While `kandalf serve` runs, on the due date at 09:00 local
  time (or at the first look after, if the server starts later that day) it sends a desktop
  notification for each open tile due that day. A tile still open after its date is reminded
  again once a day, at the same time, until it is done. Open means on the Build or Plan board and
  not in a Done column; archiving or moving it to Done ends the reminders.
- **Reminders work with pickup off.** They are not part of pickup: a store with
  `"pickup": false`, or with no app at all, still gets them.

## Non-goals

- Recurring tasks, snoozing, or a time of day per tile.
- Clicking a notification to open the board.
- Email, phone or calendar reminders.
- A setting for the 09:00 hour or the three-day amber window (constants for now).
- A third board or a column kind for tasks (Approaches, B and C).

## Anti-goals

- An agent reading or writing a task: no session, no Draft options, no Split, no Organize
  proposal, and no Combine title suggestion when any tile being combined is a task.
- Notification spam: a tile is reminded at most once a day, and the reminders of one look go out
  as one notification ("3 due today: PLN-140 File for the LLC, …"), not one each. A restart of
  the server the same day doesn't remind again.
- A reminder that is committed to the store: what was reminded is server state, not board text.

## Approaches

- **A. A line on the tile (picked).** `Task` on its own line marks the tile, like `No pickup`,
  `Blocked by` and the attribute lines. Tasks sit in the normal columns and move through To do,
  In flight and Done. Reuses the tile grammar, the twin-reader rule and the dialog's field
  pattern. The cost: tasks and code stories share columns.
- **B. A column of their own.** A column named like "Tasks" makes its tiles tasks, as decision
  columns work by name. Nothing to write per tile, but a task can't show progress apart from
  archiving.
- **C. A third board, `tasks.md`.** Fully apart from code, but every board name and rename path
  (store.py, renaming.py, the page's board switcher) learns a third board, and what's due is on a
  board the person isn't watching.

The person picked A, and C (the desktop reminder) of the earlier choice between no dates, dates
on the board, and dates plus a reminder.

## The decided parts

- **Grammar.** Two new twin rules, in `tiles.py` and `board.html` (comments name the twin), each
  with cases in `tile_cases.json`'s `lines`:
  - `Task`: an indented line of its own, `Task` (any case, an optional trailing `.`). Not the
    word inside prose, and not a sub-task line.
  - `Due:` an indented line of its own, `Due: YYYY-MM-DD` (optional backticks and trailing `.`,
    as the other attribute lines). A line with a date that isn't a real date is not a due line.
- **A task's family (my call).** `Task` is read from the family, as `No pickup` is
  (`opted_out(family_text(...))`): a sub-story of a task is a task too, so a task master never
  has a code sub-story picked up under it and never needs Merge finished sub-stories. A due date
  is not inherited: each tile has its own or none.
- **Pickup.** A task is left alone as `No pickup` is, and the startup list says "a task" as the
  reason it has no session.
- **Becoming a task while something runs (my call).** The dialog's task box is disabled, with
  the reason in its title, while the tile (or a sub-story, for a master) has a session, a place
  in the pickup queue, a draft, a split or a merge run, as Split and Combine already refuse such
  a story. (The page saves the whole board file, so this is the page's check only; a hand edit
  is allowed, below.) A `Task` line written by hand onto such a tile stops nothing that is at
  work: a started, idle or paused session carries on, and the card keeps its session block and
  buttons until the job ends (the code parts are hidden only on a task with no live job). A job
  still queued is not at work: it gives up its place in the queue, as a tile that becomes
  blocked does, so a task never gets a first session.
- **Tiles without a key (my call).** They get reminders too. What was reminded is kept by the
  tile's key, or by its title for a tile without one; editing an unkeyed tile's title the same
  day may remind it once more, which is accepted.
- **Combine (my call).** A task may be combined with other stories. The survivor keeps its own
  `Task` line or lack of one, as it keeps its other lines. Its `Due:` is its own, else the
  earliest of the others', so no due date is lost silently.
- **Reminders module.** A new module (e.g. `remind.py`) is the only one that runs the desktop
  notifier: `osascript -e 'display notification …'` on macOS, `notify-send` on Linux when it is
  on the PATH, else the reminder is only logged. Every reminder is also logged on the server's
  console. The notification's title is `kandalf · <store name>`.
- **Its own watch turn.** The server's watch loop gets a reminders turn beside the drafts,
  organize and split turns, which runs whether pickup is on or off. It looks at most once a
  minute.
- **What was reminded** is kept in a gitignored state file in the store, beside
  `board-pickup.json`, as tile key and date, so a restart the same day doesn't remind again.
- **Docs.** README: two rows in Tile conventions (`Task`, `Due:`), a sentence in Pickup, a short
  Reminders section under "The board without an agent". A CHANGELOG line under Unreleased.

## Left to the builder

- The tag's and the due chip's exact look in each theme, using the existing tag styles.
- The state file's name and shape, and how old entries are dropped.
- How the reminders turn reads the boards (the page's parse or `tiles.py`; tiles.py is the
  Python reader).
- Whether `Task` and `Due:` are written above the sub-tasks, as `Model:` is (follow `withModel`).
- What a task in a decision column shows: Answer and Decide stay (a person decides), Draft
  options goes.
- Tests: Python for grammar cases, pickup leaving a task alone, the reminders turn (fake clock,
  fake notifier: once a day, batched, pickup off, done and archived tiles skipped, restart the
  same day); page tests for the face, dialog fields, sort and hidden buttons.
