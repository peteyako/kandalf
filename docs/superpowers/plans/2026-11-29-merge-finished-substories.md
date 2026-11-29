# Merge finished sub-stories Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A button on a master's tile that merges every sub-story ready for review, one at a time, by sending each sub-story's own session the Merge reply its tile already offers.

**Architecture:** The ledger (`board-pickup.json`) gains a `merges` map: one run per master, holding the sub-story being merged now and the ones left. `pickup.merge_finished` starts a run and sends the first reply through `pickup.reply`. `pickup.tick` sends the next reply once the current sub-story's tile is in Done, and stops the run if its session stops with the tile still in flight. `pickup.summary` tells the page what each master offers, and the page draws the button from that alone.

**Tech Stack:** Python 3.10+ standard library, `unittest`; `board.html` with `node --test`.

**Spec:** `docs/superpowers/specs/2026-11-29-merge-finished-substories-design.md`

## Global Constraints

- Python 3.10+, standard library only. No new dependencies.
- Ledger changes go through a transition function in `kandalf/jobs.py` that raises `ValueError` on a state it isn't for (the module docstring's rule).
- Each merge is `pickup.reply(store, key, "", ["merge", *steps], sessions=..., snap=...)`: no new merge prompt.
- Only sub-stories ready at the moment the button is pressed are merged. Sub-stories in Done but unmerged are never included.
- Two merges never run at once for one master, and a run never carries on past a sub-story whose merge didn't land.
- Button label: `Merge finished sub-stories to <trunk>`. `<trunk>` is the master's `Base:` branch if it has one, else the store's trunk; with several repos and different trunks, `each trunk` (as `replyHTML` does).
- Docstrings, comments and test names are plain sentences (AGENTS.md). Commit subjects are `feat(pickup): …` / `feat(board): …` / `docs: …`.
- Before every test run: `sh ~/.claude/bin/memwait.sh`.
- Test commands: `python3 -m unittest test_jobs test_pickup` (scoped), `python3 -m unittest discover -p "test_*.py"` and `node --test test_page.js` (full).

## Review Focus

1. **A ready sub-story whose session is replied to by hand mid-run.** When its turn comes it is no longer ready, or it is at work. Expected: the run stops at it and says so; nothing is merged out of turn. (Task 2, test `test_a_run_stops_at_a_sub_story_no_longer_ready_when_its_turn_comes`.)
2. **The current sub-story's tile is dragged out of In flight to somewhere other than Done.** Expected: the run stops, naming it; the next one isn't sent. (Task 2, `test_a_run_stops_when_the_current_tile_leaves_in_flight_without_reaching_done`.)
3. **The server restarts mid-run.** The run lives in the ledger, so the next look carries on from it. Expected: no reply is sent twice. (Task 2, `test_a_run_carries_on_from_the_ledger_after_a_restart`.)
4. **Pressing again while a run is going, or with nothing ready.** Expected: refused with a sentence, and nothing sent. (Task 2, `test_merge_finished_is_refused_while_a_run_is_going_or_nothing_is_ready`.)
5. **Blocked by inside the batch.** PLN-91 is `Blocked by PLN-93`, both ready. Expected: PLN-93 is merged first, the rest in key order. (Task 2, `test_a_blocker_in_the_batch_is_merged_before_the_story_it_blocks`.)

---

### Task 1: The ledger's merge runs

