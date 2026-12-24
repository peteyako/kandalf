# kandalf

A wizard for your backlog, straight outta middle management.

What do you get when you cross kanban with wizardry (then add "alf", for reasons)? kandalf. A story is never late, nor is it early. It arrives precisely when its agent finishes.

It's a local kanban board for planning work for AI agents, served on your machine.

**Why it exists.** kandalf is for organising planning sessions: the plans you write with an agent, the stories they break into, and what becomes of each. Plans already live as markdown files, so that is all kandalf keeps. The board is one more markdown file, readable and editable by hand, and each plan doc sits beside it as it was written. No database, nothing to import or sync, and nothing to install beyond Python 3.10+ and git.

Plans pass both ways between kandalf and your agent. Plan in a Claude Code, GitHub Copilot CLI or Antigravity CLI session in your repo, then say "add a story to kandalf": `kandalf init` taught the repo's agents how, with a section in its `AGENTS.md` and `CLAUDE.md`, so the session writes the plan doc into the store and files its tile on the Plan board. The other way, plan on the board and hand it to an agent.

On top of the files sits just enough process to help things along. Drag a story to In flight and a background Claude Code, Copilot or Antigravity session starts on it, in its own git worktree, given the tile and the plan doc it links. Its progress shows on the tile, `kandalf attach` opens the session to carry on by hand, and when it's ready for review you squash, merge and close it from the board.

Contributions are welcome if you have a burning interest, or an interest in burning tokens.

![kandalf: a wizard at a kanban board](docs/kandalf.jpg)

## Quick start

Install it. Either clone it and put the `kandalf` command on your PATH:

```bash
git clone https://github.com/peteyako/kandalf.git
ln -s "$PWD/kandalf/bin/kandalf" ~/.local/bin/kandalf     # any folder on your PATH
```

Or use pipx, which puts `kandalf` on your PATH:

```bash
pipx install git+https://github.com/peteyako/kandalf.git
```

Then, from inside the repo you want agents to work on:

```bash
kandalf init --example      # a plans store beside the repo, with a sample story
kandalf serve               # the board, on http://127.0.0.1:7788 (or the port init picked), opened in your browser
```

`kandalf init` makes a folder beside your repo, named for the name you give it (`<repo>-plans` if you keep the default): a git repo of its own holding the two boards and its plan docs. It picks a free port and a key prefix, and links the store into your repo at `docs/plans` (a gitignored symlink). You get a Build board (`build.md`) with the columns Bugs, To do, In flight and Done, a sample master story with two sub-stories, and a Plan board (`plan.md`) for work not yet scheduled.

### Let agents pick up stories

Pickup is off until you turn it on. Once it's on, each story that lands in In flight gets a background agent session in your repo, working in its own worktree and branch. By default the session edits files and runs commands without asking (Claude Code's auto mode decides what's allowed), and it's told to stop before merging or pushing.

