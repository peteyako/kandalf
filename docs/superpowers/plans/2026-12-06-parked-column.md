# Parked Column Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Parked column on the Build board where a finished story waits unmerged, with its branch kept rebased on its trunk by the server, and its review steps (Squash, Merge, Push) still on its card.

**Architecture:** A new column kind read by both readers (`PARKED_COL_RE` in `tiles.py` and `board.html`). The ledger marks a job `parked` instead of ending it when its tile is in that column; `pickup.tick` is told the parked tiles beside the in-flight ones. A new module, `kandalf/parked.py`, does the rebase with plain git in the story's worktree, remembers the outcome per story and repo in the ledger's state under `"parked"`, and is driven by a turn of the server's watch loop (the timer) and by `/api/pickup` (the buttons). The page reads that state from `/api/pickup` and draws the parked card.

**Tech Stack:** Python 3.10+ standard library only; one self-contained `kandalf/board.html`; `unittest`, `node --test`.

**Spec:** `docs/superpowers/specs/2026-12-06-parked-column-design.md`

## Global Constraints

- Python 3.10+, standard library only; no new dependencies. `kandalf/marked.min.js` is never edited.
- A rule written in both `tiles.py` and `board.html` names its twin in a comment ("same in board.html (PARKED_COL_RE there)") and gets cases in `tile_cases.json` or `view_cases.json`, not a test on one side only.
- A page function the tests need goes between `function parse(` and `// A plan doc (anything` in `board.html`, and into the returned object at the top of `test_page.js`.
- `parked.py` is the only module that runs `git rebase`. It never fetches, pulls or pushes, and never runs an agent CLI.
- The timer only runs git. A session starts on a parked story only from `pickup.reply` (a message, a review step, Resolve).
- A rebase never runs while the story's session is at work or pausing, in a worktree with uncommitted changes, or outside the story's own worktree. It never leaves a rebase in progress, and never touches one it didn't start.
- A rebase writes nothing to `build.md` and commits nothing to the store.
- `"parkedRebase"`: minutes between looks, default `10`, `0` turns the timer off.
- Column precedence when a name matches more than one kind: pickup, then done, then parked. Parked columns count only on the Build board.
- Tests never touch a real store or repo: temp dirs only. Tests that commit set a git user name and email in the temp repo.
- Before each test run or agent dispatch: `sh ~/.claude/bin/memwait.sh`.
- Commit subjects `feat(board): … `, `feat(pickup): …`, `docs: …`, lower case after the colon; a CHANGELOG line under `## Unreleased` for each user-visible change.
- Gate: `python3 -m unittest discover -p "test_*.py"` and `node --test test_page.js`.

## Review Focus

1. **The server is stopped half way through a rebase.** Expect: at the next start the worktree is taken out of the rebase and the branch is at the commit it was at; nothing is lost. (Task 5: `test_a_rebase_the_server_left_half_way_is_aborted_at_the_start`.)
2. **A parked worktree with a file the person is editing, or a new untracked file.** Expect: no rebase, the card says `not rebased: uncommitted changes`, and the other parked stories are still rebased. (Task 4 and Task 5.)
3. **The trunk branch or the worktree folder is gone** (renamed, deleted by hand). Expect: skipped with the reason, no exception, the look goes on to the next story. (Task 4 and Task 5.)
4. **A rebase that can't run without asking** (a hook that fails, signing that prompts). Expect: it fails or times out, is aborted, the branch is where it was, and the card says it wasn't rebased. (Task 4: `test_a_rebase_a_hook_refuses_leaves_the_branch_as_it_was`.)
5. **A column whose name is two kinds at once** (`Parked, done`, `Holding (in progress)`), **a parked name on the Plan board, and an old ledger with no `parked` in it.** Expect: pickup, then done, then parked; an ordinary column on the Plan board; the old ledger loads and nothing is parked. (Task 1 cases; Task 2: `test_a_ledger_from_before_parking_loads`.)

---

### Task 1: The parked column, read the same by both readers

**Files:**
- Modify: `kandalf/tiles.py` (beside `DONE_COL_RE`, `is_decision_column`, `Snapshot.in_flight`)
- Modify: `kandalf/board.html` (beside `DONE_COL_RE`, `isDoneCol`)
- Modify: `tile_cases.json` (`columns`), `test_tiles.py`, `test_page.js`

**Interfaces:**
- Produces (Python): `tiles.PARKED_COL_RE`; `tiles.is_parked_column(store, name: str) -> bool` (matches `PARKED_COL_RE`, and is neither a pickup column nor a Done column); `Snapshot.parked() -> list` of `{"key", "title", "text", "parent"}`, the keyed tiles in the Build board's parked columns, board order.
- Produces (page): `PARKED_COL_RE`, `isParkedCol(name) -> boolean` (same precedence, using `isPickupColumn` and `isDoneCol`).

`PARKED_COL_RE = r"^(?!.*\bnot\b).*\b(?:parked|parking|on[\s_-]*hold|holding|held|shelved)\b"`, case-insensitive.

- [ ] **Step 1: Add cases to `tile_cases.json` `columns`**, each with a `parked` value: `Parked`→true, `On hold`→true, `on-hold`→true, `Holding area`→true, `Shelved`→true, `Not parked`→false, `Parked, done`→false (and `done` true), `Holding (in progress)`→false (and `inFlight` true), `In flight`→false, `Done`→false, `To do`→false, and `Parked` with `"pickupColumn": "Parked"`→false (and `pickup` true).

