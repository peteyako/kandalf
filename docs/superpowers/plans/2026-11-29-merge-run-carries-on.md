# Merge run carries on Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** A merge run waits on a busy sub-story, leaves out one it can't merge, and carries on to the end of its batch.

**Architecture:** The ledger's run gains `sent`, `waiting` and `skipped`, and a `"finished"` state instead of `"stopped"`. One step function, `pickup._step_run`, drives a run from the button and from each tick.

**Spec:** `docs/superpowers/specs/2026-11-29-merge-run-carries-on-design.md`

## Global Constraints

- One merge at a time against the trunk. Standard library only. Run `sh ~/.claude/bin/memwait.sh` before every test run.

## Review Focus

1. **A busy next sub-story that later stops idle:** it is sent its merge on that look, not left out. (`test_a_run_waits_for_a_sub_story_at_work_and_sends_it_once_it_is_idle`)
2. **Every sub-story left out:** the run finishes with an empty merged list, its note shows, and the button comes back once they are ready. (`test_a_run_that_merges_nothing_finishes_with_its_note`)
3. **The first sub-story busy at the press:** the press succeeds and the run waits. (`test_a_press_with_the_first_sub_story_at_work_waits_for_it`)

### Task 1: Ledger and pickup

**Files:** `kandalf/jobs.py`, `kandalf/pickup.py`, `test_jobs.py` (MergeRuns), `test_pickup.py` (MergeAll), `README.md`, `CHANGELOG.md`.

**Interfaces:**
- Ledger: `merges_start(state, master, keys, steps) -> str`. It refuses while merging and replaces a finished run; the run is `current=keys[0]`, `sent=False`, `skipped=[]`.
- `merges_sent(state, master)` sets `sent=True` and clears `waiting`. `merges_wait(state, master, why) -> str | None` returns a line only when `waiting` changes.
- `merges_landed(state, master)` and `merges_skip(state, master, why)` both return the next key or None. At the end, a run with nothing skipped is deleted; otherwise it becomes `"finished"`, with `current` None.
- `merges_drop(state, master)` works on a finished run. `merges_stop` goes.
- `merge_offers` leaves out keys only for a `"merging"` run, as now.
- Pickup: `_step_run(store, state, master, flying: set, index: dict, latest: dict, sessions, snap)`. It loops until a merge has been sent, the run waits, or it finishes.
- `merge_finished` calls it with `flying` from `snap.in_flight()`. `_advance_merges` calls it for each merging run, and drops a finished run once every key in its `skipped` is done or gone.
- Reasons, exactly:
  - `"no longer ready to merge"`
  - `"paused"`
  - `"left In flight"`
  - `"its merge didn't land: its tile's Handoff line says why"`
  - `"left In flight without reaching Done"`
  - pickup.reply's reason
  - wait: `"at work"`

- [ ] Rewrite the MergeRuns and MergeAll tests for the new shape: every "stops" test becomes "is left out and the run goes on", and the Review Focus tests are added. Run them red, implement, run `python3 -m unittest test_jobs test_pickup` green, update the README paragraph and the CHANGELOG line, and commit `fix(pickup): a merge run waits on a busy sub-story and leaves out one it can't merge`.

### Task 2: Page

**Files:** `kandalf/board.html` (`mergeAllHTML`), `test_page.js`.

- [ ] Change the page tests: the "Waiting for PLN-121 (at work) · 1 more to go" line, the finished note `Merged PLN-90. Left out: PLN-91 (paused)` (with the button when something is ready), and no "Stopped at". Run them red, implement, run the full gate, and commit `feat(board): the merge row says what a run is waiting for and what it left out`.