**Files:**
- Modify: `kandalf/jobs.py` (module docstring's state shape; new transitions after `mark_ready`; `merge_offers` in the "what the page shows" section)
- Test: `test_jobs.py` (new class `MergeRuns`)

**Interfaces:**
- Produces:
  - `state["merges"]`: `{master_key: {"state": "merging" | "stopped", "current": key, "left": [keys], "merged": [keys], "steps": [steps], "why": str (stopped only)}}`. Absent key means no run.
  - `merges_start(state: dict, master: str, keys: list, steps: list) -> str`: sets the run with `current=keys[0]`, `left=keys[1:]`, `merged=[]`; replaces a stopped run; raises `ValueError` when a run for master is `"merging"` or `keys` is empty. Returns the console line, e.g. `PLN-70: merging PLN-90, PLN-91 in turn`.
  - `merges_next(state: dict, master: str)`: moves `current` to `merged`, makes the first of `left` current and returns it; when `left` is empty, deletes the run and returns `None`. Raises `ValueError` unless the run is `"merging"`.
  - `merges_stop(state: dict, master: str, why: str) -> str`: sets `"stopped"` and `why`; raises `ValueError` unless `"merging"`. Returns `PLN-70: merging stopped at PLN-91: <why>`.
  - `merge_offers(jobs: list, merges: dict, num) -> dict`: `{master: {"ready": [keys], "skipped": [{"key", "why"}], "run": run or None}}`. It reads the latest job per key whose `master` (or `of`) is set. `ready`: `job["ready"]` and state `"idle"` or `"lost"`. `skipped`: ready but `"started"` (why `"at work"`), pausing (`"pausing"`) or `"paused"` (`"paused"`). Both are sorted by `num`. A master is listed only when it has a ready key or a run. Keys in a `"merging"` run's `current`/`left` are left out of `ready`.

- [ ] **Step 1: Write the failing tests** in `MergeRuns`:
  - `test_a_run_starts_with_its_first_key_current_and_the_rest_left`: `merges_start(s, "PLN-70", ["PLN-90", "PLN-91"], ["squash"])` → `s["merges"]["PLN-70"] == {"state": "merging", "current": "PLN-90", "left": ["PLN-91"], "merged": [], "steps": ["squash"]}`.
  - `test_next_moves_on_and_a_run_with_nothing_left_is_gone`: `merges_next` returns `"PLN-91"`, then `None`, then `"PLN-70" not in s["merges"]`.
  - `test_a_stopped_run_says_why_and_takes_no_next`: after `merges_stop(s, "PLN-70", "its tile says why")`, the run's state is `"stopped"` with that `why`, and `merges_next` raises `ValueError`.
  - `test_a_run_cannot_start_while_one_is_merging_but_replaces_a_stopped_one`.
  - `test_offers_list_ready_sub_stories_and_skip_those_at_work_or_paused`: jobs PLN-91 idle+ready, PLN-90 lost+ready, PLN-92 started+ready, PLN-93 paused+ready, PLN-94 idle not ready, PLN-80 ready with no master → `{"PLN-70": {"ready": ["PLN-90", "PLN-91"], "skipped": [{"key": "PLN-92", "why": "at work"}, {"key": "PLN-93", "why": "paused"}], "run": None}}`.
  - `test_offers_leave_out_keys_a_run_is_merging`.

- [ ] **Step 2: Run them to see them fail.** `python3 -m unittest test_jobs.MergeRuns`. Expected: `AttributeError` on `merges_start`.

- [ ] **Step 3: Implement the four functions in `kandalf/jobs.py`** and add `"merges"` to the state shape in the module docstring.

- [ ] **Step 4: Run `python3 -m unittest test_jobs`.** Expected: OK.

- [ ] **Step 5: Commit** `feat(pickup): the ledger keeps a master's merge run`.

---

### Task 2: Starting, advancing and showing a run

**Files:**
- Modify: `kandalf/pickup.py`: new functions after `reply()`; a call at the end of `tick()` inside its `with`; `summary()` adds `"merges"`
- Modify: `README.md` ("Review and merge" gets a paragraph; "Master stories" gets a sentence pointing to it), `CHANGELOG.md` (`## Unreleased`)
- Test: `test_pickup.py` (new class `MergeAll`, built like `Queue`: same `setUp`, `tick`, `jobs` helpers, and a `Fake`)

**Interfaces:**
- Consumes: Task 1's `merges_start`, `merges_next`, `merges_stop`, `merge_offers`; `pickup.reply`; `reader.Snapshot.read(store)` and `snap.index()` (`"done"`, `"blockers"`, `"parent"`).
- Produces:
  - `MERGE_STEPS = ("squash", "push")`: what the button's checkboxes may add to `"merge"`.
  - `merge_order(store, keys: list, snap) -> list`: key order (`store.num`), except that a key whose `blockers` include another key in `keys` comes after it. A stable topological sort, with ties broken by key order and a cycle falling back to key order.
  - `merge_finished(store, master: str, steps: list, *, sessions: Sessions = SESSIONS, snap=None) -> dict`: `{"error": str}`, or `{"merging": [keys in order], "skipped": [{"key", "why"}]}`. Steps outside `MERGE_STEPS` → error `"<x> is not a step: squash or push"`. A run already `"merging"` → `"already merging <current>"`. No ready key → `"none of <master>'s sub-stories is ready to merge"`. Otherwise it calls `merges_start` and then `reply(store, first, "", ["merge", *steps], ...)`, all in one `Ledger.change()`. If `reply` returns a reason, it calls `merges_stop(..., reason)` and returns `{"error": reason}`.
  - `_advance_merges(store, state, by_key: dict, sessions)`: runs from `tick()` for each `"merging"` run. `job` is the latest job for `current`:
    - Current's tile is still in In flight, and `job` is `"idle"`/`"lost"` without `closing` → `merges_stop(why="its session stopped before the merge landed: its tile says why")`.
    - Current's tile is out of In flight and `snap.index()[current]["done"]` → `merges_next`. Then send the next key's reply, unless that job is no longer ready or not `"idle"`/`"lost"`; in that case stop with `"<key> is no longer ready to merge"` (or `"<key> is at work"`).
    - Current's tile is out of In flight and not done → stop with `"<key> left In flight without reaching Done"`.
    - Otherwise (still merging) do nothing.
    - Read the snapshot once per tick, and only when a run is merging.
  - `summary()` adds `"merges": ledger.merge_offers(state["jobs"], state.get("merges", {}), store.num)`.

- [ ] **Step 1: Write the failing tests** in `MergeAll`. The fixture is a board with master PLN-70 in In flight and sub-stories PLN-90, PLN-91, PLN-92 (`Part of PLN-70.`). Bring each through `tick` to started, mark the ready ones with a `**Ready for review:**` line, and make them idle via `self.fake.idle`.
  - `test_merge_finished_sends_the_first_ready_sub_story_its_merge_and_queues_the_rest`: PLN-90 and PLN-91 ready, PLN-92 not. The result is `{"merging": ["PLN-90", "PLN-91"], "skipped": []}`. `len(self.fake.told) == 1`, and `"fast-forward main to it"` is in `told[0]`, which is about PLN-90.
  - `test_the_next_sub_story_is_sent_its_merge_once_the_last_is_in_done`: move PLN-90's tile to `## Done` and tick. `told[1]` is PLN-91's merge, and the run's `merged == ["PLN-90"]`. Move PLN-91 to Done and tick: the run is gone and no third reply is sent.
  - `test_a_run_stops_when_the_current_session_stops_with_its_tile_in_flight`: after the first reply, make PLN-90 idle and keep its tile in In flight. On tick the run is `"stopped"`, its `why` says "before the merge landed", and PLN-91 got no reply.
  - `test_a_run_stops_when_the_current_tile_leaves_in_flight_without_reaching_done` (Review Focus 2).
  - `test_a_run_stops_at_a_sub_story_no_longer_ready_when_its_turn_comes` (Review Focus 1): take PLN-91's ready line off before PLN-90 lands.
  - `test_a_run_carries_on_from_the_ledger_after_a_restart` (Review Focus 3): make a new `Fake` sharing the store, tick, and check the counts of replies across both fakes.
  - `test_merge_finished_is_refused_while_a_run_is_going_or_nothing_is_ready` (Review Focus 4): check both error strings and that `told` is unchanged.
  - `test_a_blocker_in_the_batch_is_merged_before_the_story_it_blocks` (Review Focus 5): PLN-90 says `Blocked by PLN-91.` (both ready) → `merging == ["PLN-91", "PLN-90"]`.
  - `test_the_button_s_steps_go_with_each_merge_and_others_are_refused`: `["squash", "push"]`. Each told text has `squash the commits` and `Then push main`. `["merge"]` alone is refused with `"merge is not a step: squash or push"`.
  - `test_pressing_again_after_a_run_merges_what_has_become_ready_since`: after the first run ends, make PLN-92 ready. `merge_finished` gives `{"merging": ["PLN-92"], ...}`.
  - `test_summary_offers_the_merge_on_the_master`: `pickup.summary(store)["merges"]["PLN-70"]["ready"] == ["PLN-90", "PLN-91"]`.
  - `test_only_the_last_merge_of_a_run_runs_the_full_suite`: with `Tests: full` on PLN-70, `told[0]` has `the full suite on main waits`, and the last told has `Run the full suite on main`. The existing `still_to_merge` already does this; the test pins it under the run.

- [ ] **Step 2: Run them to see them fail.** `python3 -m unittest test_pickup.MergeAll`. Expected: `AttributeError` on `merge_finished`.

- [ ] **Step 3: Implement** `MERGE_STEPS`, `merge_order`, `merge_finished` and `_advance_merges`, the call at the end of `tick()`'s `with` block, and the `summary()` key, in `kandalf/pickup.py`. `reply()` opens its own `Ledger.change()`, which nests into tick's (same state, outermost saves).

- [ ] **Step 4: Run `python3 -m unittest test_jobs test_pickup`.** Expected: OK.

- [ ] **Step 5: Write the docs.**
  - **README**, a paragraph under "Review and merge": the button, what it merges, the order, what stops a run and where it says why, pressing again, and that the full suite runs once after the last.
  - **CHANGELOG** line: `A master's tile has **Merge finished sub-stories to dev**, which merges each sub-story ready for review in turn, through its own session.`

- [ ] **Step 6: Commit** `feat(pickup): merge a master's finished sub-stories in turn`.

---

### Task 3: The button on the master's tile, and the route

**Files:**
- Modify: `kandalf/serve.py`, in the `/api/pickup` branch of `do_POST`, beside `"reply" in data`: `{key, mergeAll: true, steps}` → `pickup.merge_finished(self.store, key, steps, sessions=SESSIONS, snap=self.snapshot(self.plans / self.store.build))`. Answer 409 `{"error", **pickup_reply}` on an error, else 200 `{**pickup_reply, "merging", "skipped"}`.
- Modify: `kandalf/board.html`: `mergeAllHTML(key)` beside `replyHTML` (inside the span `test_page.js` lifts); a call in `renderCard`'s story branch after `sessionHTML(session, key)`; a click handler beside `close-story` (`data-act="merge-all"`) that posts through `postPickup` and flashes `Merging PLN-90, PLN-91 in turn.` or the error.
- Modify: `test_page.js`: add `mergeAllHTML` to the returned object; `setPickups` passes a `merges` argument into `pickups.merges`.
- Test: `test_page.js`, and a route test in `test_drafts.py`'s server class (its `post` helper) or `test_pickup.py`'s, whichever already posts to `/api/pickup` with pickup on.

**Interfaces:**
- Consumes: `pickups.merges` (Task 2's `summary()["merges"]`); `STORE_TRUNK`; `postPickup(body, failed)`.
- Produces: `mergeAllHTML(key: string) -> string`. It returns `""` when `pickups.merges?.[key]` is missing. A `"merging"` run renders `<div class="merge-all">Merging <current> into <trunk> · <n> more to go</div>`, with no button. Otherwise it renders:
  - the stopped line, if any: `Stopped at <current>: <why>`;
  - if `ready` is not empty, `Squash` and `Push` checkboxes (`data-mstep`) and `<button data-act="merge-all" data-key=…>Merge finished sub-stories to <trunk> (<n>)</button>`;
  - if `skipped` is not empty, `Left out: PLN-92 (at work)`.

- [ ] **Step 1: Write the failing page tests:**
  - `mergeAllHTML shows the button with the count when sub-stories are ready`: it contains `Merge finished sub-stories to main (2)`.
  - `mergeAllHTML shows progress and no button while a run is merging`: it contains `Merging PLN-90 into main · 1 more to go`, and doesn't contain `data-act="merge-all"`.
  - `mergeAllHTML says where a stopped run stopped and offers the button again`.
  - `mergeAllHTML lists the sub-stories it leaves out`.
  - `mergeAllHTML is empty for a master with nothing to offer`.

- [ ] **Step 2: Write the failing route test:** post `{"key": "PLN-70", "mergeAll": true, "steps": []}` with nothing ready → 409 with `"is ready to merge"` in the error.

- [ ] **Step 3: Run them to see them fail.** `node --test test_page.js` and the route test's module.

- [ ] **Step 4: Implement** the route, `mergeAllHTML`, its call in `renderCard`, and the click handler. Style `.merge-all` like `.reply-steps`.

- [ ] **Step 5: Run the full gate.** `python3 -m unittest discover -p "test_*.py"` and `node --test test_page.js`. Expected: OK on both.

- [ ] **Step 6: Bring the spec in line.** In its **Page** bullet, say the button is drawn from the server's `summary()["merges"]`. It isn't a twin rule, so there's no `view_cases.json` case: an older server sends no `merges`, and the page shows no button.

- [ ] **Step 7: Commit** `feat(board): a master's tile merges its finished sub-stories`.