- [ ] **Step 2: Read the new field in both suites.** In `test_tiles.py`'s column test add `if "parked" in case: assertEqual(tiles.is_parked_column(self.store, case["name"]), case["parked"])`; in `test_page.js` add `if ("parked" in c) assert.equal(page.isParkedCol(c.name), c.parked, c.name)` and export `isParkedCol`. Add `test_the_parked_tiles_are_the_keyed_ones_in_the_build_boards_parked_columns` to `test_tiles.py`: a Snapshot whose `build.md` has `## In flight` (PLN-01), `## Parked` (PLN-02, an unkeyed tile, PLN-03 `Part of PLN-01.`) and whose `plan.md` has `## Parked` (PLN-04); `[t["key"] for t in snap.parked()] == ["PLN-02", "PLN-03"]`, PLN-03's `parent == "PLN-01"`, and `[t["key"] for t in snap.in_flight()] == ["PLN-01"]`.

- [ ] **Step 3: Run; expect failures.** `python3 -m unittest test_tiles` and `node --test test_page.js`. Expected: FAIL (`is_parked_column` / `isParkedCol` not defined).

- [ ] **Step 4: Implement** the regex, `is_parked_column`, `Snapshot.parked` and the page twins, each comment naming its twin. Add `is_parked_column` to the module docstring's list of column rules.

- [ ] **Step 5: Run both suites; expect PASS. Commit** `feat(board): a parked column, read by the server and the page`.

---

### Task 2: A parked job in the ledger, and what its card may do

