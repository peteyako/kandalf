# A reply to a session whose conversation is gone starts a new one

## Intent

Merging a master's finished sub-stories fails when a sub-story's session can't be resumed. Seen on
the dinkedin board: `kandalf attach` says "Session 028808fb can't start — source session b9b640a1-…
not found", and the source conversations have no transcript under `~/.claude/projects`.
`claude --bg --resume` still hands back an id, so the board counts the session as started, and the
copy dies at once. The merge reply is lost, and the run stops. Each retry resumes a copy of a copy.

The fix: when a sub-story's conversation is gone, start a new session in the same worktree and
branch, taking over from the tile, and hand it the reply (the merge, with Squash and Push).

## Goals

- Before resuming, the board checks the conversation is still there. For Claude Code, that is
  its transcript file (`~/.claude/projects/*/<session>.jsonl`). Copilot and Antigravity have no
  such check and are taken as resumable.
- A reply whose session can't be resumed (gone, or the resume fails) starts a new session that
  takes over (`start(again=True)`, the take-over prompt Continue uses), with the reply's text
  after the prompt. This covers the tile's reply box and every merge a run sends.
- Continue (restart) gets the same check, so it takes over at once instead of resuming a copy
  that dies.

## Non-goals

- Repairing or finding a lost transcript.
- A check for Copilot or Antigravity.

## Anti-goals

- A take-over that drops the reply: the merge must reach the new session.
- A reply refused as "not sent" when a new session could have taken it.

## Approaches

1. **Check in `pickup.resume`, fall back in `reply`** (picked). `resume` refuses a gone
   conversation, as it already refuses a missing worktree. `restart` already falls back to a
   take-over when resume fails, so it needs nothing more. `reply` gets the same fallback, with its
   text passed to `start`. A single check covers every caller.
2. Detect the dead copy after the fact (the session shows as gone right after its resume).
   Rejected: the reply has gone by then, and the timing would be guessed.
3. Take over in the merge run only. Rejected: the tile's own reply box has the same problem, and
   it is the same code.

## Design

- `claude_code.resumable(session) -> bool`: True when a transcript for the full id is under
  `PROJECTS`, or when `PROJECTS` isn't there to look in. `agent.resumable(session)` asks the agent
  in use and returns True for one that has no such function.
- `pickup.resume`: `{"state": "failed", "error": "its conversation is gone"}` when
  `agent.resumable` says no.
- `pickup.start(store, job, again, told=None)` and `Sessions.start(..., told=None)`: told is added
  after the prompt, after a blank line.
- `pickup.reply`: when the resume fails, start a take-over session told the reply
  (`begin(..., "taken over by a new session to take your reply")`). Only if that start fails too
  is the reply "not sent", with the job lost as today.
- README (the reply box, Continue) and a CHANGELOG line.