1. **Turn it on.** Answer yes when `kandalf init` asks, or set `"pickup": true` in the store's `board.json`. A running `kandalf serve` notices within a few seconds, with no restart: turned on, it starts on the tiles already in flight; turned off, it leaves running sessions alone.
2. **Trust the repo.** Run the agent (`claude`, `copilot` for a Copilot store, or `agy` for an Antigravity store, signed in) once in your repo and accept its trust prompt. Claude Code won't start a background session in a repo it doesn't trust, and the tile will say so. Trusting the repo covers its worktrees, which pickup keeps under `.worktrees/` inside it (kept out of git: `kandalf init` adds it to `.gitignore`, and otherwise pickup adds it to the repo's `info/exclude`). A story that works in several repos (`Repos:` on its tile) needs each of them trusted.
3. **Check.** `kandalf doctor` lists what works and what's missing.

Pickup needs [Claude Code](https://claude.com/claude-code) (the default), the [GitHub Copilot CLI](https://github.com/features/copilot/cli), or the [Antigravity CLI](https://antigravity.google/docs) (`agy`). See [Platforms and requirements](#platforms-and-requirements).

`kandalf agent claude` (or `copilot`, or `agy`) switches an existing store. It sets `agent`, drops `model` (that was the old agent's), and marks each story the old agent picked up as gone, so **Continue** on its tile starts the new agent in the same worktree. It refuses while an old session is working or idle; `--force` stops those first.

### Using Claude Code

Claude Code is the default: `kandalf init` picks it when `claude` is on your PATH, and `"agent": "claude"` in `board.json` (or no `agent` at all) keeps it.

- **It runs as a Claude Code background session**, `claude --bg`, so Claude Code keeps it and lists it in `claude agents`.
- **Attaching opens it.** `kandalf attach ab12cd34` runs `claude attach ab12cd34`: the session's own screen, to watch it or carry on. A key finds a draft's session too.
- **It can stop to ask.** When it asks a question or is interrupted, status and the tile say it's waiting for your input.
- **It gets the hooks with `--settings`**, pointing at the store's `.claude/settings.json`, so the worktree needs no file of its own.
- **It reaches the store through `docs/plans`**, the link in its worktree. The other repos a `Repos:` line names come with `--add-dir`.
- **Models** are `opus` (the default), `sonnet`, `haiku` and `fable`, or a full model id.

The `permission` setting goes to Claude Code as it is, as `--permission-mode`: `auto`, `acceptEdits`, `manual`, `dontAsk`, `plan` or `bypassPermissions`. A store set to `plan` cannot draft options, and in `manual` a draft stops at its first write prompt and shows as needing you.

### Using the Copilot CLI

Pick Copilot when `kandalf init` asks (or pass `--agent copilot`), or set `"agent": "copilot"` in `board.json`.

A Copilot session works a little differently:

- **It runs detached**, as `copilot -p --output-format json`, tracked under `~/.kandalf/copilot/` (`KANDALF_COPILOT_DIR` overrides that).
- **Attaching follows it.** `kandalf attach ab12cd34` prints what the session has said and the tools it ran, then follows it while it works (Ctrl-C leaves it working). Once it has finished, it opens the conversation with `copilot --resume` in the worktree, with the folders and permissions it ran with, so you can read it and carry on. Quit that (`/exit`) before you press Continue on the tile: while it's open, the board can't resume the session.
- **It can't stop to ask.** Status and the tile call it waiting for your input when it ended on an error or with a question.
- **It gets the hooks through a link.** Copilot reads Claude Code hooks from a repo's `.claude/settings.local.json`, so the worktree gets a link there to the store's hooks (kept out of git by the repo's `info/exclude`).
- **It's given the store.** A Copilot session reaches only its worktree and the folders it's given, so it gets the store with `--add-dir`, for the board and plan docs behind `docs/plans`.

The `permission` setting maps onto Copilot's flags:

| `permission` | Copilot runs with |
|---|---|
| `auto` | `--allow-all-tools --allow-all-paths`: any tool, any file path (URLs are still checked) |
| `acceptEdits` | `--allow-all-tools` |
| `bypassPermissions` | `--allow-all` |
| `plan` | `--mode plan` |
| anything else | nothing, so it denies whatever isn't pre-approved |

A store set to `plan` cannot draft options.

### Using the Antigravity CLI

Pick Antigravity when `kandalf init` asks (or pass `--agent agy`), set `"agent": "agy"` in `board.json`, or switch an existing store with `kandalf agent agy`.

An Antigravity session works much like a Copilot session:

- **It runs detached**, as `agy --output-format stream-json --print`, tracked under `~/.kandalf/agy/` (`KANDALF_AGY_DIR` overrides that).
- **Attaching follows it.** `kandalf attach ab12cd34` prints what the session has said and the tools it ran, then follows it while it works (Ctrl-C leaves it working). Once it has finished, it opens the conversation with `agy --conversation` in the worktree, with the folders and permissions it ran with.
- **It gets the hooks in `.agents/hooks.json`.** Pickup writes the board's `PostToolUse` hooks there in the worktree (kept out of git by the repo's `info/exclude`).
- **It's given the store.** The session gets the store with `--add-dir`, for the board and plan docs behind `docs/plans`.
- **Models have short names.** `model` (or a tile's `Model:` line) can be `auto` (Antigravity picks), a full id such as `gemini-4-neon-high`, or an alias: `neon`, `argon`, `hydrogen`, `flash`, `opus` and `sonnet` each run that model's `-medium` variant.

The `permission` setting maps onto Antigravity's flags:

| `permission` | Antigravity runs with |
|---|---|
| `auto` | `--dangerously-skip-permissions` |
| `acceptEdits` | `--mode accept-edits` |
| `bypassPermissions` | `--dangerously-skip-permissions` |
| `plan` | `--mode plan` |
| anything else | nothing (default prompts) |

A store set to `plan` cannot draft options.

## Coming from 1.2

Up to 1.2 the two boards were `plans.md` and `backlog.md`. They are now the Build board, `build.md`, and the Plan board, `plan.md`. The first time `kandalf serve` runs on an existing store it renames `plans.md` to `build.md` and `backlog.md` to `plan.md` in one commit (`board: plans.md → build.md, backlog.md → plan.md`), and fixes the links between the boards and the plan docs to match. There is nothing to run. The store keeps working on the old names until then.

- **It waits** while an agent session is in the middle of a turn, while the agent's sessions can't be listed, while a file of your own called `build.md` or `plan.md` is in the way, and while `board.json` can't be read. The page says which.
- **Sessions started before** the rename are told the new names at the top of the next message they get.
- **If an old file comes back** (an agent or a script wrote `plans.md` again), the page and the edit hook say so. Nothing is merged or deleted for you: move anything new into the new file and delete the old one.
- **A header still as kandalf wrote it** (any release's) is replaced whole by the new one. **A header you have edited** keeps its own wording: links are repointed, sentences are not, so read it once and change "backlog board" and "plans board" by hand. A board's title, `# Plans` or `# Backlog`, becomes `# Build` or `# Plan` either way; any other title is left alone.
- **The store's own README**, and any other markdown file at the top of the store, has its links to the old files repointed; its sentences are not touched.
- **Rules or notes of your own** that name the old files (a rule in `~/.claude`, a script) need a hand edit. A bookmark such as `?file=plans.md` is mapped to the new board for you, and `kandalf check docs/plans/plans.md` checks the store's present file.

## What a session does with a story

### Pickup

While `kandalf serve` runs for a store with an `app` and `"pickup": true`, a keyed tile that lands in the In flight column of `build.md` is picked up, however it got there: dragged on the board, edited in by hand, or moved by an agent. The server:

1. **Cuts a worktree** on a new branch from the trunk, or from the branch the tile's `Base:` line names. For PLN-74, that's worktree `myapp/.worktrees/pln-74` on branch `pln-74-colour-tokens`. `"branch"` and `"worktree"` in `board.json` change the names; `"worktree": "{app}-{key}"` puts it beside the app (`myapp-pln-74`), the default before. The store is linked in at `docs/plans` there too.
2. **Starts a background session** in it, given the tile and told to follow the repo's rules, tick sub-tasks with their commits as they land, keep a `Handoff:` line on the tile, and stop before merging or pushing.
3. **Writes the session, branch and worktree onto the tile.**

A tile with a `Repos: api, web` line gets a worktree in each repo, all on the same branch, each placed by the `worktree` pattern for its own repo (`api/.worktrees/pln-74` and `web/.worktrees/pln-74` in a store made by `kandalf init`). The session starts in the first and gets the others with `--add-dir`; its prompt lists them. The store is linked in only where that repo's checkout links it.

When the server starts, it also picks up any tile already in flight that never had a session (no session line and no sub-stories). Unkeyed tiles, tiles that say `No pickup` and tiles that are tasks are never picked up; take the words out and the tile is picked up on the next look. The server's startup list says when `No pickup` or being a task is why a tile has no session. A tile that says `Blocked by PLN-30` waits the same way: while a blocker isn't done it stays in In flight without a session, the console says so once, the startup list and the tile (`waits for PLN-30`) say what for, and it is picked up on the first look after its last blocker is done (a change to `plan.md` or the archive log brings a look, as one to `build.md` does, so deciding a tile on the Plan board starts what it blocked). A story that already has a session carries on if a `Blocked by` line is added, and one paused in place stays paused. A story still queued gives up its place when a `Blocked by` line is added, and is queued again at the back once its blockers are done; one waiting to be taken over from its handoff is paused again, and taken over in turn once unblocked. When a story is picked up, its session is given the tiles of its decided blockers (the ones with a `**Decision …**` line) to follow.

If a session can't be started, the tile shows **not started** with the reason, and a **Retry** button.

### The session block

The board writes the session onto the tile as one line:

``Claude session `ab12cd34`: `kandalf attach ab12cd34`. Branch `pln-74-colour-tokens`, worktree `myapp/.worktrees/pln-74`. Model `opus`. Started 2026-11-18.``

A Copilot store's line starts ``Copilot session``, an Antigravity store's ``Antigravity session``. A story in several repos names each worktree: ``Branch `pln-74-colour-tokens`, worktrees api `api/.worktrees/pln-74`, web `web/.worktrees/pln-74`.``

The page shows that line as a block with the session's state, a button that copies the attach command, and a button for what you can do next:

| State | What it means | Button |
|---|---|---|
| **working** | The session is at work. | **Pause** |
| **pausing** | It was paused and is writing its handoff before it stops. | **Pause now** stops it there if it hangs; the tile keeps the Handoff line it has. |
| **paused** | It wrote its handoff and stopped. | **Continue** |
| **idle** | It finished its turn. | **Continue** |
| **waiting for you** | It's idle because it needs input: it was interrupted, or it asked a question. The tile gets an amber outline. This is a best guess from `claude logs`. | **Continue**, or answer in the message box |
| **gone** | It was stopped, closed or removed. The tile flashes red until you continue it or move it out of In flight. | **Continue** |

### Pause, Continue and the handoff

Each session keeps an indented `Handoff:` line on its tile: what's done, what it's doing and what comes next. The tile and the branch are all a new session needs to carry on.

- **Pause** puts a story aside, whichever agent runs the session. The board stops the session and resumes it once, telling it to finish or undo the step it's on, commit what's worth keeping, rewrite the `Handoff:` line in full (done, uncommitted, next, undecided) and stop. A paused story gives up its place, so the next queued tile starts. Moving a working tile out of In flight, to any column, pauses it the same way.
- **Continue** gets a stopped session going again:
  - On a **paused** story, a new session takes over from the `Handoff:` line and the branch, in the same worktree. It doesn't need the old conversation, so this works days later, after a server restart, or after switching agents.
  - On an **idle** or **gone** session, it resumes the same conversation, telling the session to carry on from where it was, check `git status` and the tile, and take another way rather than wait again. If the conversation can't be resumed, a new session takes over in the same worktree. A Claude Code conversation whose transcript is gone from `~/.claude/projects` (`kandalf attach` says "source session … not found") is taken over at once, without trying the resume.
- **Queue**, beside Continue on a paused story, puts it at the back of the queue, to be taken over in its turn instead of now.
- A paused tile **out of In flight** has no buttons. Move it back to In flight and it queues at the back (**queued**, with **Start now** to start it beside the session at work).

A take-over, whether from Continue or the queue, runs on the model and repos the tile names when it starts.

### Status

**Status**, in the session block, checks the story right now and writes the result under the session line: the session's state, commits ahead of the trunk, the last commit, uncommitted files, sub-tasks ticked with an ETA, and the last words on the session's screen. The board works this out from the agent CLI's session list, git in the worktree and the tile; it doesn't ask the session anything. The ETA goes by the pace of ticked sub-tasks or, with none ticked, by what's left of the tile's estimate. `kandalf status KEY` gives the same line on the command line.

### Messages and the log

Every session the board can reach, whichever the agent, has a message box in its block. **Send** (or ⌘↵ / Ctrl+↵) puts what you type into the same conversation.

- The box is **open** when the session waits for you: it asked something, ended on an error, or its story is ready for review and it stopped.
- Otherwise it's **folded** behind a chevron. Unfold it to **Interrupt with a message** while the session works (it stops mid-step, reads your message and carries on from where it was), or to message a session that's idle or gone. A message to a session whose conversation can't be resumed (as Continue finds) starts a new session in the same worktree, taking over from the tile, with your message after its take-over prompt: so a review reply's Squash, Merge and Push, and each merge that **Merge finished sub-stories** sends, still go through.
- A paused story has no message box; it has **Continue** instead.

Above the message field, the box shows the session's **log**: what it was told (`❯`), what it said and each tool it ran (`⏺`), and the start of each result (`⎿`), laid out like the session's own screen, newest last. It refreshes every few seconds while the box is open and stays at the newest line unless you scroll up. It's taller in an opened tile, and **↗ window** opens it full-size in its own tab (`/log?key=PLN-01`). A Claude session's log comes from Claude Code's transcript under `~/.claude/projects`, a Copilot or Antigravity session's from the output the board keeps.

### Review and merge

When every sub-task is ticked and every gate has passed, the session adds a `**Ready for review:**` line (gate results, commit count, what to look at first) and stops. The board outlines the tile in green until it's in Done or the line is removed.

You can review, squash and merge yourself, or hand those steps to the session. On a story that's ready for review, the message box has three checkboxes: **Squash**, **Merge into** the trunk, and **Push**. Tick any of them, send, and the session does them in that order, though its rules otherwise leave them to you:

- **Squash** rebases onto the trunk and squashes only the story's own commits.
- **Merge** rebases onto the trunk and fast-forwards it, so there's no merge commit.
- **Push** after Merge pushes the trunk. Push on its own pushes the story's branch.

Each step runs in every repo the story works in. The session stops at the first step that can't be done cleanly and says why on the tile. The go-ahead covers that one reply only: any later reply tells the session that squashing, merging and pushing are yours again.

After a Merge, the session takes the `Ready for review` line off. (Without a Merge the line stays, since the story is still waiting to be merged.) If nothing is outstanding (every sub-task ticked, every step done), it closes the story by moving its tile to the top of Done, as the board's header says. Otherwise the tile stays in In flight and its `Handoff:` line says what's left.

A story with nothing to merge gets a **✓ Close** button instead of the checkboxes. That means its branch has no commits beyond the trunk and nothing uncommitted, in every repo, as with a master whose sub-stories did the work. The session takes the `Ready for review` line off and closes the story the same way, without squashing, merging or pushing.

**Merge finished sub-stories.** A master whose sub-stories are ready for review has **Merge finished sub-stories to dev** on its tile (it names the master's trunk, or its `Base:` branch), with **Squash** and **Push** boxes beside it. It merges the sub-stories ready when you press it, one at a time: each is sent, by its own session, the reply its own **Merge** box sends, with the boxes you ticked. The order is key order, except that a sub-story goes after any other in the batch it is `Blocked by`. The next is sent once the last one's tile is in Done, and the tile says **Merging PLN-91 into dev · 1 more to go** meanwhile. A sub-story whose session is at work, pausing or paused, or that is parked, is left out, and the tile says so. A run goes on until its batch is done. A sub-story already in Done when its turn comes (merged from its own tile meanwhile) is passed over. One whose session is at work when its turn comes is waited for (**Waiting for PLN-91 (at work)**), and sent its merge once it stops. One that can't be merged in this run is left out, and the run goes on to the next: one no longer ready, paused or out of In flight, one whose reply couldn't be sent, and one whose merge didn't land (its session stopped or was paused with the tile still in In flight, so its `Handoff:` line says why; or the tile left In flight for anywhere but Done). A sent merge is waited on while its session works, or while it waits for you (it asked a question mid-merge: **Waiting for PLN-91 (it asked a question)**, and answering it in its message box lets the run go on), so two merges are never under way at once. A merge that didn't land left the trunk as it was, so the next one is safe. When the batch is done, the master's tile says what was merged and what was left out, with why, until you press the button again or what was left out is done. Press it again for the sub-stories ready since, or after fixing what held one back. The full suite, when asked for, runs once, after the last of the master's sub-stories merges, as it does when you merge them one by one.

### Parked

A story that is finished, or set aside, but not wanted in the trunk yet can wait in a **Parked** column on the Build board. A column counts as one when its name says parked, parking, on hold, holding, held or shelved (any case, never one that says "not"); the Plan board has none. Press **Park** on the card of a story in In flight (it shows beside the session's other buttons while pickup is on, whether or not the story is ready for review or its session is at work) and the tile moves to the top of a Parked column, which the board makes before the first Done column if it has none. Or type the heading yourself and drag tiles in and out. Drag a parked tile back to In flight to carry on.

Parking a story keeps its branch and worktree and removes its session. A session at work or idle is stopped and told to rewrite the tile's `Handoff:` line in full and stop; once it has, the story is paused and its session is taken off the agent's list. So is any earlier session of the story's that the board started and a later one replaced (the CLI gives a resumed session a new id when it says the old one is still running); the card then says **session removed** in place of the session's id. A card whose session is still writing its handoff shows **Pause now**, which stops it with the `Handoff:` line the tile already has. A session that is waiting on a question is stopped the same way, and told to put the question in its handoff, since nobody will answer it there. A tile parked with no job but a session line naming its session and worktrees gets a job for the rebase and the card, but its session, which the board didn't start, is left as it is (it keeps Copy attach); a tile that opts out of pickup (`No pickup`, a task) gets no job in Parked. A message to a parked story, or a merge from its card, starts a session that takes over from the handoff; once that session stops, it is removed again, unless it is waiting on you. Moving the tile back to In flight carries on from the handoff too. A parked story doesn't count towards `"parallel"` or a master's `"sessions"`, and pickup never starts a session for it. A story `Blocked by` a parked one stays blocked.

**The rebase.** While the story waits, the trunk moves on. While `kandalf serve` runs with pickup on, the server looks at each parked story every `"parkedRebase"` minutes (default `10`; `0` turns the timer off) and, when its branch is behind its trunk (the store's trunk, or the story's `Base:` branch), rebases the branch onto it with plain git in the story's worktree, in every repo the story works in. No agent runs and no tokens are spent. Each parked card says where its branch stands: on the tip of the trunk, how many commits behind, when the server rebased it, or why it wasn't rebased. **Rebase** on a card does that story's rebase at once, and **Rebase all** in the column's header does every parked story's; both try again whatever the last look found, a conflict or a failure included. A parked tile whose session line names no worktree, or whose repo is no longer in `board.json`, is not rebased and its card shows no branch line.

- A rebase that doesn't apply cleanly is aborted, so the branch is exactly as it was. The card says it conflicts and names the files, and **Resolve** sends the story's session in to rebase it, settle the conflicts, run the tests for what the story changes and stop without merging or pushing. A conflict is looked at again only once the trunk or the branch has moved, or when you press Rebase.
- A story is skipped, with the reason on its card, while its session is at work, writing its handoff or told to merge (Rebase and Resolve are refused then), when its worktree is missing, on another branch or the repo's own checkout, has uncommitted changes (the store's `docs/plans` link doesn't count), or has a rebase or merge someone else started, and when the repo has no such trunk branch.
- While a branch is being rebased, nothing starts, resumes or tidies a session in the story's worktrees: a message, Continue or Start now there is refused with "its branch is being rebased: try again in a moment", and a tile moved back to In flight starts at a later look.
- A rebase never fetches or pulls, so the trunk is the local branch as it stands.
- **The push.** Each look also pushes the story's branch to its repo's remote (the one the branch's upstream names, else `origin`), so a parked story's work is kept off this machine too: when it is parked, and again after each rebase. The card says **pushed to origin**, or why it wasn't. The push is a plain one, which the remote takes only when it adds to what is there. A branch the board rebased has to replace its own earlier push, and does so on one condition the remote itself checks: that its branch is still exactly the commit the board last pushed. Commits anyone else pushed to that branch are never replaced, whatever this repo has fetched; the card says the remote has commits the board did not push, and the branch waits for you. A branch the board never pushed is never forced, nor is one that is behind what the board pushed (reset here by hand). The board remembers its own pushes while the branch exists, so a story moved back to In flight and parked again later is still pushed. A story is not pushed while its session is at work, a trunk is never pushed, a repo with no remote is not pushed at all, and nothing is fetched. The repo's pre-push hook runs, and a push is given up on after two minutes and tried again at the next look. `"parkedPush": false` turns the push off. After the story is merged from the board, its remote branch is deleted with the rest of the tidying.
- A rebase writes nothing to the board and commits nothing to the store. The gate results on the tile's `Ready for review` line are from before it, so a merge that follows a rebase has the session run the tests for what the story changes first.

**Merging a parked story.** A parked card has the same message box and review boxes as a story in In flight, so you can merge at any time. **Squash** waits for the merge: on a parked card it counts only with **Merge** ticked, since a waiting branch keeps its commits as they are. You can also drop an unmerged story's tile on Done: the board asks whether to merge it first, with **Squash** and **Push** boxes, and **Merge** sends the same reply the card's boxes send and leaves the tile where it is for the session to move to Done, **Just move it** moves it as before (the tile is outlined red until it is merged), and **Cancel** leaves it. **Merge finished sub-stories** leaves a parked sub-story out, and since a parked sub-story is not done, the full suite waits for it.

A parked card has no green ready outline and no red unmerged outline, and the map draws a parked story as its own state, not as one to pull next.

### Several at once

One tile works at a time unless `"parallel"` in `board.json` allows more. When that many sessions are at work, the next tile is **queued** and the board asks whether to start it in parallel anyway. A queued tile keeps a **▶ Start now** button, so you can start it whenever you like.

**Master stories.** Each sub-story of a master gets its own session, two at a time (the store's `"sessions"`), with the rest queued. The master itself gets no session while any of its sub-stories is in flight, however they got there, and that holds when `No pickup` is taken off such a master. Once the last one leaves In flight, the master is picked up like a tile that just landed, so its own sub-tasks get worked and it shows a status and buttons. Once several are ready for review, **Merge finished sub-stories** on the master merges them in turn (see Review and merge). Pulling a master with several sub-stories into In flight asks how many may work at once; a number other than the store's is kept on the master as `Sessions: 3`.

**Tests.** A session runs only the tests for what it changes. The full suite runs on the trunk after a merge from the board, before anything is pushed, when the store (`fullSuiteOnMerge`) or the tile (`Tests: full`) asks for it. It shows as a **Full suite** sub-task on the story's tile. For a sub-story it runs only when it's the last of its master's, and goes on the master's tile.

### Autopilot

Tick **Autopilot** in a story's dialog and walk away: the story and every sub-story under it run to done without you. It writes an `Autopilot` line on the tile, and a `Base: autopilot/<key>` line too when the story has no Base of its own or from a master: autopilot lands work on that Base branch, never straight on the trunk. The board cuts that branch from the trunk when the first session starts. A story whose Base names another branch, say `release`, branches off that one instead: ticking the box (or typing `release` in the Base field with the box ticked, in either order) writes `Base: autopilot/<key>` and `Trunk: release`, the board cuts the Base from `release`, and the landing below rebases, squashes and fast-forwards onto `release`, never the store's trunk. The card's tag then reads `⑂ autopilot/<key> ← release`. Ticking the box on a sub-story whose master is on the same board puts the master on autopilot instead (the lines go on the master's tile when you save), so the sub-stories share one Base, `autopilot/<master>`: each is cut from it and lands on it in turn, one blocked by another starting from the work it waited for, and the master lands it on the trunk once every one is done. A master on the other board isn't changed: the sub-story gets a Base of its own, so tick the master there instead. Ticking the box on a story whose session has already started brings it onto the Base at the server's next look: the board cuts `autopilot/<key>` where that repo lacks it, and the story merges onto it, as long as the story was cut from the branch the Base is cut from (its Trunk line's, else the trunk). A story cut from another branch keeps its cut, the console says so once, and landing it is yours. Unticking the box puts `Base: release` back. A repo without that branch gets its Base cut from its own trunk, said on the console, and the story isn't landed on the trunk anywhere: that's yours.

- **Questions.** Each session is told nobody will answer: where it would ask you, it decides with its own recommendation and writes the answer on its tile as a `**Decision YYYY-MM-DD:**` line, then carries on. Anything that needs your permission (a push, production, a merge anywhere but Base, taking a `No pickup` off a tile) is left undone and said on its Handoff line.
- **Keeping it going.** At each look the board tells a session that stopped without finishing to decide and carry on (at once when it asked something or was interrupted, after five minutes idle otherwise, so one waiting on its own command isn't stopped), and restarts one that is gone. A story nudged eight times with nothing changing on its tile, or whose merge didn't land three times, is left to you, said once on the console. What autopilot did is kept in the board's job ledger, so a restarted server carries on where it was.
- **Landing.** A master's ready sub-stories on autopilot are merged by its **Merge finished sub-stories** run: one at a time, each rebased onto the Base the one before it moved, so sub-stories finished together don't conflict past repair. A ready story on its own is sent its merge. Only one merge onto a Base is under way at once. A merge that didn't land is sent back to its session to fix. Nothing is squashed or pushed on the way, and a story is merged only when it was cut from its own Base, never from the trunk.
- **Landing on the trunk.** With `autopilotMerge` on (the default, in the settings panel's **Autopilot** section), a story whose Base the board made (`autopilot/<key>`) lands that Base on the trunk it was cut from once it is wholly done: a story on its own right after its merge onto Base, in the same reply; a master once every sub-story has landed on Base, none is still merging, and its report is written. The board sends the story's session the steps, in each repo it works in: rebase Base onto the trunk (a conflict stops it, Base left as it was), squash it into one commit carrying the key (`autopilotSquash`), run the full suite when `fullSuiteOnMerge` or a `Tests: full` line asks, fast-forward the trunk (`git merge --ff-only` where it is checked out, stopping if that checkout has uncommitted changes), and push the trunk (`autopilotPush`, off by default). Then the session closes the story, and once its tile is in Done the board's tidying deletes Base, here and on the remote (the same guarded delete as a story's branch; not with `"tidy": false`), when git shows it in the trunk and no other story still works on it. One landing per trunk is under way at a time, a landing stopped partway included, as long as its story is still on autopilot and not given up; a Base that went missing mid-landing (not deleted by the board) is never taken for landed, and the story is left to you. A landing that didn't land is sent back to fix and counts toward the three tries. A Base a person wrote may be shared, so it is never landed on the trunk: the story stops on it, and landing it is yours. Stories already in Done when you turn the setting on are left to you.
- **The report.** Once every sub-story has landed, the master's session (pickup starts one, as it always does) gathers the decision lines into a numbered `## Questions answered by Claude` log in the plan doc, Q1, Q2 and on, with what each would cost to change, writes an `## Autopilot report` above it, and marks the master ready. With `autopilotMerge` off, Base isn't merged anywhere: that's yours.
- **Changing an answer.** Reply on the master's tile, e.g. "Q3: the other option". Its session marks the change in the log and files it as a new sub-story with your answer as its decision; autopilot runs and lands it like the others, then tells the master to bring its report up to date.

### Stats

While pickup is on, a strip under the Build board's header counts the stories:

- **at work**
- **need you**: the session asked something, ended on an error, is gone, or couldn't be started
- **ready for review**: this includes any finished story, however its session stopped
- **queued**
- **paused**
- **parked**: in a Parked column (not counted as ready for review)
- **idle**: the session stopped without asking anything, as a master's does while its sub-stories are built
- **not merged**: in Done with its branch unmerged (a trunk commit with the story's key in its subject, made after the branch's last commit, counts as its merge)

Each story is counted once. A count's tooltip lists its stories. Click a count to show only those tiles, and click again to show them all.

### Per-story choices

Each of these has a field in the tile's dialog that writes a line on the tile (see [Tile conventions](#tile-conventions)).

- **Model.** Sessions run on `opus` unless the store's `"model"` says otherwise. The Model dropdown writes a `Model: sonnet` line. Change it while the story is in flight and the board stops the session and resumes it on the new model.
- **Base.** A story is cut from the trunk (`dev` when the app has a dev branch) and merged back into it. Type or pick another branch in the Base field to write a `Base: feature-x` line; the review steps then go against that branch too. Clearing the field, or naming the trunk, removes the line. A sub-story with no Base of its own shows its master's in the empty field, with the branch that Base is cut from when the master is on autopilot (`autopilot/pln-231 ← feature-x`). A branch the repo doesn't have is ignored: the story is cut from the trunk and its session is told so. A story keeps the base it was cut from, whatever the line says later.
- **Repos.** When the store has more than one repo, tick the ones the story works in to write a `Repos:` line, in `board.json` order. Ticking only the main repo removes the line; putting a different repo first is a hand edit. Change the line while the story is in flight and the board stops the session and resumes it with the new set: new repos get a worktree and are added to the session. If the first repo changes, a new session starts there, taking over from the tile and the branch. A repo you drop keeps its worktree, so archiving still tidies it. A line that names an unknown repo is ignored, with a note on the board's console, while a session is working or idle. A story that's queued, gone or not started is held back instead, and its tile says "no repo named ...". `kandalf repo add` adds a repo, and a running `kandalf serve` picks it up from `board.json` within seconds.
- **Task.** Tick **Not for an agent (task)** to write a `Task` line: no agent is given the tile, and the dialog hides Model, Base, Repos, Full suite on merge and Split. The box is disabled, with the reason in its title, while the tile or one of its sub-stories has a session, a queue place, a draft, a split or a merge run.
- **Due.** The Due field writes a `Due: 2026-12-15` line on any tile; clearing it removes the line.

### Cleaning up

- **Archiving tidies.** When a story is archived (Clear, or dropped on Archive), the server stops and removes its session, removes its worktree and deletes its branch, in every repo its session line names. It does this only when nothing would be lost: the branch is already in that repo's trunk (merged, rebased or squashed), no worktree has uncommitted changes, the session isn't at work, and every repo is still in `board.json`. Otherwise it keeps everything and says which repo held it up, in the banner and on the console. The console logs each deleted branch's last commit, so `git branch <name> <commit>` brings it back. `"tidy": false` keeps everything.
- **A merge from the board tidies at once.** When a story you merged from the board (its card's Merge, the question on a drop to Done, or a master's Merge finished sub-stories) is in Done and its session has stopped, the server removes its session and worktree and deletes its branch there and then, under the rules archiving has, in every repo its session line names. Whether the branch is in the trunk goes by git alone, never by a commit message that names it. A story merged by hand is tidied when it is archived instead, and so is one whose tile leaves Done again or that is sent a new message after the merge. Once that is done, the branch on the remote is deleted too, when the story's branch was pushed and git shows that branch is in the remote's trunk as this repo knows it: so usually after you push the trunk, since the server never fetches. It is checked again about every ten minutes. The delete goes through only if the remote branch is still at the commit that was checked, and never touches the trunk or any other branch. The delete runs with no terminal and ssh in batch mode (unless you set your own ssh command), so it never waits on a password. When it can't be shown, or the remote refuses, the remote branch stays and the console says why. `"tidy": false` keeps everything.
- **Deleting throws away.** Deleting a tile that has a session (the card's Delete button) asks first. Then it stops and removes the session, removes its worktree along with anything uncommitted in it, and deletes the branch, unless the branch has commits of its own (then it's kept, so no commit is lost). `"tidy": false` doesn't apply here, since you asked for the delete.

## The board without an agent

Leave pickup off and it's a markdown kanban.

- **Columns and tiles.** `build.md` is the Build board: one `## ` column per status, one `- ` tile per plan. Drag a tile to change its status, or edit it in place. A tile can have a priority, an estimate and tick-box sub-tasks. If the file changed on disk since your page loaded it, the server refuses to save over it and reloads it instead.
- **Reorder, rename or delete columns.** Columns are locked. Click **🔒** in the header to unlock them, then drag a column by its header to reorder, rename one with its **✎** or delete one with its **✕**; click it again to lock them. They are locked again whenever the page loads.
- **Minimize a column.** **–** in a column's header folds it to a narrow strip with its name and count; click the strip to show it again. A minimized column draws no tiles and takes no drops, and can still be dragged to reorder while columns are unlocked. Which columns are minimized is remembered in this browser, per store and board; the board file is not changed.
- **Minimize or expand a column's stories.** A story or master tile opens with the **▸** on its tile. **⊟** in a column's header closes every open one in that column; when none is open the button reads **⊞** and opens them all, sub-stories inside their masters included. **⊟** / **⊞** in the board's header does it for every column at once.
- **Plan docs.** Longer plans live in `active/` (`YYYY-MM-DD-slug.md`), linked from the tile. A key written anywhere in a tile's text ("after PLN-41") jumps to that tile, and a tile's dialog lists what it's Related to.
- **Plan and Promote.** `plan.md` is the Plan board, a second board of unscheduled tiles, one column per kind of work. Drop a tile on Promote and it moves to the top of To do on the Build board, with a key if it had none. On the Build board, Back to Plan lists the Plan board's columns. A tile in a column whose name says decision (Design decision, Decisions, Decide) is answered, not promoted: its card has an Answer box, and **Decide** writes the answer on the tile as a `**Decision <date>:**` line (folded to one line), ticks the tile and archives it, then names the stories it unblocked. A story that waits on a decision says `Blocked by` and its key.
- **Draft options.** A tile in a decision column, on the Plan or Build board, has a **Draft options** button on its card, with an optional one-line note saying what to look at. It cuts a throwaway detached worktree (no branch) of each repo the tile's `Repos:` line names, else of the main repo, and starts one background session of the store's agent in the first, which researches the question and writes one research doc, `active/<date>-<key>-options.md`, in the store. When the session finishes, the board reads the doc and writes an options block onto the tile: an `**Options <date>:**` line (which option is recommended, a link to the research doc, and `Asked: <note>` when a note was given) and up to four `- **A. Title.** summary` lines. The card lists them above the Answer box, each with **Use**, which copies the option into the Answer box to edit (it asks first if you typed something else). Nothing is decided until **Decide**. A hand-written options block in the same shape is listed the same way, with no draft.
  - **Draft again** takes a note and replaces the draft: the new session is told the note and to revise the last draft. **Stop** ends a draft. `kandalf attach KEY` opens a draft's session in a terminal (a story's session wins when the key has both). When the research doc changes later, because an attached session revises it or you edit it by hand, the tile's options follow.
  - The tile's tag says where a draft stands: `queued to draft`, `drafting options · 12m`, `options ready`, `draft needs you`, `draft gave no options` or `draft lost`. A draft needs you when its session stopped on a question, a permission prompt or an error, or when a redraft finished without changing the research doc.
  - A task (a tile with a `Task` line, or a sub-story of one) can't be drafted; a draft queued before its tile became a task is ended, not started, and one already working carries on.
  - One draft works at a time and the others queue. Drafts are apart from the story queue: they don't count against `sessions` or `parallel`, and stories don't wait for them.
  - It works with `"pickup": false`, since it is an explicit press, but needs what pickup needs: an app repo that is there and the agent's CLI installed. A store whose `permission` is `plan` cannot draft.
  - The session's code changes are discarded, not prevented. Its worktrees are removed when the draft ends: when the tile is decided, archived, deleted or leaves its decision column, when you press Stop, or when Draft again replaces it. A worktree already at the `draft-<key>` path when a draft starts is removed only when git lists it as detached; one on a branch, or a folder that isn't a worktree, is left alone and the draft needs you, naming it. Only the draft's own worktrees are removed: the one at its `draft-<key>` path (the store's `worktree` pattern, with `draft-<key>` for the key), or one git lists as detached; any other worktree on a branch is left alone. Deciding or archiving the tile moves the research doc to `archive/` with it.
  - The research doc is read as follows: an optional `Recommends: B` line before the first option; each option a heading `## A. Title` (`## Option A: Title` and similar are accepted) followed by a first paragraph that becomes the summary. Headings inside code blocks are ignored.
- **Split.** A keyed story's card on the Build or Plan board has **Split…**, which asks the store's agent to split it into sub-stories. Type anything it should know (optional, e.g. "one per screen" or "separate the API from the UI") and press **Ask**. The session reads the story's tile and the first plan doc it links (a copy, as Organize copies them), not the app's code or the rest of the store, in a throwaway detached worktree of the main repo at its `kandalf-split` path, and writes its proposal to `SPLIT.md` at the worktree's top: per sub-story a `## Title` heading, a one-paragraph description and its `- [ ]` sub-tasks, the story's own copied word for word where they move. While it works the button reads **Splitting…** and **Cancel** stops it; when it is ready it reads **Review split…** (after a reload too) and lists each proposed sub-story, ticked, with its title and description to edit, its sub-tasks (the moved ones marked) and the story's sub-tasks that stay. **Create** gives each ticked one the next free key (keys are never reused) and writes it directly below the story, in the same board and column, as `- [ ] PLN-90 **Title.** Part of PLN-72. Description` with its sub-tasks; a sub-task the story had (matched by its text, ignoring case and spaces) leaves the story and keeps its tick, and the story's other sub-tasks stay. A sub-task the agent reworded doesn't match, so it stays on the story and also appears in the sub-story as a new one: check the **Stays on** line before you create. Sub-stories get no `Domain` or `Repos` line: they take the story's, and a `Part of`, `Moves with` or `Blocked by` phrase in a proposed title or description is left out, so the story is their only relation. It is one commit (`board: PLN-72 split into PLN-90, PLN-91`), and nothing is written when the story was changed since the agent read it: **Discard** and ask again. **Discard** drops the proposal; a session that stops with no proposal says why, with **Try again** and **Close**. A sub-story can't be split (split its master, or take its `Part of` line off first), nor a task, an archived story or one with a session or a place in the pickup queue. One split runs per store at a time, and it may run while a sort does. Like Organize, it works with `"pickup": false` but needs what pickup needs, and not with `permission` `plan`; the store isn't linked into its worktree and the session runs without the store's hooks, so nothing it writes reaches the store, and its worktree is removed as soon as it finishes. A worktree already at that path is removed only when git lists it as detached.
- **Archive.** Drop a tile on Archive: its plan docs move from `active/` to `archive/`, links to them are rewritten, and the tile is filed at the top of `archive/archived.md`. **Clear** in Done's header archives every tile there at once, except a tile whose branch isn't merged. **Undo** brings the last clear back, until the page reloads.

- **Reminders.** While `kandalf serve` runs, a tile with a `Due:` line that is on the Build or Plan board and not in Done gets a desktop notification at 09:00 on its day, and again each morning while it stays open and past due. Tiles due the same day share one notification, which names the store and lists them. It works with pickup off and sends nothing else. Which tiles were announced today is kept in the store's `.git` (`board-reminders.json`; a store that isn't a git repo keeps `.board-reminders.json` in the store folder), not committed, so a restart doesn't repeat the day's reminders. macOS uses `osascript`, Linux `notify-send`; with neither, the reminder only appears on the server's console.
- **Combine.** Two or more stories become one. On the map, Shift-click (or Shift-drag) them and press **Combine**; on a board, press and hold a card for half a second to start selecting (it is ticked), tick the others (a click ticks instead of opening; **Done**, Esc or unticking the last card stops selecting) and press **Combine (n)**. The dialog lists them and lets you choose which one stays (the first you selected, by default), and has a **Title** field for the combined story, filled with the kept story's title. The board's agent is asked once for a suggestion (a one-shot question with no tools and a 45 second limit, so Claude Code and Copilot CLI only; Antigravity gives none): it fills the field if you haven't typed in it, else a **Use "…"** button offers it. Whatever is in the field when you press Combine becomes the title (one line, at most 120 characters, no `**`). That story keeps its key, priority, estimate, `Part of`, `Model`, `Base`, `Tests` and `Sessions`. Each other story's description is added to its own as a paragraph starting `From PLN-73 (Title):`, and their sub-tasks follow its own, ticks kept, all in key order. `Blocked by` and `Moves with` become the union without the stories combined, `Repos` is every story's repos (a story with no line works in its master's, else the main repo), written only when that is more than the survivor would inherit anyway, and `Domain` stays the survivor's (else the first other's; a sub-story follows its master's and gets none). `Due` stays the survivor's, else the earliest of the others' is written; no other story's `Due` line is carried over. A story's session, status, ready, options, decision, handoff and `No pickup` lines stay with it. The others are filed in the archive log with `Combined into PLN-72.` added and no `Part of`, and keep their keys; their plan docs stay in `active/`, now linked from the survivor. A tile elsewhere that said `Blocked by`, `Moves with` or `Part of` one of them now names the survivor; mentions in prose are left alone. It is refused for fewer than two stories, an archived story, a story with a session or a place in the pickup queue, and a master combined with its own sub-story. One commit (`board: PLN-73, PLN-75 combined into PLN-72`), refused with nothing written when a story was edited since the page read it, and there is no Undo. A checkbox in the dialog, **Delete the others instead of archiving them**, takes them off the boards without archiving them (git history keeps them); it warns when one of them holds the highest key, since a new story may then be given that key again.
- **Keys and sort.** Every tile has a key (`PLN-07`). The Sort menu orders every column by priority, estimate, due date (soonest first, tiles with no date last), or when the tile was first committed. It only changes the display; the file keeps its order. Cmd/Ctrl+Enter saves a tile's dialog.
- **Looks.** The header's Theme menu picks the board's look (Clean and light, Classic, Aqua bubble, Sticker pop, Realm ledger, Soft and sunny), the swatches pick an accent colour, and the button beside them picks light or dark: ◐ System follows your computer, ☀ Light and ☾ Dark stay put. Every theme has a dark palette. All three choices are kept in this browser only.
- **Any folder.** `kandalf serve --dir ~/notes/boards --port 7789` serves any folder of boards, with no `board.json`.

## The map

**Map**, beside **Board** in the header, shows the same stories as a map. Every keyed story on the Build board, the Plan board and the archive is on it, whichever board is open.

- **Masters and sub-stories.** A master is a hub with its sub-stories round it. The ring on the hub fills as they are done, and the list on the left sorts masters into moving, not started and finished.
- **Lines.** A dashed line joins two stories when one mentions the other's key; a solid one joins linked tiles, which move together. A blocker and the story it blocks are joined too, and the panel lists what blocks a story and what it blocks.
- **Colour** says where a story is: Plan, to build (on the Build board, not yet in flight), in flight, parked (a slate colour and a dashed ring), or done. An archived story is done. With pickup on, a story at work has a turning ring, and one that needs you is red.
- **Next up.** Stories that pulse are the ones to look at: any that needs you or is ready for review, the sub-stories not yet started of a master that is already moving, and a planned story that stands alone. A story that is blocked doesn't pulse.
- **Domains.** Stories are grouped into a region per domain, and the chips at the top show one domain only. A story's domain is its own `Domain:` line, else its master's, else the first word before the colon in its title (`Admin: analytics`) when two masters or three stories start with that word.
- **Getting around.** Click a story to bring it to the middle with everything it is joined to; the panel lists those, each a click to hop to, and **Open tile** opens its card on its board. Esc steps back the way you came. Drag to pan, scroll to zoom, and type in the filter box to fade everything that doesn't match. With pickup on, the strip above the map counts the stories in each state, and pressing one fades the rest.
- **Arranging.** Hold Ctrl (or ⌘) and drag a master's circle to move its cluster, or a region to move a whole domain; with Alt as well, one sub-story. The arrangement is kept in your browser, per store, and **Reset layout** forgets it. Arranging changes no file.
- **Selecting.** Shift-click a story to select it or take it out of the selection (it doesn't focus the story, and a story the filter, the strip or the domain scope has faded can't be selected, and one faded after it was selected leaves the selection), or Shift-drag a box from empty space to add the shown stories inside it. Esc, a click on empty space, or changing the filter or the domain scope clears the selection. Drag a selected story (no Ctrl or ⌘) and the whole selection goes with it, a selected master's sub-stories moving with it on screen. The region under the pointer lights up; let go over it and the selection is filed in that domain. Let go anywhere else, or press Esc, and nothing is written and the selection stays.
- **Filing.** A drop writes one `Domain:` line per family: a story's own, or for a sub-story its top master's (adding it, replacing it, or taking it off when you drop on **No domain**), and nothing else, on the Build board, the Plan board or the archive, whichever board is open, as one commit (`board: 6 stories → Billing`). Families stay whole: dropping any story of a family files its top master, and its sub-stories follow, except one with a `Domain:` line of its own. `Part of` is never changed, and the map can't change or add a story's parent. A story that is in a domain only by its title (`Admin: analytics`) can be filed elsewhere, but dropping it on **No domain** changes nothing, and the page says so. The page says what it did (`PLN-70 and its 4 sub-stories → Billing`), and **Undo** appears in the map's bar until the next drop that files something or a reload. Undo is refused when a filed story's domain has been changed since (on its card, by an agent or in an editor), whichever board it is on: the server checks it against the files at the moment you press Undo, so that edit isn't lost, and the map then shows what is on disk. A drop is refused with "Save the board first." while the open board has unsaved edits.
- **Hide done.** **Hide done** in the map's bar leaves finished stories off the map, so what is left to do stands out. A done story whose branch isn't merged yet stays, and so does a done master that still has open sub-stories; a master's count still counts all of them. Press it again to bring them back; the choice is kept in your browser.
- **New domain.** **+ New domain** in the map's bar asks for a name and adds an empty region to drop stories into. A name starts with a letter or a digit, is at most 39 characters, has no backtick or line break, and doesn't end in a full stop; a bad name is refused with the reason. A name that matches a domain already on the map, ignoring case, is that domain. An empty domain is kept in your browser, per store, with the arrangement across reloads until a story is in it, and **Reset layout** clears it; the files know a domain only through the tiles that carry it.
- **Organize.** **Organize…** in the map's bar asks the store's agent (Claude Code, Copilot or Antigravity) to sort stories into domains. Type anything it should know (optional, e.g. "keep payments separate from clubs") and press **Ask**. It sorts the keyed stories on the Plan and Build boards that have no `Domain:` line, or with **Re-sort filed stories too** every one of them; only stories with no master are sorted, as a sub-story follows its master, and archived stories never are. It reads their tiles and the plan docs they link, not the app's code. It cuts a throwaway detached worktree of the main repo at its `kandalf-organize` path (the store's `worktree` pattern, with `kandalf-organize` for the key), copies the stories' plan docs into it, and starts one background session there, which writes its proposal to `ORGANIZE.md` at the worktree's top (one `- KEY: Domain` line per story). The store isn't linked into that worktree and the session runs without the store's hooks, so nothing it writes reaches the store. A worktree already at that path is removed only when git lists it as detached; anything else there is left alone and the sort says so. While it works the button reads **Organizing…** and **Cancel** stops it. When it finishes, the panel lists the proposal by domain, a domain the map doesn't draw yet marked **new**, each story ticked, and the button reads **Review…** until you decide: **Apply** files the ticked ones in one commit, as a drop does, and one **Undo** takes them all back; **Discard** drops the proposal. A story whose domain changed after the proposal (on its card, by an agent, in an editor) makes Apply file nothing and say which, with its row unticked. A proposal written before the session stopped is kept; a session that stops on a question, an error or a permission prompt with no proposal, is lost, or proposes no move says why, with **Try again** and **Close**. The session and its worktree are removed as soon as it finishes or is cancelled. One sort runs per store at a time. It works with `"pickup": false` but needs what pickup needs, and a store whose `permission` is `plan` can't sort.
- **Help.** The **(i)** at the end of the map's bar shows a short guide to all of this while you hover it, or focus it with Tab or a tap.

Moving a story between columns and editing its card are done on the board; the map only files stories into domains.

## Keeping the filing rules current

Agents file stories by two sets of instructions that `kandalf init` wrote once: the header of `build.md`, and a note in each linked repo's `AGENTS.md`, `CLAUDE.md` or `GEMINI.md` (between `<!-- kandalf -->` marks). An upgrade of kandalf doesn't touch either. `kandalf notes` says what is behind, and `kandalf notes --update` brings it up to date:

- **The header** gains the rules it lacks, each where the template has it, and the store commits the change. A rule you already have is never changed, however you worded it; the ones whose wording differs from today's are listed for you to compare.
- **The note** in each repo is replaced with today's. The files aren't committed for you.

## Tile conventions

Write these in a tile and the board acts on them.

| You write | What it does |
|---|---|
| `PLN-07` at the start of the line | The tile's key, in the store's prefix. A tile needs a key to be picked up. The board keys a tile you create on it, and `kandalf key next` prints the next free key. |
| `P1` to `P4` after the key | Priority: Highest, High, Medium, Low. |
| `~4h`, `~1.5d`, `~12-18h`, `~1w` after the priority | Estimate, in wall-clock time. Used for sorting and the ETA. |
| `Moves with PLN-74` (or `PLN-74, PLN-75 and PLN-76`) | Linked tiles: move one to another column and the others follow. It works both ways and chains. Nothing follows a tile into Done, out of Done or to Archive. |
| `Part of PLN-70` | The tile is a sub-story of master PLN-70 and folds into it. The master shows a bar and a count of sub-stories done. Moving the master takes its sub-stories along; a sub-story moves alone. A sub-story picked up on its own is given the master's tile to read, wherever the master is. Only the first `Part of` counts. |
| `Task` (own line) | A to-do that isn't code: never given to an agent, and its card and dialog drop the code parts (session, Split, Draft options, Model, Base, Repos, the unmerged outline). A sub-story of a task is a task. The dialog's **Not for an agent (task)** box writes it. |
| `Due: 2026-12-15` (own line) | When the tile is due. Its face shows the date, amber from three days before and red once it has passed, and the Sort menu can sort by it. While `kandalf serve` runs, a desktop notification reminds you at 09:00 on the day, and once a day after while the tile is still open (not in Done or archived). Not inherited by sub-stories. |
| A column named `Parked`, `Parking`, `On hold`, `Holding`, `Held` or `Shelved` (not one that says "not") on the Build board | A parked column: its tiles are parked stories (see [Parked](#parked)). The card's **Park** button makes one before the first Done column if there is none. |
| `No pickup` | Never pick this tile up. Use it on a tile one of your own sessions is already working on. |
| `Blocked by PLN-30` (or `PLN-30, PLN-31 and PLN-32`) | The story waits for those tiles: it shows a lock, and pickup leaves it alone in In flight until each is in Done or archived. A key no tile has blocks too. A sub-story takes its master's. Take the words off to start it anyway. |
| `**Decision 2026-11-23:** retire it.` (own line) | The answer to a decision. The board writes it when you answer a tile in a decision column, and archives the tile. Stories it blocked show the answer, and their sessions are given the tile to follow. |
| `**Options 2026-11-24:** recommends B. [Research](active/…-options.md)` and `- **A. Title.** summary` lines under it | The options drafted for a decision. The board writes them when a draft's research doc is ready and lists them on the tile's card, each with **Use**. Write the block yourself in the same shape and the card lists it too. |
| `Model: sonnet` (own line) | The model for this story's session: an alias or a full model id. |
| `Base: feature-x` (own line) | The branch this story is cut from and merged into, instead of the trunk, in each repo that has it. The dialog's Base field writes it. A sub-story takes its master's. |
| `Domain: Admin` (own line) | The part of the product the story is in. The map groups stories by it, and filing a story on the map writes it. A sub-story takes its master's. |
| `Trunk: release` (own line) | On autopilot: the branch the story's `autopilot/<key>` Base is cut from and lands on, instead of the store's trunk ([Autopilot](#autopilot)). The Autopilot box and the Base field write it. A sub-story takes its master's. |
| `Autopilot` (own line) | The story and its sub-stories run to done without a person ([Autopilot](#autopilot)). The dialog's **Autopilot** box writes and removes it. A sub-story takes its master's. |
| `Tests: full` (own line) | A merge of this story from the board runs the full suite on the trunk afterwards. `Tests: affected` says not to, whatever the store's `fullSuiteOnMerge`. The dialog's **Full suite on merge** box writes and removes the line. A sub-story takes its master's. |
| `Repos: api, web` (own line) | The repos this story works in. The session starts in the first one. Without the line, it's the main repo. The dialog's Repos boxes write it. A sub-story takes its master's. |
| `Sessions: 3` (own line, on a master) | How many sub-stories have a session at work at once, instead of the store's `"sessions"`. |
| ``Claude session `ab12cd34`: ...`` | Written by the board when a session starts, and shown as its own block. Leave it as it is. |
| `Handoff: ...` (own line) | The session's note on what's done, what it's doing and what's next. Shown in the opened tile's status. |
| `**Status 2026-11-18 14:58:** ...` | Written by the Status button. Each refresh replaces it. |
| `**Ready for review:** ...` (own line) | The story is finished and waits for you. The tile is outlined green. Anyone's line counts, not only a session's. |
| A branch in backticks with a slash in its name (`` `feat/x` ``) on a Done tile, or the branch on its session line | The tile is outlined red until that branch is merged into the trunk (or the story's `Base:` branch) of each repo the tile names: its session line's repos, else its `Repos:` line's, else the main repo. Only in a column named Done. |

Only the board applies links and sub-story moves. A tile moved by hand, in an editor or by an agent, moves alone. The filing rules are in the header of each store's `build.md`.

## Settings

A store's `board.json` is optional; every key has a default. You can edit it by hand or with the ⚙ button in the board's header, which covers pickup, agent, model, permission mode, stories at once, sessions, full suite on merge, trunk, worktrees, tidy, push, commit delay, how often parked stories are rebased, and how far autopilot lands a finished story (land on the trunk, squash, push). Each setting shows its default and, once `board.json` sets it, a mark and a Reset button. Save writes only what you changed (Reset removes the key), and pickup follows without a restart. The store's other facts (name, key, port, folder, repos, branch pattern) are listed read-only; set those in `board.json`.

| Key | Default | What it does |
|---|---|---|
| `name` | the folder's name | Shown in the page title. |
| `key` | `PLN` (`kandalf init` uses the name's first three letters) | Tile key prefix: `PLN-01`, `PLN-02`, ... Capital letters and digits. |
| `port` | `7788` | Where `kandalf serve` listens. |
| `link` | `plans` | The folder name app repos link the store in by (`docs/plans`). |
| `app` | none | The app repo, relative to the store. Needed for pickup and for the red outline on unmerged Done tiles. |
| `trunk` | `dev` when the app has a dev branch, else `main` (`kandalf init` picks `dev` if there is one, else the app's default branch) | The app branch feature branches are cut from and merged into. A tile's `Base:` line picks another for its story. |
| `repos` | none | Other repos stories can work in, by name: a path relative to the store, or `{"path", "trunk"}`. Without a trunk, a repo uses the store's `trunk`, else `dev` when it has one, else `main`. A tile's `Repos:` line picks them. |
| `agent` | `claude` | The agent pickup hands stories to: `claude` (Claude Code), `copilot` (GitHub Copilot CLI) or `agy` (Antigravity CLI). |
| `pickup` | `false` | Start an agent session (`agent`) for each tile that lands in In flight. Needs `app`. |
| `pickupColumn` | any column named like In flight: in-flight, in progress (typos too), doing, WIP, working, underway, ongoing, active; not one that says "not" | The one column, by name (any case), whose tiles are picked up. |
| `permission` | `auto` | The permission mode sessions start in: `auto`, `acceptEdits`, `manual`, `dontAsk`, `plan` or `bypassPermissions` (`claude --help` lists them). |
| `model` | `opus` (`auto` for copilot and agy) | The model sessions run on: an alias or a full id. A tile's `Model:` line overrides it. |
| `parallel` | `1` | How many standalone tiles have a session at work at once. The rest are queued, each with **Start now**. |
| `sessions` | `2` | How many of a master's sub-stories have a session at work at once. A master's `Sessions:` line overrides it. |
| `fullSuiteOnMerge` | `false` | `true`: a merge from the board runs the full suite on the trunk before the push (for a sub-story, only when it's the last of its master's), unless the tile has a `Tests: affected` line. `false`: only when the tile has a `Tests: full` line. Either way, sessions run only the tests for what they change. |
| `branch` | `{key}-{slug}` | A session's feature branch. `{key}` is the tile's key in lower case, `{KEY}` as written, `{slug}` its title, `{app}` the app folder's name. Must contain `{key}` or `{KEY}`. |
| `worktree` | `{app}/.worktrees/{key}` | Its worktree, relative to the folder the app is in, with the same placeholders. Must contain `{key}` or `{KEY}`, and may climb at most one folder (`../`). The default is inside the app; when the app doesn't ignore that folder yet, pickup adds it to the app's `info/exclude`. `{app}-{key}` puts it beside the app. |
| `hooks` | `true` | The board's hooks (see [Hooks](#hooks)). `false`, set by `kandalf init --no-hooks`, stops `kandalf serve` adding them. |
| `tidy` | `true` | Archiving a story, or a story merged from the board reaching Done, removes its worktree, branch and session, when nothing would be lost; the merged one's branch on the remote goes too, and so does a landed autopilot story's own Base (`autopilot/<key>`). `false` keeps them all. |
| `push` | `true` | The commit queue pushes each commit to the store's upstream, when it has one. |
| `commitDelay` | `300` | Seconds of quiet before the queue commits. |
| `parkedRebase` | `10` | Minutes between the server's looks at the parked stories, rebasing the ones behind their trunk. `0` turns the timer off, leaving the Rebase buttons. |
| `parkedPush` | `true` | Those looks push each parked story's branch to its repo's remote, when it has one. A branch the board rebased replaces only the board's own earlier push. |
| `autopilotMerge` | `true` | A story on [autopilot](#autopilot), once wholly done, has its session land its Base on the trunk it was cut from: only a Base the board made (`autopilot/<key>`). `false`: the story stops on its Base and landing it is yours. |
| `autopilotSquash` | `true` | That landing is squashed into one commit whose subject carries the story's key. |
| `autopilotPush` | `false` | The trunk is pushed after that landing. |

Environment variables:

| Variable | What it does |
|---|---|
| `BOARD_COMMIT_DELAY` | Seconds of quiet before a commit. Overrides `commitDelay`. |
| `BOARD_NO_OPEN` | When set, `kandalf serve` doesn't open the browser (like `--no-open`). It doesn't either when its output isn't a terminal. |
| `BOARD_PICKUP_SETTLE` | Seconds a just-started session counts as at work before it shows itself busy (default `90`). |
| `PLANS_APP_REPO`, `PLANS_APP_TRUNK` | Override `app` and `trunk`. |

**Your own working rules.** A `pickup.md` at the top of the store replaces the default rules every session is given (`kandalf/templates/pickup.md`). The default says commit subjects carry the key, and adds a last Gates sub-task, which is unticked again (or joined by a new one) whenever tests run later. `{key}` in the file stands for the tile's key. The rules come after "Tick each sub-task with its commit as it lands." in the session's list, so a first line that's a sentence continues that rule, and each `- ` line is a rule of its own. An empty file adds no rules. What the board reads back (the session line, ticked sub-tasks, `Handoff:`, `Ready for review`) is always asked for.

## Commands

With no `--dir`, `kandalf` uses the store you're in, or the one the current git repo links in under `docs/`, so it works from anywhere in an app checkout or worktree.

```
kandalf init [DIR]          a new store beside this git repo, linked in at docs/plans
                            (--name, --key, --port, --app, --no-app, --pickup, --no-pickup,
                             --hooks, --no-hooks, --example, --yes)
kandalf serve               serve the store's boards (--dir STORE, --port N, --no-open)
kandalf key next            the next free tile key
kandalf key assign          key every tile that has none, oldest first
kandalf commit status       what's queued, and when it will commit
kandalf commit now          commit and push the queue right away
kandalf move KEY COLUMN     put a tile at the top of a column of its board, as a drag does; only the tile's own lines move, never a heading
kandalf check FILE...       would the board open this file view-only? (an old name, plans.md, checks the store's present file) names the first bad line, and a second In flight or Done column
kandalf where               which store, its key, port, app and repo
kandalf attach ID|KEY       open a story's session, or a draft's when the key has no story session (for Claude, `claude attach`; for Copilot or Antigravity, follow it, then `copilot --resume` or `agy --conversation`)
kandalf status KEY          the Status line for a story's session, as the tile's Status button writes it
kandalf agent [NAME]        the agent pickup hands stories to; or switch to claude, copilot or agy (--force)
kandalf repo add PATH       another repo stories can work in (--name NAME, --trunk BRANCH)
kandalf repo list           the store's repos, the main one first
kandalf repo rm NAME        take a repo out of board.json (its docs/plans link stays)
kandalf uninstall           remove the docs/plans link from every repo of the store (the store stays)
kandalf doctor              what works and what doesn't, one line per check
kandalf notes               whether the filing rules agents read are today's (--update: bring them up to date)
kandalf hooks               print the hooks block (--add: put it in the store and link it into the app)
kandalf hook autocommit     the Claude Code hook that queues an edit (reads the call on stdin)
kandalf hook check          the Claude Code hook that flags a file the board would open view-only
```

Run in a terminal, `kandalf init` asks for whatever you don't pass. `--yes` takes the defaults: pickup off and hooks on. With `--pickup`, the agent is `claude` if it's on your PATH, else `copilot` if that is, else `agy` if that is.

## Commits and pushes

You never commit board changes by hand. A change is saved to disk at once and committed later, in the store's own repo.

1. **Every change is queued:** each save, archive and promote the server makes, and, through the hooks below, each Edit/Write of a `.md` file inside a store in Claude Code. The queue is the store's `.git/board-pending.json`.
2. **The commit waits for quiet.** After 5 minutes with no new change (`commitDelay`), everything queued goes in as one commit. Every change restarts the wait.
3. **The subject says what changed overall**, e.g. `board: PLN-26 plan.md → To do, PLN-33 archived`. The body lists each step.
4. **Each commit is pushed** in the background. A failed push is logged in `.git/board-push.log`, and the next push sends everything waiting. A store with no upstream isn't pushed, and `"push": false` commits without pushing.

On start, the server also picks up changes left over from before. A commit takes only the queued paths: anything changed another way (a shell `mv` or `sed`) isn't queued, so commit it yourself or restart the server. A running server keeps the code it started with, so restart it after updating kandalf.

## Hooks

The board's hooks are Claude Code hooks. The Copilot CLI reads them too, and an Antigravity session gets them written into its worktree's `.agents/hooks.json`. They live in the store's `.claude/settings.json`, committed with the rest of it. They're part of the board, not an option: `kandalf init` puts them there, and `kandalf serve` adds them on start to a store that lacks them (as `kandalf hooks --add` does), unless `"hooks": false` is set (`kandalf init --no-hooks` sets it). Nothing is committed to the app:

- **Pickup sessions** start with `claude --settings <store>/.claude/settings.json`, so every worktree gets the hooks without a file of its own.
- **Your own sessions in the app** get them through `.claude/settings.local.json`, a gitignored symlink to the store's file. If the app already has its own `settings.local.json`, the hooks are merged into it and everything else in it is kept.
- **Old hooks** that run `board` (the command's name before it was `kandalf`) do nothing now. `kandalf hooks --add` replaces them in the store and in the app's `settings.local.json`. `kandalf doctor` points out any left in the app's committed `.claude/settings.json`, for you to take out by hand.

`kandalf doctor` says where the hooks are, and `kandalf hooks` prints the block:

```json
"PostToolUse": [{ "matcher": "Edit|Write", "hooks": [
  { "type": "command", "command": "command -v kandalf >/dev/null && kandalf hook autocommit 2>/dev/null || true" },
  { "type": "command", "command": "command -v kandalf >/dev/null || exit 0; kandalf hook check" }
]}]
```

- **`kandalf hook autocommit`** queues an Edit/Write of a `.md` file inside a store for the next batched commit. It ignores everything else and never fails the tool call.
- **`kandalf hook check`** runs after an edit to `build.md`, `plan.md` or `archive/archived.md`. If the board would open the file view-only, or the file has two In flight or two Done columns, it hands the error back to the session that made the edit, so the session fixes the file at once. It needs node.

## Safety

`kandalf serve` listens on 127.0.0.1 only. It answers only requests addressed to `127.0.0.1:<port>` or `localhost:<port>`, and takes changes only from its own page, so another site open in your browser can't use it. Requests with no `Origin` (curl, scripts) are answered.

What it can do on your machine, and the setting for each:

- **Start agent sessions** in your repos, one per tile that lands in In flight. Only with `"pickup": true`, which is off by default. Sessions run in the mode `"permission"` names: by default `auto`, where a session edits files and runs commands without asking and Claude Code's auto-mode checks decide what's allowed. Pick another mode for more stops. A session may change every repo its tile names, but only in worktrees, never in your checkouts, and it's told not to merge or push in any of them.
- **Delete branches, worktrees and sessions** when a story is archived, or once a story merged from the board is in Done, but only ones already in the trunk with nothing uncommitted, and never a session still at work. `"tidy": false` keeps them all.
- **Rebase parked stories' branches** onto their trunk, on a timer and when you press Rebase. Only with pickup on, only in the story's own worktree (never in your checkouts), never while its session is at work or its worktree has uncommitted changes, and a rebase that conflicts is aborted so the branch is as it was. It never fetches or pulls. `"parkedRebase": 0` turns the timer off.
- **Push parked stories' branches** to their repo's remote, at the same looks: only the story's own branch, never the trunk, never while its session is at work. A plain push first; a branch the board rebased replaces its own earlier push only while the remote's branch is still exactly the commit the board pushed (`--force-with-lease` on that commit), so nobody else's commits are replaced. `"parkedPush": false` turns this off.
- **Delete a merged story's branch on its remote**, after a merge from the board: only the story's own branch, never the trunk, and only once git shows that branch is in the remote's trunk as this repo knows it and the remote branch is still where it was checked. Otherwise it stays. `"tidy": false` turns this off with the rest of the tidying.
- **Commit and push the store.** Every board change is committed in the store's own repo and pushed to its upstream, if it has one. `"push": false` commits without pushing.

When it starts, the server says whether pickup is on and, if not, why and how to fix it.

## Platforms and requirements

- Python 3.10 or later, standard library only.
- git.
- node, only for `kandalf check` and the check hook.
- `notify-send` on Linux, for due-date reminders (optional; macOS needs nothing).
- For pickup only, one agent CLI on your PATH:
  - [Claude Code](https://claude.com/claude-code) (`claude`), with `--bg`, `agents --json`, `logs`, `stop` and `rm` (`claude update` brings them), or
  - the [GitHub Copilot CLI](https://github.com/features/copilot/cli) (`copilot`), signed in (`copilot login`), with `-p`, `--session-id`, `--resume`, `--add-dir`, `--name`, `--allow-all-tools` and `--allow-all-paths`, or
  - the [Antigravity CLI](https://antigravity.google/docs) (`agy`), signed in, with `--print`, `--output-format`, `--conversation`, `--add-dir`, `--mode` and `--dangerously-skip-permissions`.
- macOS and Linux. Windows is untested.

## Development

```
bin/kandalf               the command (a script; symlink it onto your PATH)
kandalf/
  cli.py                  the commands
  serve.py, board.html    the server and its page
  tiles.py                reads and edits board markdown: tiles, their attribute lines, the session line, and a
                          snapshot of the Build board, the Plan board and the archive log (index, lineage, In flight tiles)
  pickup.py               hands a tile in In flight to an agent
  autopilot.py            runs a story on autopilot to done: nudges, restarts, merges onto its Base and lands Base on the trunk, each look
  drafts.py               drafts a decision's options: the research doc's reading, the draft's session and worktree
  organize.py             the map's Organize: the stories sorted, the prompt, ORGANIZE.md's reading, the run's session and worktree
  split.py                a card's Split: the story read, the prompt, SPLIT.md's reading, the run (organize's lifecycle, its own slot)
  parked.py               a parked story's branch, rebased onto its trunk with plain git, and the look at every parked story
  jobs.py                 the job ledger: board-pickup.json, locked across processes, and its queries
  agent.py                the agent in use (board.json "agent")
  settings.py             the settings panel's editable board.json keys, checked and written
  claude_code.py          every call to the claude CLI
  copilot_cli.py          every call to the copilot CLI
  agy_cli.py              every call to the agy CLI
  init.py                 kandalf init, kandalf doctor, kandalf agent, kandalf hooks (and --add)
  gitlog.py               the batched commit queue
  renaming.py             the one module that renames a store's boards (plans.md and backlog.md to build.md and plan.md)
  store.py                what a store is, and its board.json
  pln.py                  tile keys
  stamp.py                where a build came from, for the page's corner (setup.py writes it at build time)
  autocommit.py, checkhook.py   the Claude Code hooks
  check.js                does a board file round-trip through the page's parser?
  templates/              starting files for a new store, and the default pickup.md
tile_cases.json         cases for the board grammar: kandalf/tiles.py and board.html each read every one
view_cases.json         cases for the ledger's view of a job and the page's fallback to the same table
test_*.py, test_page.js   the tests (test_parked.py: the parked rebase, against throwaway repos)
```

Run the tests:

```bash
python3 -m unittest discover -p "test_*.py"
node --test test_page.js
```

The two `*_cases.json` files are run by both readers: `test_tiles.py` and `test_jobs.py` on the Python side, `test_page.js` on the page's. A rule that board.html and the server both read gets a case in one of them.

The page's bottom right corner says which kandalf is serving it: `kandalf 1.5.1` for a build of a release's tag with every file committed, else `kandalf 1.5.1+dev` and when it was built, with the commit in its tooltip. `setup.py` stamps an installed copy when it is built; one run from a checkout asks git when the server starts.

To support another agent, `kandalf/claude_code.py`, `kandalf/copilot_cli.py` and `kandalf/agy_cli.py` are the seams: nothing else runs `claude`, `copilot` or `agy`, and its docstring lists the functions another agent's module would provide.

## Licence

MIT, see `LICENSE`. The bundled marked is under its own licence: see `THIRD_PARTY`.