**Files:**
- Modify: `kandalf/jobs.py` (the transitions, `view`, the module docstring's list of transitions)
- Modify: `kandalf/board.html` (`jobView`)
- Modify: `view_cases.json` (`views`), `test_jobs.py`

**Interfaces:**
- Produces: `jobs.park(job: dict) -> str | None` sets `job["parked"] = True` on a job whose state is in `("started", "idle", "lost", "paused")` (ValueError otherwise, as the other transitions raise); returns the console line `"PLN-74 is parked"` the first time, None when already parked. `jobs.unpark(job: dict) -> str | None` removes the mark. `jobs.revive(job: dict) -> str | None` turns an `ended` job that has an `id` into `state "lost"` with `parked True` (ValueError on any other state). The state file may carry `"parked": {}` (Task 5 fills it); `_loaded` defaults it to `{}`.
- Produces: `view(job)` for a job with `parked`: `reply` when the state is `idle`, `lost` or `paused`, or `started` and not pausing; never `pause`, `continue`, `queue`, `startnow`; `close` on the same rule as today (`ready` and `empty`, not `started`). Labels unchanged.

- [ ] **Step 1: Add rows to `view_cases.json` `views`:**
  `{"state": "idle", "parked": true}` → label `idle`, actions `["reply"]`;
  `{"state": "lost", "parked": true}` → `gone`, `["reply"]`;
  `{"state": "paused", "parked": true}` → `paused`, `["reply"]`;
  `{"state": "started", "parked": true}` → `working`, `["reply"]`;
  `{"state": "started", "parked": true, "pausing": true}` → `pausing`, `[]`;
  `{"state": "idle", "parked": true, "ready": "ok", "empty": true}` → `idle`, `["reply", "close"]`.

- [ ] **Step 2: Add to `test_jobs.py`:** `test_parking_marks_a_job_and_unparking_takes_the_mark_off`; `test_a_queued_job_cannot_be_parked` (ValueError for `waiting`, `failed`, `ended`); `test_an_ended_job_with_a_session_is_revived_as_gone_and_parked`; `test_a_job_that_never_had_a_session_is_not_revived` (ValueError); `test_a_ledger_from_before_parking_loads` (a state file written without `"parked"` and jobs without the mark: `Ledger.read()["parked"] == {}` and `view` of each job is what it was).

- [ ] **Step 3: Run `python3 -m unittest test_jobs` and `node --test test_page.js`; expect FAIL.**

- [ ] **Step 4: Implement** `park`, `unpark`, `revive`, the `view` branch and `jobView`'s twin branch.

- [ ] **Step 5: Run; expect PASS. Commit** `feat(pickup): the ledger keeps a parked story's job`.

---

### Task 3: Pickup keeps a parked story and lets it be merged

**Files:**
- Modify: `kandalf/pickup.py` (`tick`, `reply`, `CLOSES`, `_advance_merges`/`merge_finished` only if a test below needs it)
- Modify: `kandalf/jobs.py` (`merge_offers`, only for the "parked" reason)
- Modify: `kandalf/serve.py` (`watch_turn` passes the parked tiles)
- Test: `test_pickup.py`, `test_jobs.py`

**Interfaces:**
- Consumes: `Snapshot.parked()` (Task 1); `jobs.park`, `jobs.unpark`, `jobs.revive` (Task 2).
- Produces: `pickup.tick(store, tiles, *, parked=(), sessions=SESSIONS, snap=None)`; `parked` is `Snapshot.parked()`'s list. `serve.watch_turn` calls `pickup.tick(store, snap.in_flight(), parked=snap.parked(), sessions=SESSIONS, snap=snap)`.

Rules for `tick`, for each tracked or paused job whose key is in `parked` (and not in `tiles`):
- Not yet marked, and `ledger.pauses_on_leaving(job, seen, False, now)`: `_pause(store, job, sessions, now, "its tile was parked")`, as leaving In flight does. Once it is paused it is marked.
- Otherwise `ledger.park(job)`, and `ledger.saw` is given `in_flight=True` for it, so an idle or gone session stays `idle` or `lost` and is never `ended`. A parked job at work (it was replied to) is not paused.
- A parked tile with no job in `KEPT` whose text has a session line that names a branch and worktree (`tile_cuts` is not None): the latest job on that key with an `id` is `ledger.revive`d; with none, a job is appended in state `lost`, `parked True`, with `key`, `title`, `id` (the session line's), `branch`, `worktree` and `repos` (`[{"name", "worktree", "trunk"}]`, `trunk` from `story_trunk(store, repo, None, text)`), the fields `ledger.begin` and `prepare_all` write.
- A job marked parked whose key is in `tiles` again: `ledger.unpark(job)`; no new job is queued for it (`ledger.queue` already refuses a kept one), and a paused one is requeued as a paused tile coming back is today.
- A job marked parked whose key is in neither: unparked and treated as today (ended once it is seen stopped).
- A parked job never counts as `live` for `store.parallel` or a master's limit, and a parked tile is never queued, adopted or started.

`reply`: a job with `parked` in state `paused` is not refused: a new session takes over (`sessions.start(store, job, True, said)`), as for a conversation that won't resume. A parked `lost` job goes the way a `lost` one does today.

`CLOSES`: "leave the tile in In flight" becomes "leave the tile where it is".

`merge_offers`: a ready sub-story whose job is parked is listed under `skipped` with `why "parked"`, not under `ready`.

- [ ] **Step 1: Write the failing tests in `test_pickup.py`** (with the fake `Sessions` the file already uses):
  - `test_an_idle_story_that_is_parked_keeps_its_job` (state stays `idle`, `parked` True, nothing stopped or started)
  - `test_a_session_at_work_whose_tile_is_parked_is_paused` (then, once seen stopped, `paused` and `parked`)
  - `test_a_queued_story_that_is_parked_gives_up_its_place`
  - `test_a_parked_story_is_never_picked_up` (a keyed tile with no session line in Parked: no job after two ticks; with `No pickup` taken off: still none)
  - `test_a_parked_story_at_work_holds_no_slot` (`parallel` 1, a parked job `started`, a tile lands in In flight: it starts)
  - `test_a_parked_story_moved_back_in_flight_is_not_picked_up_again` (idle and ready: no new job, the mark gone)
  - `test_a_paused_parked_story_moved_back_in_flight_is_taken_over`
  - `test_a_tile_parked_after_its_job_ended_gets_it_back_as_gone`
  - `test_a_tile_parked_with_only_a_session_line_gets_a_job` (no job in the ledger: one appended, `lost`, `parked`, with the line's id, branch and worktree)
  - `test_a_reply_to_a_parked_story_is_not_paused_for_being_out_of_in_flight` (reply, then a tick with the session busy: still `started`)
  - `test_a_merge_reply_to_a_paused_parked_story_is_taken_over_by_a_new_session` (`reply(..., actions=["merge"])` returns None; `start` was called with `again=True`)
  - `test_a_parked_story_whose_tile_reaches_done_is_ended`
  - `test_a_closing_reply_says_to_leave_the_tile_where_it_is`
  and in `test_jobs.py`: `test_a_parked_sub_story_is_left_out_of_its_masters_merge_with_the_reason`.

- [ ] **Step 2: Run `python3 -m unittest test_pickup test_jobs`; expect FAIL.**

- [ ] **Step 3: Implement** the rules above; update `tick`'s and `reply`'s docstrings.

- [ ] **Step 4: Run the whole Python suite; expect PASS. Commit** `feat(pickup): a parked story keeps its session and can be merged from where it is`.

---

### Task 4: One rebase of one worktree

**Files:**
- Create: `kandalf/parked.py`
- Create: `test_parked.py`

**Interfaces:**
- Produces: `parked.REBASE_TIMEOUT = 120` (seconds).
- Produces: `parked.rebase_cut(worktree: Path, branch: str, trunk: str, *, busy: bool = False, started=None, timeout: float = REBASE_TIMEOUT) -> dict`:
  `{"result": "current" | "rebased" | "conflicts" | "failed" | "skipped", "why": str | None, "files": [str], "behind": int, "trunk": sha | None, "tip": sha | None}`.
  `trunk` and `tip` are the trunk's and the branch's commits after the call; `behind` is the trunk commits the branch lacks after it. `started`, when given, is called with the branch's tip just before `git rebase` runs (Task 5 uses it to note a rebase under way).
- Produces: `parked.abort(worktree: Path) -> bool`: `git rebase --abort` there; True when no rebase is in progress afterwards.

The steps, in order (spec, "The rebase"):
1. `skipped`, with `why` exactly one of: `its session is at work` (`busy`), `its worktree isn't there`, `its worktree is on another branch`, `uncommitted changes` (`git status --porcelain` says anything), `a rebase or merge is already under way there` (any of `rebase-merge`, `rebase-apply`, `MERGE_HEAD`, `CHERRY_PICK_HEAD` under `git rev-parse --git-path`), `the repo has no <trunk> branch`. `behind` is still counted when it can be.
2. `current` when `git merge-base --is-ancestor <trunk> HEAD` succeeds.
3. `git rebase <trunk>` with `GIT_EDITOR=true`, `GIT_SEQUENCE_EDITOR=true`, `GIT_TERMINAL_PROMPT=0`, stdin from `/dev/null`, and the timeout. Success: `rebased`.
4. Any failure or timeout: read the unmerged paths (`git diff --name-only --diff-filter=U`) first, then `abort`. `conflicts` when there were unmerged paths (in `files`), else `failed` with git's last error line as `why` (`it took too long` for a timeout). If the branch is not at the commit it was at before, `why` says so and names both commits.

- [ ] **Step 1: Write `test_parked.py`** with a helper that builds a temp repo (`main` with a commit, a branch `pln-01-x` in a worktree beside it, git user set):
  - `test_a_branch_on_the_trunks_tip_is_current`
  - `test_a_branch_behind_the_trunk_is_rebased_onto_it` (result `rebased`, `behind == 0`, the story's commit still there, `merge-base --is-ancestor main HEAD` true)
  - `test_a_conflict_is_aborted_and_the_branch_is_as_it_was` (`conflicts`, `files == ["a.txt"]`, the tip unchanged, no rebase in progress, `git status --porcelain` empty)
  - `test_a_worktree_with_an_edited_file_is_not_rebased` and `test_a_worktree_with_an_untracked_file_is_not_rebased` (`skipped`, `uncommitted changes`, `behind == 1`)
  - `test_a_worktree_on_another_branch_is_not_rebased`
  - `test_a_worktree_that_is_gone_is_not_rebased`
  - `test_a_repo_without_the_trunk_branch_is_not_rebased`
  - `test_a_story_whose_session_is_at_work_is_not_rebased`
  - `test_a_rebase_someone_else_left_half_way_is_not_touched` (start a conflicting rebase by hand first: `skipped`, and the rebase is still in progress afterwards)
  - `test_a_rebase_a_hook_refuses_leaves_the_branch_as_it_was` (a `pre-rebase` hook that exits 1: `failed`, tip unchanged)
  - `test_a_commit_already_in_the_trunk_is_dropped_by_the_rebase` (the story's commit cherry-picked onto main, then main moved: `rebased`, zero commits ahead)
  - `test_started_is_told_the_tip_before_the_rebase_runs`

- [ ] **Step 2: Run `python3 -m unittest test_parked`; expect FAIL (no module).**

- [ ] **Step 3: Implement `parked.py`** with its own `_git(path, *args, timeout=None, env=None)` (the one place the environment above is set) and the two functions. Module docstring: what a parked story is and that this module is the only one that runs `git rebase`.

- [ ] **Step 4: Run; expect PASS. Commit** `feat(pickup): rebase a parked story's branch onto its trunk, or leave it as it was`.

---

### Task 5: The look, its memory and the setting

**Files:**
- Modify: `kandalf/parked.py`, `kandalf/store.py` (the config docstring and `_read`), `kandalf/settings.py` (`parkedRebase` beside `commitDelay`, section "Git and commits", label "Rebase parked stories every (minutes, 0: only by button)")
- Test: `test_parked.py`, `test_settings.py`

**Interfaces:**
- Consumes: `rebase_cut`, `abort` (Task 4); `Snapshot.parked()`; `pickup.tile_cuts`, `pickup.story_trunk`, `pickup._cuts_of`; `jobs.Ledger`.
- Produces: `store.parked_rebase: int` (minutes; default 10; 0 or less is 0).
- Produces: `parked.stories(store, snap) -> list` of `{"key", "title", "cuts": [{"name", "worktree": Path, "branch", "trunk"}], "busy": bool}`: one per parked tile whose session line names its worktrees; a cut whose repo `board.json` no longer has is left out. `busy` is the latest job's state being `started` or its `pausing`.
- Produces: `parked.look(store, snap, *, force=(), log=pickup.log) -> dict`: rebases what is due and returns the ledger's `"parked"` as saved. `force`: keys to try whatever is remembered, or `True` for every one.
- Produces: the ledger's `state["parked"] = {KEY: {REPO: {"result", "why", "files", "behind", "trunk", "tip", "at": float, "rebased": float | None}}}`. `rebased` is when the server last rebased it since it was parked, kept across later looks. Keys no longer parked are dropped at each look.
- Produces: `state["rebasing"] = {"KEY/REPO": {"worktree": str, "tip": sha}}` while a rebase runs; `parked.recover(store, log=pickup.log) -> list` aborts each one left there (the server stopped mid-rebase) and clears it, returning what it said.
- Produces: `parked.due(store, last: float, now: float) -> bool`: `store.parked_rebase > 0 and now - last >= store.parked_rebase * 60`.

Rules for `look`:
- For each cut, read the trunk's and the branch's commits (`rev-parse`). When both equal what is remembered and the remembered result is `current`, `rebased`, `conflicts` or `failed`, and the key isn't forced: nothing is run. A remembered `skipped` is always tried again.
- Git runs outside the ledger's lock; each result is written in its own `Ledger.change()`. One cut at a time.
- `started` (Task 4) writes the `rebasing` entry; it is removed when `rebase_cut` returns.
- One repo's outcome never stops the next cut or the next story; an exception from one cut is logged and recorded as `failed`.
- Console lines through `log`: `PLN-74 rebased onto dev`, `PLN-74 conflicts with dev: a.txt, b.txt`, `PLN-74 not rebased: <why>`; nothing for `current`, and a skip or failure is said once until it changes.

- [ ] **Step 1: Write the failing tests in `test_parked.py`** (a temp store with an app repo, a `build.md` with a `## Parked` column and a tile whose session line names the worktree):
  - `test_a_look_rebases_a_parked_story_behind_its_trunk` (state: `result "rebased"`, `behind 0`, `rebased` set)
  - `test_a_look_does_nothing_when_neither_branch_moved` (patch `parked.rebase_cut` to count calls: 0 on the second look)
  - `test_a_conflict_is_not_tried_again_until_the_trunk_or_the_branch_moves` (0 calls on the second look; 1 after a new commit on main)
  - `test_a_forced_look_tries_a_remembered_conflict_again`
  - `test_a_skipped_story_is_tried_again_at_the_next_look`
  - `test_one_storys_conflict_does_not_stop_the_next_storys_rebase`
  - `test_a_story_in_two_repos_is_rebased_in_each` (one repo conflicts, the other is `rebased`)
  - `test_a_story_with_a_base_line_is_rebased_onto_that_branch`
  - `test_a_story_no_longer_parked_is_forgotten`
  - `test_a_parked_tile_with_no_session_line_is_left_alone`
  - `test_rebased_is_kept_once_the_branch_is_current_again`
  - `test_a_rebase_the_server_left_half_way_is_aborted_at_the_start` (start a conflicting rebase by hand, write the `rebasing` entry for it, `recover`: no rebase in progress, tip as recorded, entry gone)
  - `test_a_look_writes_nothing_to_the_store` (`build.md` bytes and `git status --porcelain` of the store unchanged)
  - `test_the_timer_is_due_after_the_stores_minutes_and_never_at_zero`
  and in `test_settings.py`: `test_parked_rebase_defaults_to_ten_and_takes_zero`.

- [ ] **Step 2: Run `python3 -m unittest test_parked test_settings`; expect FAIL.**

- [ ] **Step 3: Implement.** Add `"parkedRebase": 10` to `store.py`'s config docstring and to `settings.py`'s values and defaults.

- [ ] **Step 4: Run the whole Python suite; expect PASS. Commit** `feat(pickup): look at the parked stories and rebase the ones behind their trunk`.

---

### Task 6: The server's timer, the buttons' routes, Resolve and the merge reply

**Files:**
- Modify: `kandalf/serve.py` (`watch_pickups`, a new `watch_parked_turn`, `/api/pickup`), `kandalf/pickup.py` (`summary`, `reply_text`, a new `resolve`)
- Test: `test_pickup.py`, `test_parked.py`

**Interfaces:**
- Consumes: `parked.look`, `parked.recover`, `parked.due` (Task 5); `pickup.reply`.
- Produces: `serve.PARKED_ASKED: threading.Event` and `serve.PARKED_FORCE: set` (keys, or `True` added for all), guarded as `DRAFTS_ASKED` is; `watch_parked_turn(store, ctx)`: nothing when pickup is off or can't run (`pickup.why_off`); calls `parked.recover` once at the first turn; runs `parked.look` when asked (with the forced keys) or when `parked.due`; a failure is logged once until it changes, like `watch_reminders_turn`.
- Produces: `/api/pickup` bodies `{key, rebase: true}`, `{rebaseAll: true}` (set the force and the event, return `pickup_reply` at once with `"rebasing": [keys]`), and `{key, resolve: true}` (409 with the reason when `pickup.resolve` gives one). All three answer 409 with `why_off`'s sentence when pickup is off.
- Produces: `pickup.summary(...)["parked"]`: the ledger's `"parked"` as it is (`{KEY: {REPO: {...}}}`); each parked job already carries `"parked": true`.
- Produces: `pickup.resolve(store, key, *, sessions=SESSIONS, snap=None)`: None when sent, else why not. It is `reply(store, key, text)` with: `"Rebase the branch onto <trunk> and resolve the conflicts (<files>). Run the tests for what <KEY> changes, bring the tile's Ready for review line up to date, and stop: do not merge or push."`, naming each repo when the story has several. Refused (`"<KEY> isn't parked"`) for a job without the mark.
- Produces: `reply_text` adds, when `merge` is among the actions and the ledger's `"parked"` has a `rebased` time for the story: `"The board rebased this branch onto <trunk> while it was parked, after its gates ran: run the tests for what <KEY> changes before you fast-forward <trunk>."`

- [ ] **Step 1: Write the failing tests:**
  - `test_pickup.py`: `test_the_summary_carries_where_each_parked_branch_stands`; `test_resolve_sends_the_parked_storys_session_in_to_rebase` (the text names the trunk and the files, and says not to merge or push); `test_resolve_is_refused_for_a_story_that_isnt_parked`; `test_a_merge_after_the_board_rebased_asks_for_the_storys_tests_first`; `test_a_merge_with_no_rebase_since_parking_says_nothing_of_it`.
  - `test_parked.py`: `test_the_parked_turn_does_nothing_with_pickup_off`; `test_the_parked_turn_looks_when_asked_and_only_at_the_forced_stories`; `test_the_parked_turn_looks_when_the_timer_is_due_and_not_before`; `test_the_parked_turn_recovers_once_at_the_start` (patch `parked.look`/`parked.recover` and call `serve.watch_parked_turn` with a ctx and a patched clock, as `test_remind.py` does for its turn).

- [ ] **Step 2: Run `python3 -m unittest test_pickup test_parked`; expect FAIL.**

- [ ] **Step 3: Implement**; add `watch_parked_turn` to `watch_pickups`' loop and docstring.

- [ ] **Step 4: Run the whole Python suite; expect PASS. Commit** `feat(pickup): the server rebases parked stories on a timer and when asked`.

---

### Task 7: The parked card

**Files:**
- Modify: `kandalf/board.html`, `test_page.js`

**Interfaces:**
- Consumes: `isParkedCol` (Task 1); `jobView` for a parked job (Task 2); `pickups.parked` and the three `/api/pickup` bodies (Task 6).
- Produces (page, inside the tested span, exported): `parkedLine(repo, s, trunk, now) -> string` (plain text, `repo` null for a one-repo story) and `withParkedColumn(board, key) -> board` (the parsed board with the tile at the top of the first parked column, the column made directly before the first Done column, or last, when there is none).

`parkedLine` (spec, "What the card shows"), `s` being one repo's entry of `pickups.parked[key]`:
- `current`, never rebased: `on the tip of dev`
- `current` or `rebased`, with `rebased`: `on the tip of dev, rebased Dec 6 14:02`
- `conflicts`: `conflicts with dev: kandalf/pickup.py, README.md`
- `failed`: `not rebased: <why>`
- `skipped`: `not rebased: <why>`, with `3 behind dev · ` in front when `behind > 0`
- no entry yet: `` (nothing)
- with a repo name: `api: ` in front.

The card:
- In a parked column `job` is `pickupFor(key)` as in a pickup column, so the session block, Status, Copy attach and the message box (with the review boxes when ready, or Close) show. `sessionHTML`'s paused-and-away note reads, in a parked column, `⏸ Paused: its handoff is on the tile. Move it back to In flight to carry on, or merge it from here.` and the message box shows under it.
- Under the session line: one `parkedLine` per repo, a **Rebase** button (`data-act="rebase"`), and **Resolve** (`data-act="resolve"`) on a repo line that says conflicts. Both are disabled while the story's job is `started`.
- The column's header has **Rebase all** (`data-act="rebase-all"`) when the column has a tile with a session line, placed as Done's **Clear** is.
- **Park** (`data-act="park"`) on the card of a keyed story in a pickup column whose tile has a `Ready for review` line and a session line, beside its review boxes: saves `withParkedColumn(board, key)` through the save a drag makes.
- With `pickups.enabled` false: no lines, no Rebase, Resolve, Rebase all or Park.

- [ ] **Step 1: Write the failing tests in `test_page.js`:** one `parkedLine` test per line above (with a fixed `now`); `withParkedColumn` makes `Parked` before `Done` when there is none; uses an existing `On hold` column; puts the tile at its top; leaves a board with no Done column with `Parked` last; the result round-trips through the page's serializer (as the existing move tests check).

- [ ] **Step 2: Run `node --test test_page.js`; expect FAIL.**

- [ ] **Step 3: Implement** the functions, the card parts, the three click handlers (posting through `postPickup`, flashing the 409's error) and the styles for both themes' rule sets (`:root[data-theme="classic"]` and `:root:not([data-theme="classic"])`), following `.session-rest` for the lines.

- [ ] **Step 4: Run `node --test test_page.js`; expect PASS. Then check it in a browser** against a throwaway store (`kandalf init` in a temp dir with a temp app repo; never a real store): park a ready story with the button, see the line change after a commit on the trunk and **Rebase**, see a conflict's line and **Resolve**, tick **Merge** from the parked card. Note what was checked in the commit body.

- [ ] **Step 5: Commit** `feat(board): a parked story's card says where its branch stands and can rebase it`.

---

### Task 8: Parked on the rest of the board

**Files:**
- Modify: `kandalf/board.html`, `test_page.js`

**Interfaces:**
- Consumes: `isParkedCol`.
- Produces (page): `buildState(c, sec)` returns `"parked"` for a keyed tile in a parked column (before the `ready` and job states, after `unmerged`); the stats strip's list gains `["parked", "⏸", "parked", "Finished or set aside, kept on their trunk until you merge them"]` beside `unmerged`; the map's `where` gains `"parked"`.

Rules:
- A card in a parked column has no ready outline (`cardLook` is given `forReview` false there) though its `✔ Ready for review` note still shows, and a `parked` look of its own (a muted outline; the builder's choice of token).
- A parked story is not counted as ready for review in the stats.
- On the map a parked story is drawn as parked, doesn't pulse as Next up, and stays when Hide done is on.

- [ ] **Step 1: Write the failing tests in `test_page.js`:** `buildState` is `parked` for a ready tile in `Parked` and `ready` for the same tile in `In flight`; the stats count one parked and none ready for that board; the map's state for it is `parked` and it isn't among the Next up keys (through the functions the existing map and stats tests call).

- [ ] **Step 2: Run; expect FAIL. Step 3: Implement. Step 4: Run; expect PASS,** and look at a board with a parked story in each theme.

- [ ] **Step 5: Commit** `feat(board): parked stories have their own look, count and place on the map`.

---

### Task 9: Docs

**Files:**
- Modify: `README.md`, `CHANGELOG.md`

- [ ] **Step 1: README.** A **Parked** part after "Review and merge" (what parking is, the Park button and the drag, that parking has the session write its handoff and then removes it so a merge or a message later is a new session taking over from the handoff, that Squash on a parked card counts only with Merge, the question a drop on Done asks, and that a merge from the board is tidied at once (worktree, branch, and the branch on the remote when the trunk is pushed), what the server does and when, the card's lines, Rebase, Rebase all, Resolve, that tests run at the merge, that the server never fetches or pushes so a pushed branch will differ from its remote); the tile conventions table (a row for the Parked column and the names that count); the config table (`parkedRebase`, default `10`); the settings sentence that lists what the ⚙ panel covers; Stats (`parked`); Safety (a bullet: rebases parked branches in their worktrees, never in your checkouts, never while a session works or with uncommitted changes); the module list under Development (`parked.py`); "Merge finished sub-stories" (a parked sub-story is left out).

- [ ] **Step 2: CHANGELOG.** Under `## Unreleased`: one line for the Parked column and its rebases, one for `parkedRebase`.

- [ ] **Step 3: Run the gate** (`python3 -m unittest discover -p "test_*.py"` and `node --test test_page.js`); expect PASS. **Commit** `docs: the parked column in the readme and changelog`.

---

### Task 10: Parking writes a handoff and removes the session

Added on the person's word after Tasks 1-7: "if you put it in park, then delete the claude session and write a handoff". It changes what Task 3 built. It runs before Tasks 8 and 9.

**Files:**
- Modify: `kandalf/pickup.py` (`tick`'s parked branch, `_pause`, a new `PARK` prompt), `kandalf/jobs.py` (only if a transition needs it), `kandalf/board.html` (`sessionHTML`), `test_pickup.py`, `test_jobs.py`, `test_page.js`

**Interfaces:**
- Consumes: `jobs.park`, `jobs.paused`, `jobs.pausing`, `jobs.saw`; `pickup._pause`; `Sessions.retire(sid) -> bool` (stops a session and takes it off the agent's list).
- Produces: `pickup.PARK` (the prompt, `{key}` in it); `_pause(store, job, sessions, at, why, prompt=PAUSE)`; a parked job carries `"retired": True` once its session has been removed, cleared when a new session begins on it (`jobs.begin`).

Rules for `tick`, replacing Task 3's "an idle or gone session stays idle or lost":
- A job whose tile is newly parked (no mark yet), state `started` (and not `closing`) or `idle`: `_pause(..., "its tile was parked", prompt=PARK)`, so it is stopped, resumed once with `PARK`, and `pausing` until it stops, then `paused`. If it can't be resumed it is `paused` at once. It is marked parked either way. A `closing` one at work is left to finish, as today.
- A job whose tile is newly parked and is `lost`, or revived from an ended job or a session line: `paused` at once (`jobs.paused`), parked.
- A parked job that is `paused` and not `retired`: `sessions.retire(job["id"])` once, then `retired` is set whatever it returned (a session not on the list is already gone). A failure to retire (an exception) is logged and tried again at the next look.
- A parked job that a reply started (`started`, parked) and is then seen stopped: if it waits for the person (`waiting` set by `jobs.saw`) it stays `idle`; otherwise it is `paused` (no second handoff turn) and retired by the rule above.
- Nothing else of Task 3 changes: no slot, never picked up, back to In flight is a take-over from the handoff, a reply to a paused parked story is a take-over.

`PARK`, modelled on `PAUSE` (read it first), says: the Build board parked {key}, its tile is in the Parked column where the story waits unmerged until it is wanted; this session will be removed once it stops; a new session will take over later, perhaps weeks from now, with only the tile and the branch to go on, and the board keeps the branch rebased on its trunk meanwhile; start nothing new; commit what is finished and safe to keep; rewrite the tile's "Handoff:" line in full (what is done, what is left if anything, whether it is ready to merge, what a merge needs to know); keep the "Ready for review" line if the tile has one; then stop.

Page (`sessionHTML`): for a parked job that is `paused`, the note reads `⏸ Parked: its handoff is on the tile and its session was removed. Merge or message it from here, or move it back to In flight to carry on.` and there is no **Copy attach** button (there is no session to attach to). A parked job with a session (`started`, or `idle` waiting for the person) keeps Copy attach.

- [ ] **Step 1: Change and add tests in `test_pickup.py`'s `Parked` class.** Task 3's `test_an_idle_story_that_is_parked_keeps_its_job` becomes `test_an_idle_story_that_is_parked_writes_its_handoff_and_loses_its_session` (after the first tick: stopped, resumed with text containing "parked" and "Handoff", `pausing`; after a tick that sees it stopped: `paused`, `parked`, `retire` called once with its id, `retired`). Add:
  - `test_a_session_at_work_whose_tile_is_parked_writes_its_handoff_and_loses_its_session`
  - `test_a_gone_session_whose_tile_is_parked_is_paused_with_the_handoff_it_has` (no resume; retire called)
  - `test_a_session_that_cannot_be_resumed_for_the_handoff_is_paused_and_removed`
  - `test_a_parked_storys_session_is_removed_only_once` (three ticks: one retire call)
  - `test_a_retire_that_fails_is_tried_again_at_the_next_look`
  - `test_a_story_told_to_merge_and_then_parked_is_left_to_finish`
  - `test_a_reply_to_a_parked_story_ends_with_its_session_removed_again` (reply, busy tick, stopped tick: `paused`, a second retire with the new id, no second PARK resume)
  - `test_a_parked_session_that_asked_a_question_is_kept_for_the_answer` (stays `idle`, `waiting`, not retired)
  - `test_a_new_session_on_a_parked_story_clears_the_removed_mark`
  Update the other Task 3 tests whose setup relied on a parked job resting `idle` (they now rest `paused`); say which in the report. In `test_page.js`: the parked paused note's text, and that Copy attach is absent for it and present for a parked job at work.

- [ ] **Step 2: Run `python3 -m unittest test_pickup test_jobs` and `node --test test_page.js`; expect FAIL.**

- [ ] **Step 3: Implement**; update `tick`'s, `_pause`'s and `pause`'s docstrings.

- [ ] **Step 4: Run the gate; expect PASS. Commit** `feat(pickup): parking a story writes its handoff and removes its session`.

---

### Task 11: A merge from the board is tidied at once, branch and remote

Added on the person's word: squash only when the story is really merged; when the merge goes well, delete the branch locally and on the remote. Spec: "Merging, and what follows". Runs after Task 10.

**Files:**
- Modify: `kandalf/pickup.py` (`reply`, a new `tidy_merged` and `drop_remote` beside `tidy`), `kandalf/serve.py` (call it after `pickup.tick` in `watch_turn`, beside `tidy_stragglers`), `kandalf/jobs.py` (only if a transition needs it)
- Test: `test_pickup.py`, `test_clear.py` or wherever `tidy` is tested (follow it)

**Interfaces:**
- Consumes: `pickup.tidy(store, tile_text, *, merged, job, sessions)`, `serve._branch_merged`, `serve.tidy_archived` (read how the archive calls `tidy` and reports its lines).
- Produces: `reply` refuses, for a job with `parked`, actions that have `squash` without `merge`: returns `"<KEY> is parked: it is squashed when it is merged, so tick Merge too"`.
- Produces: `reply` with `merge` among the actions sets `job["tidy"] = True` (kept until the story is tidied).
- Produces: `pickup.tidy_merged(store, snap, *, merged, sessions=SESSIONS, now=None, log=log) -> list`: for each job with `tidy` whose tile is in a Done column of the Build board and whose session is not at work (state not `started`): before tidying, note per repo the branch's remote (`branch.<name>.remote`, else `origin` when `refs/remotes/origin/<branch>` exists; none when it was never pushed) into `job["remote"] = {REPO: {"remote", "branch", "trunk"}}`; run `tidy`; when it tidied, clear `job["tidy"]`; when it kept everything, leave the mark and say why once until it changes. Then, for each job with `remote` entries left: `drop_remote`, removing the entry when the branch is gone from the remote, at most once every `REMOTE_RETRY = 600` seconds per job (the first try at once).
- Produces: `pickup.drop_remote(repo_path, remote: str, branch: str, trunk: str, *, timeout=60) -> tuple[bool, str]`: (gone, line). Not tried, `(False, "its branch stays on <remote>: <trunk> isn't pushed there yet")`, when `git rev-list --count refs/remotes/<remote>/<trunk>..refs/heads/<trunk>` is not 0 or either ref is missing. `(True, ...)` when `refs/remotes/<remote>/<branch>` is not there (already deleted) or `git push <remote> --delete <branch>` succeeds. The push runs with `GIT_TERMINAL_PROMPT=0`, stdin from /dev/null and the timeout; a failure or timeout is `(False, git's last line)`. Never a fetch, never a force, never any ref but that branch.
- A store with `"tidy": false`: `tidy_merged` does nothing and clears nothing.

- [ ] **Step 1: Write the failing tests** (temp repos, with a bare repo as `origin` for the remote ones):
  - `test_a_squash_without_a_merge_is_refused_for_a_parked_story`, `test_a_squash_with_a_merge_is_sent_for_a_parked_story`, `test_a_squash_alone_is_still_sent_for_a_story_in_flight`
  - `test_a_merge_reply_marks_the_story_to_be_tidied`
  - `test_a_story_merged_from_the_board_and_in_done_is_tidied` (worktree gone, local branch gone, mark cleared)
  - `test_a_story_whose_merge_did_not_land_is_left_alone` (tile still in Parked or In flight: worktree and branch there, mark kept)
  - `test_a_story_in_done_whose_branch_is_not_in_the_trunk_is_kept_and_said_once`
  - `test_a_story_whose_session_is_still_at_work_is_not_tidied_yet`
  - `test_the_branch_is_deleted_on_the_remote_when_the_trunk_is_pushed`
  - `test_the_remote_branch_stays_while_the_trunk_is_not_pushed_and_goes_once_it_is` (second call after pushing main and moving `now` past `REMOTE_RETRY`)
  - `test_a_branch_never_pushed_asks_nothing_of_the_remote` (no `git push` run: patch the helper and count)
  - `test_a_remote_delete_that_fails_is_tried_again_no_sooner_than_ten_minutes`
  - `test_a_story_merged_by_hand_is_not_tidied_at_once` (no `tidy` mark)
  - `test_tidy_false_keeps_everything`
  - `test_only_the_storys_branch_is_deleted_on_the_remote` (another branch and the trunk are still on the bare repo)

- [ ] **Step 2: Run; expect FAIL. Step 3: Implement**, and call `tidy_merged` from `watch_turn` after `pickup.tick`, a failure never ending the watch. **Step 4: Run the whole Python suite; expect PASS.**

- [ ] **Step 5: Commit** `feat(pickup): a story merged from the board is tidied at once, its branch deleted here and on the remote`.

---

### Task 12: A drop on Done asks to merge, and Squash waits for Merge

Spec: "Merging, and what follows". Runs after Task 11, before Tasks 8 and 9.

**Files:**
- Modify: `kandalf/board.html`, `test_page.js`

**Interfaces:**
- Consumes: `isParkedCol`, `isPickupColumn`, `isDoneCol`, `jobView`/`canDo`, the reply POST the card's review boxes send (`{key, reply, steps}`), the 409 of Task 11 for a squash without a merge.
- Produces (page, in the tested span, exported): `dropAsksToMerge(job, fromCol, toCol, board) -> boolean`: true when `board` is the Build board, `toCol` is a Done column, `fromCol` is a pickup or parked column, pickup is on, and the job can take a reply, is not `started`, and is not `empty` (nothing to merge).

Rules:
- When `dropAsksToMerge` is true the drop opens a dialog (the page's own dialog style, not `confirm()`): `PLN-74 isn't merged into dev. Merge it now?` (the story's trunk: its `Base:` branch, else the store's), a **Squash** box and a **Push** box (both unticked), and **Merge**, **Just move it**, **Cancel**.
- **Merge** posts the reply the card's boxes send, with steps `merge` plus the ticked ones in the order squash, merge, push, and does not move the tile; a 409's error is flashed. **Just move it** does the move the drop would have done before. **Cancel** does nothing.
- Dragging several tiles at once, or a tile for which `dropAsksToMerge` is false: the move there was before, no dialog.
- On a parked card's review boxes, **Squash** is disabled until **Merge** is ticked, and unticking Merge unticks Squash; its title says `A parked story is squashed when it is merged`. In a pickup column the boxes are as today.

- [ ] **Step 1: Write the failing tests in `test_page.js`:** `dropAsksToMerge` true for a parked paused job from `Parked` to `Done`, and for an idle ready job from `In flight` to `Done`; false for a job at work, a job with `empty`, no job, the Plan board, a drop on a column that isn't Done, a drop from `To do`, and pickup off.
- [ ] **Step 2: Run; expect FAIL. Step 3: Implement. Step 4: Run `node --test test_page.js`; expect PASS**; check the dialog in a browser if there is a way to, and say what was and wasn't checked.
- [ ] **Step 5: Commit** `feat(board): dropping an unmerged story on Done asks to merge it`.
