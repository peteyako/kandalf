# Gone sessions take over Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** A reply, or a merge from a run, to a session whose conversation is gone starts a new session that takes over and is given the reply.

**Architecture:** `pickup.resume` refuses a conversation the agent says can't be resumed. `pickup.reply` falls back to `sessions.start(store, job, True, told=text)`, as `restart` already falls back to a take-over.

**Tech Stack:** Python 3.10+ standard library, unittest.

**Spec:** `docs/superpowers/specs/2026-11-29-gone-sessions-take-over-design.md`

## Global Constraints

- Standard library only. Only `claude_code.py` knows Claude Code's transcript folder (`PROJECTS`).
- Before every test run: `sh ~/.claude/bin/memwait.sh`.

## Review Focus

1. **Resume works but the take-over start fails.** Expected: "not sent: <why>", and a job that was stopped for the reply is lost, as today. (Task 2, `test_a_reply_whose_take_over_cannot_start_either_is_not_sent`.)
2. **A merge run reaches a sub-story whose conversation is gone.** Expected: a new session takes over with the merge, and the run carries on to the next. (Task 2, `test_a_merge_run_takes_over_a_sub_story_whose_conversation_is_gone`.)
3. **No `~/.claude/projects` folder.** Expected: taken as resumable, so nothing changes. (Task 1.)

---

### Task 1: The resumable check

**Files:** `kandalf/claude_code.py`, `kandalf/agent.py`, `kandalf/pickup.py` (`resume`); tests in `test_pickup.py` class `Reading`.

**Interfaces:** Produces `claude_code.resumable(session: str) -> bool`, `agent.resumable(session: str) -> bool`, and `pickup.resume` returning `{"state": "failed", "error": "its conversation is gone"}` when it isn't resumable.

- [ ] Tests:
  - `test_a_conversation_with_a_transcript_is_resumable_and_one_without_is_not`: `PROJECTS` patched to a temp dir holding `p/abc.jsonl`, so `"abc"` is resumable and `"gone"` isn't.
  - `test_a_conversation_is_taken_as_resumable_when_there_is_no_projects_folder`.
  - `test_resume_refuses_a_conversation_that_is_gone`: `agent.resumable` patched to say no, with a job that has a session and an existing worktree. `pickup.resume` returns that failure and never runs the CLI (`agent.start` patched to fail the test).
- [ ] Run them red, implement, and run `python3 -m unittest test_pickup`. Commit `fix(pickup): a session whose conversation is gone isn't resumed`.

### Task 2: A reply takes over when the resume fails

**Files:** `kandalf/pickup.py` (`start`, `Sessions.start`, `reply`); `test_pickup.py` (`Fake.start(store, job, again=False, told=None)` appends `told` to `self.told` when given); `README.md`; `CHANGELOG.md`.

**Interfaces:** Consumes Task 1's failure from `resume`. Produces `start(store, job, again=False, told=None)`.

- [ ] Tests:
  - `test_a_reply_whose_conversation_is_gone_is_taken_over_by_a_new_session`: resume fails. Expect `self.fake.started[-1] == "PLN-01*"`, `"hello"` in `self.fake.told[-1]`, the job `"started"`, and `reply` returning None.
  - `test_a_reply_whose_take_over_cannot_start_either_is_not_sent`: `start` fails as well. Expect `"not sent"` in the answer and the job `"lost"`.
  - `test_a_merge_run_takes_over_a_sub_story_whose_conversation_is_gone` (in `MergeAll`): resume fails for PLN-91 only. After PLN-90 lands, PLN-91 is taken over, its told text has `fast-forward main to it`, and the run's `current` is PLN-91.
  - Change the two existing "could not resume" tests so their take-over start fails too, keeping their meaning.
- [ ] Run them red, implement, write the README and CHANGELOG entries, run the full gate, and commit `fix(pickup): a reply to a session whose conversation is gone starts a new one with it`.
