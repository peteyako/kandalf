# Task tiles and due dates Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A `Task` tile that no agent ever touches and that drops every code part, and a `Due:` line on any tile that the board colours and the server reminds about with a desktop notification.

**Architecture:** Two new tile lines, read by both readers (`tiles.py` and `board.html`, with shared cases in `tile_cases.json`). Pickup and every agent entry point (Draft options, Split, Organize, Combine's title) refuse or skip a task. A new module, `remind.py`, owns the reminder rule and is the only one that runs the desktop notifier; the server's watch loop calls it every turn, pickup on or off. The page reads the same lines for the face, the dialog and the sort.

**Tech Stack:** Python 3.10+ standard library only; one self-contained `kandalf/board.html`; `unittest`, `node --test`.

**Spec:** `docs/superpowers/specs/2026-12-05-task-tiles-and-due-dates-design.md`

## Global Constraints

- Python 3.10+, standard library only; no new dependencies. `kandalf/marked.min.js` is never edited.
- Every rule written in both `tiles.py` and `board.html` names its twin in a comment ("same in board.html (TASK_RE there)") and gets cases in `tile_cases.json`, not a test on one side only.
- A page function the tests need goes between `function parse(` and `// A plan doc (anything` in `board.html`, and into the returned object at the top of `test_page.js`.
- `remind.py` is the only module that runs `osascript` or `notify-send`.
- Reminders at 09:00 local (`REMIND_AT`); amber from 3 days before the due date (`DUE_SOON_DAYS = 3`); at most one reminder per tile per day; one notification per look; title `kandalf · <store name>`.
- Tests never touch a real store: temp dirs only.
- Before each test run or agent dispatch: `sh ~/.claude/bin/memwait.sh`.
- Commit subjects `feat(board): …`, `feat(pickup): …`, `docs: …`; a CHANGELOG line under `## Unreleased` for each user-visible change; README updated where a convention or behaviour changes.
- Gate: `python3 -m unittest discover -p "test_*.py"` and `node --test test_page.js`.

## Review Focus

1. **A `Task` line typed by hand onto a story that is queued or at work.** Expect: queued gives up its place and never starts; at work carries on with its card's controls. (Task 2 tests both.)
2. **A due tile in a Done column, or archived, on its due day.** Expect: no reminder, no colour. (Task 4 and Task 5 test it.)
3. **The server started at 11:30 on the due day, then restarted at 12:00.** Expect: one reminder at the first look after 11:30, none after the restart. (Task 4.)
4. **A malformed date (`Due: 2026-02-30`, `Due: next week`).** Expect: not a due line on either side; no chip, no reminder, no crash. (Task 1 cases.)
5. **A task master with a sub-story in In flight.** Expect: the sub-story is a task too: no session, no Split, no Draft options. (Task 2 and Task 5.)

---

### Task 1: The `Task` and `Due:` lines, read the same by both readers

**Files:**
- Modify: `kandalf/tiles.py` (beside `OPT_OUT_RE`, `opted_out`, and `Snapshot`)
- Modify: `kandalf/board.html` (beside `MODEL_RE`/`modelOf`, `tileFacts`)
- Modify: `tile_cases.json` (`lines`), `test_tiles.py` (`READERS`), `test_page.js` (`READERS`, exports)

**Interfaces:**
- Produces (Python): `tiles.TASK_RE`, `tiles.DUE_RE`; `tiles.is_task(md: str) -> bool` (own line only); `tiles.due(md: str) -> str | None` (ISO date, only a real calendar date); `Snapshot.is_task(key: str) -> bool` (the tile or any master up its lineage has a `Task` line).
- Produces (page): `TASK_RE`, `DUE_RE`, `taskOf(md) -> boolean`, `dueOf(md) -> string | null`; `tileFacts` entries gain `task: boolean` (own line); `isTask(key, index) -> boolean` climbing `parent`.

- [ ] **Step 1: Add cases to `tile_cases.json` `lines`**

Kinds `task` (value `true`/`false`) and `due` (value date string or `null`):
`"  Task"`→true, `"  task."`→true, `"  Task: renew"`→false, `"  - [ ] Task the agent"`→false, `"  A task for later"`→false;
`"  Due: 2026-12-15"`→`"2026-12-15"`, ``"  due: `2026-01-02`."``→`"2026-01-02"`, `"  Due: 2026-02-30"`→null, `"  Due: next week"`→null, `"  Due 2026-12-15"`→null.

- [ ] **Step 2: Add `task: tiles.is_task` and `due: tiles.due` to `READERS` in `test_tiles.py`, and `task: md => page.taskOf(md)`, `due: md => page.dueOf(md)` to `READERS` in `test_page.js`; add `taskOf, dueOf, isTask` to the exports.**

Add `test_a_sub_story_of_a_task_is_a_task` to `test_tiles.py` (Snapshot over a build board with `PLN-01` having a `  Task` line and `PLN-02` `Part of PLN-01.`: `is_task("PLN-02")` true, a third unrelated tile false), and its twin in `test_page.js` through `page.open` and `page.isTask(key, page.tileIndex())`.

- [ ] **Step 3: Run both suites' case tests; expect failures for the two new kinds**

Run: `python3 -m unittest test_tiles` and `node --test test_page.js`
Expected: FAIL (`KeyError: 'task'` / `taskOf is not defined`).

- [ ] **Step 4: Implement the readers**

`TASK_RE = ^[ \t]+task\.?[ \t]*$` (I, M). `DUE_RE` follows `BASE_RE`'s shape for backticks and a trailing `.`, capturing `\d{4}-\d\d-\d\d`; `due()` returns it only when `datetime.date.fromisoformat` accepts it (page: build a `Date` from the parts and check the parts round-trip). Comments name the twins.

- [ ] **Step 5: Run both suites; expect PASS. Commit** `feat(board): a tile can say it is a task and when it is due`

---

### Task 2: Pickup never starts a task

**Files:**
- Modify: `kandalf/pickup.py` (`tick` around the `held` list; `startup_report`)
- Test: `test_pickup.py`
- Modify: `README.md` (Pickup paragraph; Tile conventions rows `Task`), `CHANGELOG.md`

**Interfaces:**
- Consumes: `tiles.is_task`, `family_text(by_key, key)`.

- [ ] **Step 1: Write the failing tests in `test_pickup.py`, using the file's existing tick fixtures**

- `test_a_task_in_flight_is_never_picked_up`: a tile with `  Task` lands in In flight → no job queued after two ticks; the log says `PLN-01 is in flight but is a task: left alone`.
- `test_a_sub_story_of_a_task_is_never_picked_up`: master with `  Task`, sub-story in In flight → no job.
- `test_a_queued_story_that_becomes_a_task_gives_up_its_place`: queued job, then the tile gains `  Task` → the job leaves the queue and is never started.
- `test_a_story_at_work_that_becomes_a_task_carries_on`: a `started` job, tile gains `  Task` → job state unchanged.
- `test_the_startup_list_says_a_task_has_no_session`: `startup_report` line ends `no session: it is a task`.

- [ ] **Step 2: Run** `python3 -m unittest test_pickup` **; expect those five to FAIL.**

- [ ] **Step 3: Implement**

In `tick`, a key is held when `reader.opted_out(family_text(...)) or reader.is_task(family_text(...))`; keep the two reasons apart for the log line. A waiting job whose tile is a task is unqueued the way blocked ones are (`ledger.unqueue`), regardless of `live`. In `startup_report`, the task reason comes before `No pickup`.

- [ ] **Step 4: Run** `test_pickup` **, then the full Python suite; expect PASS.**

- [ ] **Step 5: Docs.** Tile conventions row: `` `Task` (own line) `` — "A to-do that isn't code: never given to an agent, and its card and dialog drop the code parts (session, Split, Draft options, Model, Base, Repos, the unmerged outline). A sub-story of a task is a task. The dialog's **Not for an agent (task)** box writes it." Pickup paragraph: "Tiles that are tasks are never picked up either." CHANGELOG line.

- [ ] **Step 6: Commit** `feat(pickup): a task is never picked up`

---

### Task 3: No agent is asked about a task

**Files:**
- Modify: `kandalf/serve.py` (`draft_request`, `combine_suggestion`), `kandalf/split.py` (`refusal`), `kandalf/organize.py` (`stories`), `kandalf/tiles.py` (`combine`)
- Test: `test_drafts.py`, `test_split.py`, `test_organize.py`, `test_combine_title.py`, `test_combine.py`

**Interfaces:**
- Consumes: `Snapshot.is_task`, `tiles.due`, `tiles.DUE_RE`.

- [ ] **Step 1: Write the failing tests**

- `test_drafts.py`: `test_a_task_in_a_decision_column_is_not_drafted` → `draft_request` returns `409` with `"is a task"` in the error, and no draft is recorded.
- `test_split.py`: `test_a_task_cannot_be_split` → `refusal` is `"PLN-01 is a task; a task isn't given to an agent."`.
- `test_organize.py`: `test_tasks_are_not_sorted_into_domains` → `stories` leaves out a task and a sub-story's master that is a task.
- `test_combine_title.py`: `test_no_title_is_asked_for_when_a_task_is_combined` → `(200, {"title": None, "why": "PLN-02 is a task, which isn't given to an agent."})` and the agent's one-shot is never called (patch it to fail the test if called).
- `test_combine.py`: `test_the_survivor_keeps_its_due_date` and `test_the_survivor_without_a_due_date_takes_the_earliest` → `tiles.combine` with survivor `Due: 2026-12-20`, others `2026-12-10`, `2026-12-15` keeps `2026-12-20`; with no survivor date, the result has one `  Due: 2026-12-10` line; the others' `Due:` lines appear nowhere else in the result.

- [ ] **Step 2: Run those five files; expect FAIL.**

- [ ] **Step 3: Implement.** Each check reads the family through a `Snapshot` (`Snapshot.read(store)`), so a sub-story of a task counts. In `tiles.combine`, strip `DUE_RE` lines from the others' text before it is folded in, and add the earliest only when the survivor has none, placed where `Model:` would go.

- [ ] **Step 4: Run the full Python suite; expect PASS. Commit** `feat(board): no agent is asked about a task`

---

### Task 4: The server reminds about due tiles

**Files:**
- Create: `kandalf/remind.py`
- Modify: `kandalf/serve.py` (a `watch_reminders_turn` in `watch_pickups`' loop, in its own `try` like the drafts' turn, before the pickup-off return path matters: it runs whatever `store.pickup` is)
- Test: `test_remind.py` (new), one test in `test_settings.py`'s `Watch` class
- Modify: `README.md` (Tile conventions `Due:` row; a **Reminders** bullet under "The board without an agent"), `CHANGELOG.md`

**Interfaces:**
- Produces:
  - `REMIND_AT = datetime.time(9, 0)`; `STATE = "board-reminders.json"`; `state_path(store) -> Path` (in the store's `.git` as `jobs.state_path` does, else a dotfile).
  - `due_now(snap, today: date) -> list[dict]`: open tiles on the Build and Plan boards (not `done`) whose `due` is on or before today: `{"id": key or title, "key", "title", "due"}`, Build board first, by due date.
  - `message(store_name: str, items: list, today: date) -> tuple[str, str]`: `("kandalf · DinkedIn", "2 due: PLN-140 File for the LLC; PLN-141 Renew the domain (overdue, Dec 1)")`.
  - `notify(title: str, body: str) -> bool`: macOS `osascript -e 'display notification "<body>" with title "<title>"'` (backslash and double quote escaped); Linux `notify-send <title> <body>` when `shutil.which` finds it; else `False`. Never raises.
  - `turn(store, ctx: dict, now: datetime, notify=notify, log=pickup.log) -> list`: returns the items reminded (empty when none). Looks at most once a minute (`ctx["r_last"]`); does nothing before `REMIND_AT`; keeps `{id: "YYYY-MM-DD"}` of the last day each id was reminded, dropping ids that are no longer due; logs every reminder on the console, sent or not.

- [ ] **Step 1: Write `test_remind.py`** (temp store, a fake `notify` that records calls, explicit `now`):
- `test_nothing_is_reminded_before_nine` (08:59 → no call).
- `test_a_tile_due_today_is_reminded_once_at_nine` (09:00 → one call; 09:05 → none).
- `test_tiles_due_the_same_day_go_out_as_one_notification` (two due → one call, both keys in body).
- `test_an_overdue_tile_is_reminded_again_the_next_day` (due yesterday, reminded yesterday → one call today, body says `overdue`).
- `test_a_tile_in_done_or_archived_is_not_reminded`.
- `test_a_restart_the_same_day_does_not_remind_again` (fresh `ctx`, same state file → no call).
- `test_a_tile_without_a_key_is_reminded_by_its_title`.
- `test_reminders_come_with_pickup_off` (`"pickup": false`, no app).
- `test_the_message_names_the_store`: `message("DinkedIn", …)[0] == "kandalf · DinkedIn"`.
- `test_a_notifier_that_is_missing_is_logged_not_raised` (`notify` returns False → the log has the reminder).

And in `test_settings.py` `Watch`: `test_the_watch_reminds_with_pickup_off` (patch `remind.turn`, one watch turn with pickup off → called once).

- [ ] **Step 2: Run** `python3 -m unittest test_remind test_settings` **; expect FAIL (no module).**

- [ ] **Step 3: Implement `remind.py` and `watch_reminders_turn(store, ctx)` (calls `remind.turn(store, ctx, datetime.now())`).**

- [ ] **Step 4: Run the full Python suite; expect PASS.**

- [ ] **Step 5: Docs.** Tile conventions row: `` `Due: 2026-12-15` (own line) `` — "When the tile is due. Its face shows the date, amber from three days before and red once it has passed, and the Sort menu can sort by it. While `kandalf serve` runs, a desktop notification reminds you at 09:00 on the day, and once a day after while the tile is still open (not in Done or archived). Not inherited by sub-stories." README's Requirements list: `notify-send` on Linux for reminders (optional). CHANGELOG line.

- [ ] **Step 6: Commit** `feat(board): the server reminds about tiles that are due`

---

### Task 5: A task's card, the due chip and the sort

**Files:**
- Modify: `kandalf/board.html` (`renderCard`, `SORTS` and the `#colSort` options, `splitOffered`, the Draft options start in the decision block, the Combine dialog's title ask), theme CSS beside `.est`
- Test: `test_page.js`

**Interfaces:**
- Consumes: `taskOf`, `dueOf`, `isTask`.
- Produces: `DUE_SOON_DAYS = 3`; `dueLook(date: string, today: string, done: boolean) -> {cls: "" | "due" | "due-soon" | "overdue", text: string}`; `taskTag(isTask) -> string`.

- [ ] **Step 1: Write the failing page tests**

- `dueLook`: `("2026-12-15","2026-12-05",false)` → `{cls:"due", text:"due Dec 15"}`; `("2026-12-08","2026-12-05",false)` → `due-soon`; `("2026-12-05","2026-12-05",false)` → `{cls:"due-soon", text:"due today"}`; `("2026-12-01","2026-12-05",false)` → `{cls:"overdue", text:"overdue · Dec 1"}`; any date with `done` true → `cls:""`.
- `SORTS.due` (export it as `dueSortKey`): no date sorts after any date; earlier before later.
- `splitOffered` is false for a task and for a sub-story of a task.
- A rendered task card (through the existing `renderCard` test helpers, or the `cardLook`/`pickupHintShows` functions they use) has no unmerged outline, no pickup hint, and a `task` tag.

- [ ] **Step 2: Run** `node --test test_page.js` **; expect FAIL.**

- [ ] **Step 3: Implement.** On a task with no live job, `renderCard` skips the session block, the reply box, the Status/Continue/Pause/Merge buttons, the `unmerged` class and the pickup hint; with a live job it renders as today (Spec: "Becoming a task while something runs"). The decision block hides **Draft options** for a task but keeps Answer and Decide. The Combine dialog doesn't fetch `/api/combine/title` when any key is a task. Sort option: `<option value="due">Due date, soonest first</option>`. `today` is the browser's local date.

- [ ] **Step 4: Run** `node --test test_page.js` **; expect PASS. Commit** `feat(board): a task's card drops the code parts, and a due date shows`

---

### Task 6: The tile dialog's task box and Due field

**Files:**
- Modify: `kandalf/board.html` (`#cardForm` markup, `openCard`, a `syncTask`/`syncDue` pair beside `syncModel`, `withModel`'s placement rule)
- Test: `test_page.js`
- Modify: `CHANGELOG.md`

**Interfaces:**
- Produces: `withTask(md, on: boolean) -> string`, `withDue(md, date: string | "") -> string` (both place the line where `withModel` would; an empty date removes the line); `taskBoxState(key, jobs, drafts, split, merges) -> {disabled: boolean, why: string}`.

- [ ] **Step 1: Write the failing tests**

- `withTask(md, true)` adds one `  Task` line before the first sub-task; `withTask(…, false)` removes it; twice on is one line.
- `withDue(md, "2026-12-15")` adds `  Due: 2026-12-15`; a second call replaces it; `""` removes it.
- `taskBoxState` is disabled with a reason for a key with a started job, a waiting job, a draft, a split run, or a master whose merge run or sub-story's job is live; enabled otherwise.

- [ ] **Step 2: Run; expect FAIL.**

- [ ] **Step 3: Implement.** The dialog gets a **Not for an agent (task)** checkbox (title: the `why` when disabled) and a **Due** `<input type="date">`, both hidden on the archive log. Ticking the box hides Model, Base, Repos and Full suite on merge, and Split; unticking shows them again. Both fields write through `withTask`/`withDue` into `#cardText`, as the Model dropdown does.

- [ ] **Step 4: Run both suites in full; expect PASS. CHANGELOG line. Commit** `feat(board): the tile dialog marks a task and sets a due date`

---

## After the last task

- [ ] Full gate (`memwait.sh` first): both suites, every tier.
- [ ] `kandalf check build.md` on a temp store with a task and a due tile round-trips.
- [ ] Whole-branch review by a fresh Opus reviewer against the spec.
