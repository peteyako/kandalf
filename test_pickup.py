#!/usr/bin/env python3
"""Pickup (pickup.py): a tile that lands in In flight is handed to a background Claude
session, one at a time. No session is started here: a sessions adapter (Fake, or a
pickup.Sessions given the effects a test needs) is passed in.

    python3 -m unittest test_pickup
"""

import contextlib
import io
import json
import os
import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from kandalf import claude_code as agent
from kandalf import agent as agents
from kandalf import copilot_cli
from kandalf import gitlog
from kandalf import init
from kandalf import jobs as ledger
from kandalf import pickup
from kandalf import serve
from kandalf import store as stores
from kandalf import tiles as reader

PLANS = """# Plans

## To do

- [ ] PLN-90 **Waiting.**

## In flight

- [ ] PLN-70 **Dark mode.** The master.
  - [ ] **Agree the scope.**
- [ ] PLN-75 **Theme switch: the `System` option!**
  Part of PLN-70.
- [ ] PLN-80 **On its own.**
- [ ] PLN-81 **Hands off.** No pickup: a session already has this.
- [ ] Unkeyed.

## Done

- [x] PLN-74 **Colour tokens.** Part of PLN-70.
"""


def git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def git_version() -> tuple:
    found = re.search(r"(\d+)\.(\d+)", subprocess.run(["git", "--version"], capture_output=True, text=True).stdout)
    return tuple(int(n) for n in found.groups()) if found else (0, 0)


# A squash or a rebase shows as merged only through `git merge-tree --write-tree`, which git 2.38 brought.
NEEDS_MERGE_TREE = unittest.skipUnless(git_version() >= (2, 38), "needs git 2.38 or newer for git merge-tree --write-tree")


def in_flight(store, text):
    """The In flight tiles of a Build board's text, as pickup is given them: the store's Plan board
    and archive log, if it has them, are read from disk. The boards have the store's own names."""
    files = {store.build: text}
    files.update({n: (store.dir / n).read_text(encoding="utf-8") for n in (store.plan, reader.ARCHIVE_LOG) if (store.dir / n).is_file()})
    return reader.Snapshot(store, files).in_flight()


class Fake(pickup.Sessions):
    """The second sessions adapter: stands in for the claude CLI, records what was started and
    stopped, and says which are live. Any other effect is given as to pickup.Sessions."""

    def __init__(self, **effects):
        self.started, self.resumed, self.switched, self.live, self.idle, self.n = [], [], [], set(), set(), 0
        self.stopped, self.told = [], []  # sessions stopped, and what each resumed one was told
        self.retired, self.retire_fails = [], False  # sessions removed, and whether removing one raises
        self.stays = False  # the agent's list can't be read, or still shows a session after it is removed
        self.copies = False  # a resume comes back under a new id, as the CLI does for a session it says is still running
        self.asking = {}  # {id: "interrupted" or "question"} for an idle session that waits for input
        self.blocked = set()  # sessions the CLI lists as waiting for input mid-turn
        super().__init__(**effects)

    def why(self, sid):
        return self.asking.get(sid)

    def start(self, store, job, again=False, told=None):
        self.n += 1
        sid = f"s{self.n}"
        self.started.append(job["key"] + ("*" if again else ""))
        if told is not None:
            self.told.append(told)
        self.live.add(sid)
        return {"state": "started", "id": sid, "session": sid + "-full"}

    def resume(self, store, job, text=None):
        self.resumed.append(job["session"])
        self.told.append(text)
        if self.copies:
            self.n += 1
            sid = f"s{self.n}"
            self.live.add(sid)
            return {"state": "started", "id": sid, "session": sid + "-full"}
        self.live.add(job["id"])
        self.idle.discard(job["id"])
        return {"state": "started", "id": job["id"], "session": job["session"]}

    def switch(self, store, job, model):
        self.switched.append((job["key"], job["state"], model))
        self.idle.discard(job["id"])
        return {"state": "started", "id": job["id"], "session": job["session"]}

    def sessions(self):
        """{id: "busy" or "idle"} for the sessions that are still there."""
        return {sid: "waiting" if sid in self.blocked else "idle" if sid in self.idle else "busy" for sid in self.live}

    def stop(self, sid):
        self.stopped.append(sid)
        self.live.discard(sid)

    def removed(self, sid):
        if self.retire_fails:
            raise OSError("the agent did not answer")
        if self.stays:
            return False
        self.retired.append(sid)
        return True


# What a session is told today, for a store with no pickup.md: the prompt for a plain job and a
# sub-story job, new and taking over. Pinned byte for byte, so the house rules moving to
# templates/pickup.md changes nothing for a store that has none.
PROMPT_OPENINGS = {
    ("plain", False): """You are picking up PLN-80 "On its own" from the plans Build board: it was just moved to In flight, which is the signal to start developing it.

From /x/plans/build.md, this tile:

- [ ] PLN-80 **On its own.**

You are in a fresh git worktree of the app at /x/app-wt, on branch b-name, cut from main. The plans store is linked in at docs/plans.

Before anything else, check nobody else has this: if the tile already notes a different branch or worktree, or another session is plainly working on it, stop and say so.""",
    ("plain", True): """You are taking over PLN-80 "On its own" on the plans Build board. An earlier Claude session was developing it and has closed; it can't be resumed, so you carry on from what it left.

When it was picked up, this tile read as below. The board has moved on since: read the tile as it is now in /x/plans/build.md, above all its "Handoff:" line and which sub-tasks are ticked.

- [ ] PLN-80 **On its own.**

You are in that session's git worktree of the app at /x/app-wt, on branch b-name (cut from main). The plans store is linked in at docs/plans.

First find where it stopped: `git log main..HEAD`, `git status` and the tile. Uncommitted changes in the worktree are its unfinished work: read them before you keep or drop them. Then carry on from there; don't redo what is done.""",
    ("sub", False): """You are picking up PLN-75 "Theme switch: the System option!" from the plans Build board: it was just moved to In flight, which is the signal to start developing it.

From /x/plans/build.md, this tile, a sub-story of PLN-70, whose tile follows it for you to read. Do only PLN-75: the other sub-stories of PLN-70 have sessions of their own, some at work beside you now:

- [ ] PLN-75 **Theme switch: the `System` option!**
  Part of PLN-70.
- [ ] PLN-70 **Dark mode.** The master.
  - [ ] **Agree the scope.**

You are in a fresh git worktree of the app at /x/app-wt, on branch b-name, cut from main. The plans store is linked in at docs/plans.

Before anything else, check nobody else has this: if the tile already notes a different branch or worktree, or another session is plainly working on it, stop and say so.""",
    ("sub", True): """You are taking over PLN-75 "Theme switch: the System option!" on the plans Build board. An earlier Claude session was developing it and has closed; it can't be resumed, so you carry on from what it left.

When it was picked up, this tile, a sub-story of PLN-70, whose tile follows it for you to read. Do only PLN-75: the other sub-stories of PLN-70 have sessions of their own, some at work beside you now read as below. The board has moved on since: read the tile as it is now in /x/plans/build.md, above all its "Handoff:" line and which sub-tasks are ticked.

- [ ] PLN-75 **Theme switch: the `System` option!**
  Part of PLN-70.
- [ ] PLN-70 **Dark mode.** The master.
  - [ ] **Agree the scope.**

You are in that session's git worktree of the app at /x/app-wt, on branch b-name (cut from main). The plans store is linked in at docs/plans.

First find where it stopped: `git log main..HEAD`, `git status` and the tile. Uncommitted changes in the worktree are its unfinished work: read them before you keep or drop them. Then carry on from there; don't redo what is done.""",
}
PROMPT_TAIL = """

Follow this repo's CLAUDE.md and the filing rules in the header of build.md, the Build board. Read the plan doc the tile links, if it links one.

Keep the tile able to hand the work over. Your session can be closed at any moment, and a new one will have only the tile and this branch to go on:
- Commit as you go, so no finished work lives only in this session.
- Tick each sub-task with its commit as it lands. Commit subjects carry the key, e.g. "... ({key})".
- Ticked sub-tasks must not read as a finished story while its gates still run. If the tile has no sub-task for them, add a last one when you start, `- [ ] **Gates**: lint, the tests for what it changes, and the review`, and tick it only when all of them have passed. A later run of tests or gates (after a rebase, a fix or a reply) is a sub-task too: before you start it, untick that sub-task or add a new unticked one saying what runs, and tick it when it has passed.
- Keep one indented "Handoff:" line on the tile, rewritten after each step: what is done, what you are doing now, what comes next, and anything not yet committed or decided. The board has already noted this session, the branch and the worktree on the tile ("Claude session ..."); leave that line as it is.

When every sub-task is ticked and every gate this repo asks for has passed, mark the story ready: add one indented line to the tile, starting `**Ready for review:**`, with the gate results, how many commits are on the branch, and what the reviewer should look at first. That line is what makes the board outline the tile for review; take it off again if you go back to work on the story. Then stop. Don't merge, don't squash, don't push, and don't move the tile to Done: those are the reviewer's to do."""

TESTS_ALONE = """

Tests: run only the tests that cover what it changes (the test files, packages or tiers its code touches), not the whole suite, and say which ran on its Gates sub-task and its Ready for review line. This stands in for any rule, in pickup.md or CLAUDE.md, that asks for every test tier. The full suite isn't yours to run: it runs nightly, and after a merge from the board when the store or the tile asks for it."""

TESTS_SUB = """

Tests: PLN-75 is a sub-story of PLN-70, so run only the tests that cover what it changes (the test files, packages or tiers its code touches), not the whole suite, and say which ran on its Gates sub-task and its Ready for review line. This stands in for any rule, in pickup.md or CLAUDE.md, that asks for every test tier. The full suite isn't yours to run: it runs nightly, and after a merge from the board when the store or the tile asks for it."""


class Reading(unittest.TestCase):
    def setUp(self):
        self.store = stores.Store(tempfile.mkdtemp())

    def test_a_conversation_with_a_transcript_is_resumable_and_one_without_is_not(self):
        projects = Path(tempfile.mkdtemp())
        (projects / "p").mkdir()
        (projects / "p" / "abc.jsonl").write_text("{}\n", encoding="utf-8")
        with mock.patch.object(agent, "PROJECTS", projects):
            self.assertTrue(agent.resumable("abc"))
            self.assertFalse(agent.resumable("gone"))
            self.assertFalse(agent.resumable("../p/abc"))

    def test_the_transcripts_folder_follows_claude_config_dir(self):
        self.assertEqual(agent.projects_folder({"CLAUDE_CONFIG_DIR": "/x/claude-work"}), Path("/x/claude-work/projects"))
        self.assertEqual(agent.projects_folder({}), Path.home() / ".claude" / "projects")

    def test_a_conversation_is_taken_as_resumable_when_there_is_no_projects_folder(self):
        with mock.patch.object(agent, "PROJECTS", Path(tempfile.mkdtemp()) / "nowhere"):
            self.assertTrue(agent.resumable("abc"))

    def test_an_agent_with_no_check_takes_every_conversation_as_resumable(self):
        with mock.patch.object(agents, "_module", lambda: copilot_cli):
            self.assertTrue(agents.resumable("abc"))

    def test_resume_refuses_a_conversation_that_is_gone(self):
        job = {"key": "PLN-01", "session": "s1-full", "worktree": tempfile.mkdtemp()}
        with mock.patch.object(agents, "resumable", lambda session: False), \
             mock.patch.object(agents, "start", lambda *a, **k: self.fail("the CLI was run")):
            self.assertEqual(pickup.resume(self.store, job, "hello"), {"state": "failed", "error": "its conversation is gone"})

    def test_the_in_flight_tiles_are_the_keyed_ones_in_that_column(self):
        tiles = in_flight(self.store, PLANS)
        self.assertEqual([(t["key"], t["title"], t["parent"]) for t in tiles],
                         [("PLN-70", "Dark mode", None), ("PLN-75", "Theme switch: the System option!", "PLN-70"),
                          ("PLN-80", "On its own", None), ("PLN-81", "Hands off", None)])
        self.assertIn("**Agree the scope.**", tiles[0]["text"])

    def test_a_master_that_arrives_with_sub_stories_gives_each_of_them_a_job_and_takes_none(self):
        jobs = pickup.entered(["PLN-80"], in_flight(self.store, PLANS))
        self.assertEqual([(j["key"], j["master"], j["limit"]) for j in jobs], [("PLN-75", "PLN-70", 2)])
        self.assertIn("PLN-75 **Theme", jobs[0]["text"])
        self.assertIn("**Agree the scope.**", jobs[0]["text"])  # the master's tile, to read

    def test_a_sub_story_that_joins_its_master_in_flight_is_one_of_its_family(self):
        jobs = pickup.entered(["PLN-70", "PLN-80"], in_flight(self.store, PLANS))
        self.assertEqual([(j["key"], j["master"], j["limit"]) for j in jobs], [("PLN-75", "PLN-70", 2)])

    def test_the_master_s_sessions_line_or_the_store_sets_how_many_work_at_once(self):
        family = "## In flight\n\n- [ ] PLN-01 **Master.**\n  Sessions: 3\n" + "".join(f"- [ ] PLN-0{n} **Kid.**\n  Part of PLN-01.\n" for n in (2, 3))
        tiles = in_flight(self.store, family)
        self.assertEqual([(j["key"], j["limit"]) for j in pickup.entered([], tiles)], [("PLN-02", 3), ("PLN-03", 3)])
        plain = in_flight(self.store, family.replace("  Sessions: 3\n", ""))
        self.assertEqual([j["limit"] for j in pickup.entered([], plain, 4)], [4, 4])
        alone = pickup.entered([], in_flight(self.store, "## In flight\n\n- [ ] PLN-01 **Master.**\n"))
        self.assertEqual([(j["key"], j.get("limit")) for j in alone], [("PLN-01", None)])  # no sub-stories: its own job

    def test_no_pickup_on_a_master_covers_its_sub_stories(self):
        family = "## In flight\n\n- [ ] PLN-01 **Master.** No pickup.\n- [ ] PLN-02 **Kid.**\n  Part of PLN-01.\n"
        self.assertEqual(pickup.entered([], in_flight(self.store, family)), [])

    def test_a_tile_that_says_no_pickup_is_left_alone(self):
        self.assertEqual(pickup.entered(["PLN-70", "PLN-75", "PLN-80"], in_flight(self.store, PLANS)), [])

    def test_the_branch_and_worktree_are_named_after_the_tile(self):
        self.store.app = Path("/x/myapp")
        job = {"key": "PLN-75", "title": "Theme switch: the System option!"}
        self.assertEqual(pickup.branch(self.store, job), "pln-75-theme-switch-the-system-option")
        self.assertEqual(pickup.worktree(self.store, job), Path("/x/myapp/.worktrees/pln-75"))

    def test_a_story_runs_on_opus_unless_the_store_or_the_tile_says_otherwise(self):
        self.assertEqual(pickup.model_for(self.store, "- [ ] PLN-01 **One.**\n  The data model: users and teams."), "opus")
        self.assertEqual(pickup.model_for(self.store, "- [ ] PLN-01 **One.**\n  Words.\n  Model: sonnet\n  - [ ] **Step.**"), "sonnet")
        self.assertEqual(pickup.model_for(self.store, "- [ ] PLN-01 **One.**\n  model: `claude-haiku-5-5`."), "claude-haiku-5-5")
        folder = Path(tempfile.mkdtemp())
        (folder / "board.json").write_text(json.dumps({"model": "sonnet"}))
        cheaper = stores.Store(folder)
        self.assertEqual(pickup.model_for(cheaper, "- [ ] PLN-01 **One.**"), "sonnet")
        self.assertEqual(pickup.model_for(cheaper, "- [ ] PLN-01 **One.**\n  Model: opus"), "opus")

    def test_a_job_carries_its_model_to_the_session(self):
        tiles = in_flight(self.store, "## In flight\n\n- [ ] PLN-01 **One.**\n  Model: sonnet\n- [ ] PLN-02 **Two.**\n")
        fake = Fake()
        with contextlib.redirect_stdout(io.StringIO()):
            pickup.tick(self.store, [], sessions=fake)
            pickup.tick(self.store, tiles, sessions=fake)
        self.assertEqual([(j["key"], j["model"]) for j in pickup.load(self.store)["jobs"]], [("PLN-01", "sonnet"), ("PLN-02", "opus")])
        self.assertEqual(pickup.session_args({"key": "PLN-01", "title": "One", "model": "sonnet"}),
                         ["--model", "sonnet", "-n", "PLN-01 One"])
        self.assertEqual(pickup.session_args({"key": "PLN-01", "title": "One"}), ["-n", "PLN-01 One"])  # a job from before models

    def test_the_prompt_carries_the_tile_and_the_rules(self):
        self.store.app = Path("/x/myapp")
        job = pickup.entered([], in_flight(self.store, PLANS))[0]
        text = pickup.prompt(self.store, job, "pln-70-dark-mode", Path("/x/myapp-pln-70"))
        self.assertEqual(job["key"], "PLN-75")
        for part in ("PLN-70", "PLN-75", "**Agree the scope.**", "pln-70-dark-mode", "Don't merge", "**Ready for review:**", "Do only PLN-75"):
            self.assertIn(part, text)

    def test_a_store_without_pickup_md_tells_its_sessions_exactly_what_it_did_before(self):
        st = stores.Store("/x/plans")  # no pickup.md there
        plain = {"key": "PLN-80", "title": "On its own", "with": [], "text": "- [ ] PLN-80 **On its own.**"}
        sub = pickup.entered([], in_flight(st, PLANS))[0]
        for name, job in (("plain", plain), ("sub", sub)):
            for again in (False, True):
                tail = PROMPT_TAIL.replace("\n\nWhen every sub-task", (TESTS_ALONE if name == "plain" else TESTS_SUB) + "\n\nWhen every sub-task")
                want = PROMPT_OPENINGS[(name, again)] + tail.replace("{key}", job["key"])
                self.assertEqual(pickup.prompt(st, job, "b-name", Path("/x/app-wt"), again), want, (name, again))


    def test_a_session_started_on_a_new_names_store_is_told_build_md(self):
        for names, want, other in (("build.md", "build.md", "plans.md"), ("plans.md", "plans.md", "build.md")):
            folder = Path(tempfile.mkdtemp())
            (folder / names).write_text("## In flight\n")
            st = stores.Store(folder)
            job = {"key": "PLN-80", "title": "On its own", "with": [], "text": "- [ ] PLN-80 **On its own.**"}
            for again in (False, True):
                text = pickup.prompt(st, job, "b", Path("/x/wt"), again)
                self.assertIn(str(folder / want), text)
                self.assertIn(f"header of {want}", text)
                self.assertNotIn(other, text)
                self.assertNotIn("backlog.md", text)

    def test_every_story_is_told_to_run_only_the_tests_for_what_it_changes(self):
        st = stores.Store(tempfile.mkdtemp())
        alone = {"key": "PLN-80", "title": "On its own", "with": [], "text": "- [ ] PLN-80 **On its own.**"}
        text = pickup.prompt(st, alone, "b", Path("/x/wt"))
        for part in ("run only the tests that cover what it changes",
                     "stands in for any rule, in pickup.md or CLAUDE.md, that asks for every test tier",
                     "The full suite isn't yours to run: it runs nightly, and after a merge from the board when the store or the tile asks for it"):
            self.assertIn(part, text)
        self.assertNotIn("is a sub-story of", text)

    def test_a_sub_story_is_told_the_same_and_named_as_its_master_s(self):
        st = stores.Store(tempfile.mkdtemp())
        sub = pickup.entered([], in_flight(st, PLANS))[0]
        text = pickup.prompt(st, sub, "b", Path("/x/wt"))
        for part in ("run only the tests that cover what it changes",
                     "stands in for any rule, in pickup.md or CLAUDE.md, that asks for every test tier",
                     "The full suite isn't yours to run",
                     "PLN-75 is a sub-story of PLN-70"):
            self.assertIn(part, text)

    def test_the_default_rules_gate_on_the_tests_for_what_changed(self):
        text = (Path(pickup.__file__).parent / "templates" / "pickup.md").read_text()
        self.assertIn("`- [ ] **Gates**: lint, the tests for what it changes, and the review`", text)
        self.assertNotIn("every test tier", text)

    def test_a_store_that_names_its_pickup_column_has_only_that_column_s_tiles_picked_up(self):
        board = "## In flight\n\n- [ ] PLN-01 **One.**\n\n## building \n\n- [ ] PLN-02 **Two.**\n\n## Doing\n\n- [ ] PLN-03 **Three.**\n"
        self.assertEqual([t["key"] for t in in_flight(self.store, board)], ["PLN-01", "PLN-03"])  # unset: any In flight column
        (self.store.dir / "board.json").write_text(json.dumps({"pickupColumn": " Building"}))
        named = stores.Store(self.store.dir)
        self.assertEqual([t["key"] for t in in_flight(named, board)], ["PLN-02"])
        self.assertFalse(reader.is_pickup_column(named, "In flight"))

    def test_an_in_flight_column_under_another_name_is_still_picked_up(self):
        for name in ("In flight", "in-flight", "Inflight", "In progress", "In Progrees", "In-Progress",
                     "Progress", "Doing", "WIP", "Working", "Underway", "Under way", "Ongoing", "Active", "🚀 In progress"):
            self.assertTrue(reader.is_pickup_column(self.store, name), name)
        for name in ("To do", "Done", "Bugs", "Backlog", "Building", "Not doing", "Inactive", "Ready for review"):
            self.assertFalse(reader.is_pickup_column(self.store, name), name)

    def test_a_done_column_under_another_name_counts_as_done(self):
        for name in ("Done", "Shipped", "Completed", "Finished", "Merged", "Released", "Closed"):
            self.assertTrue(reader.DONE_COL_RE.search(name), name)
        for name in ("Not done", "Undone", "Shipping", "In flight", "To do"):
            self.assertFalse(reader.DONE_COL_RE.search(name), name)

    def test_the_store_s_pickup_md_takes_the_place_of_the_default_rules(self):
        st = stores.Store(tempfile.mkdtemp())
        job = {"key": "PLN-80", "title": "On its own", "with": [], "text": "- [ ] PLN-80 **On its own.**"}
        default = pickup.prompt(st, job, "b", Path("/x/wt"))
        self.assertIn('Commit subjects carry the key, e.g. "... (PLN-80)".', default)
        (st.dir / "pickup.md").write_text("Run `make lint` first; say {key} in each subject, not {KEY} or {} or {0}.\n- Never touch {vendor}/.\n")
        own = pickup.prompt(st, job, "b", Path("/x/wt"))
        self.assertIn("- Tick each sub-task with its commit as it lands. Run `make lint` first; say PLN-80 in each subject, "
                      "not {KEY} or {} or {0}.\n- Never touch {vendor}/.\n- Keep one indented \"Handoff:\" line", own)
        self.assertNotIn("Commit subjects carry the key", own)
        self.assertNotIn("**Gates**", own)
        for kept in ("Claude session ...", "**Ready for review:**", "Tick each sub-task with its commit"):  # what the board reads back
            self.assertIn(kept, own)
        (st.dir / "pickup.md").write_text("- A rule of its own.\n")
        self.assertIn("as it lands.\n- A rule of its own.\n- Keep one", pickup.prompt(st, job, "b", Path("/x/wt")))
        (st.dir / "pickup.md").write_text("\n")  # empty: no house rules
        self.assertIn("as it lands.\n- Keep one indented", pickup.prompt(st, job, "b", Path("/x/wt")))

    def test_the_branch_and_worktree_follow_the_store_s_patterns(self):
        folder = Path(tempfile.mkdtemp())
        (folder / "board.json").write_text(json.dumps({"branch": "feat/{KEY}/{slug}-{x}", "worktree": "../wt/{app}-{key}"}))
        st = stores.Store(folder)
        st.app = Path("/x/y/myapp")
        job = {"key": "PLN-75", "title": "Theme switch"}
        self.assertEqual(pickup.branch(st, job), "feat/PLN-75/theme-switch-{x}")  # an unknown placeholder stays as written
        self.assertEqual(pickup.worktree(st, job), Path("/x/wt/myapp-pln-75"))
        self.assertEqual(pickup.worktree_label(st, pickup.worktree(st, job)), "../wt/myapp-pln-75")
        self.assertEqual(pickup.worktree_label(self.store, "/x/app-pln-70"), "app-pln-70")  # no app: the folder's name
        self.store.app = Path("/x/y/myapp")  # the default: inside the app, named from the app's folder
        self.assertEqual(pickup.worktree_label(self.store, pickup.worktree(self.store, job)), "myapp/.worktrees/pln-75")

    def test_the_server_says_where_a_story_s_worktree_goes(self):
        self.store.app = Path("/x/myapp")
        self.assertEqual(pickup.worktrees_at(self.store), "/x/myapp/.worktrees/{key}")
        self.store.worktree_pattern = "{app}-{key}"
        self.assertEqual(pickup.worktrees_at(self.store), "/x/myapp-{key}")

    def test_a_worktree_pattern_that_leaves_the_app_s_surroundings_or_has_no_key_is_refused(self):
        folder = Path(tempfile.mkdtemp())
        (folder / "app").mkdir()
        refused = []
        for cfg in ({"worktree": "/tmp/{key}"}, {"worktree": "../../{key}"}, {"worktree": "{key}/.."}, {"worktree": "~/{key}"},
                    {"worktree": "wt/{app}"}, {"branch": "work"}):
            (folder / "board.json").write_text(json.dumps({"pickup": True, "app": "app", **cfg}))
            st = stores.Store(folder)
            refused.append(pickup.why_off(st, installed=lambda: True, lacks=lambda: []))
        self.assertTrue(all(why and why.startswith("Pickup is off") for why in refused), refused)
        self.assertIn('"worktree" in board.json (/tmp/{key}) must be a path relative', refused[0])
        self.assertIn('"branch" in board.json (work) has no {key}', refused[-1])
        for fine in ("wt/{app}-{key}", "../wt/{KEY}", "{app}-{key}"):
            (folder / "board.json").write_text(json.dumps({"pickup": True, "app": "app", "worktree": fine}))
            self.assertIsNone(pickup.why_off(stores.Store(folder), installed=lambda: True, lacks=lambda: []), fine)


class Queue(unittest.TestCase):
    def setUp(self):
        self.store = stores.Store(tempfile.mkdtemp())
        self.clock = 1000
        self.noted = []  # what the server was told to write into a tile: (key, model)
        self.fake = Fake(now=lambda: self.clock, announce=lambda store, job: self.noted.append((job["key"], job["model"])))
        quiet = contextlib.redirect_stdout(io.StringIO())  # pickup logs to the console
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def tick(self, text, later=600):
        self.clock += later  # by default, long enough that a session just started has shown itself busy
        return pickup.tick(self.store, in_flight(self.store, text), sessions=self.fake)

    def jobs(self):
        return [(j["key"], j["state"]) for j in pickup.load(self.store)["jobs"]]

    def test_tiles_already_in_flight_when_the_board_first_looks_are_not_picked_up(self):
        self.tick(PLANS)
        self.assertEqual(self.fake.started, [])
        self.assertEqual(self.jobs(), [])

    def test_a_tile_in_flight_with_no_session_when_the_server_starts_is_picked_up(self):
        board = ("## In flight\n\n- [ ] PLN-01 **Fresh.**\n\n- [ ] PLN-02 **Mine.**\n  No pickup.\n\n"
                 "- [ ] PLN-03 **Had one.**\n  Claude session `ab12cd34`: `claude attach ab12cd34`.\n\n## Done\n")
        self.tick(board)  # the first look: all three are someone's
        tiles = in_flight(self.store, board)
        self.assertEqual(pickup.adopt(self.store, tiles), ["PLN-01"])
        self.tick(board)
        self.assertEqual(self.fake.started, ["PLN-01"])
        self.assertEqual(pickup.adopt(self.store, tiles), [])  # it has a job now
        self.assertIn('  PLN-02 "Mine": no session: its tile says No pickup', pickup.startup_report(self.store, tiles, sessions=pickup.Sessions(sessions=lambda: {})))

    def test_a_starred_tile_in_flight_is_picked_up_like_a_dashed_one(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n* [ ] PLN-06 **Starred.**\n")
        self.assertEqual(self.fake.started, ["PLN-06"])

    def test_a_description_quoting_a_session_line_is_not_a_session_on_the_tile(self):
        board = "## In flight\n\n- [ ] PLN-01 **Quotes.**\n  The old Claude session `ab12cd34` is what this replaces.\n"
        self.assertEqual(pickup.adopt(self.store, in_flight(self.store, board)), ["PLN-01"])

    def test_a_tile_in_flight_that_loses_its_no_pickup_is_picked_up(self):
        held = "## In flight\n\n- [ ] PLN-05 **Mine.**\n  No pickup. Rename things.\n\n## Done\n"
        self.tick("## In flight\n\n## Done\n")
        self.tick(held)
        self.tick(held)
        self.assertEqual(self.fake.started, [])
        self.tick(held.replace("No pickup. ", ""))
        self.assertEqual(self.fake.started, ["PLN-05"])

    def test_a_task_in_flight_is_never_picked_up(self):
        out = io.StringIO()
        self.tick("## In flight\n\n## Done\n")
        with contextlib.redirect_stdout(out):
            for _ in range(2):
                self.tick("## In flight\n\n- [ ] PLN-01 **Call the bank.**\n  Task\n\n## Done\n")
        self.assertEqual((self.fake.started, self.jobs()), ([], []))
        self.assertEqual(out.getvalue().count("PLN-01 is in flight but is a task: left alone"), 1)

    def test_a_sub_story_of_a_task_is_never_picked_up(self):
        self.tick("## In flight\n\n## Done\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **Master.**\n  Task\n- [ ] PLN-02 **Kid.**\n  Part of PLN-01.\n\n## Done\n")
        self.assertEqual((self.fake.started, self.jobs()), ([], []))

    def test_a_queued_story_that_becomes_a_task_gives_up_its_place(self):
        self.tick("## In flight\n\n## Done\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n\n## Done\n")
        both = "## In flight\n\n- [ ] PLN-01 **One.**\n- [ ] PLN-02 **Two.**\n%s\n## Done\n"
        self.tick(both % "")
        self.assertEqual(self.jobs(), [("PLN-01", "started"), ("PLN-02", "waiting")])
        self.tick(both.replace("**Two.**\n", "**Two.**\n  Task\n") % "")
        self.assertEqual(self.jobs(), [("PLN-01", "started")])
        self.assertEqual(self.fake.started, ["PLN-01"])

    def test_a_sub_story_of_a_task_outside_in_flight_is_never_picked_up(self):
        (self.store.dir / self.store.plan).write_text("## Ideas\n\n- [ ] PLN-01 **Master.**\n  Task\n", encoding="utf-8")
        self.tick("## In flight\n\n## Done\n")
        board = "## In flight\n\n- [ ] PLN-02 **Kid.**\n  Part of PLN-01.\n\n## Done\n"
        self.tick(board)
        self.assertEqual((self.fake.started, self.jobs()), ([], []))
        tiles = in_flight(self.store, board)
        self.assertEqual(pickup.entered([], tiles), [])
        self.assertIn('  PLN-02 "Kid": no session: it is a task', pickup.startup_report(self.store, tiles, sessions=pickup.Sessions(sessions=lambda: {})))

    def test_a_sub_story_two_levels_below_a_task_outside_in_flight_is_never_picked_up(self):
        (self.store.dir / self.store.plan).write_text("## Ideas\n\n- [ ] PLN-01 **Master.**\n  Task\n", encoding="utf-8")
        self.tick("## In flight\n\n## Done\n")
        board = "## In flight\n\n- [ ] PLN-02 **Kid.**\n  Part of PLN-01.\n- [ ] PLN-03 **Grandkid.**\n  Part of PLN-02.\n\n## Done\n"
        self.tick(board)
        self.assertEqual((self.fake.started, self.jobs()), ([], []))
        tiles = in_flight(self.store, board)
        self.assertEqual(pickup.entered([], tiles), [])
        self.assertEqual(pickup.adopt(self.store, tiles), [])
        report = pickup.startup_report(self.store, tiles, sessions=pickup.Sessions(sessions=lambda: {}))
        self.assertIn('  PLN-03 "Grandkid": no session: it is a task', report)

    def test_a_task_in_flight_is_not_adopted_at_startup(self):
        tiles = in_flight(self.store, "## In flight\n\n- [ ] PLN-01 **Call.**\n  Task\n\n- [ ] PLN-02 **Code.**\n")
        self.assertEqual(pickup.adopt(self.store, tiles), ["PLN-02"])

    def test_a_story_at_work_that_becomes_a_task_carries_on(self):
        self.tick("## In flight\n\n## Done\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n\n## Done\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n  Task\n\n## Done\n")
        self.assertEqual(self.jobs(), [("PLN-01", "started")])

    def test_the_startup_list_says_a_task_has_no_session(self):
        tiles = in_flight(self.store, "## In flight\n\n- [ ] PLN-01 **Call the bank.**\n  Task\n")
        self.assertIn('  PLN-01 "Call the bank": no session: it is a task', pickup.startup_report(self.store, tiles, sessions=pickup.Sessions(sessions=lambda: {})))

    def test_a_tile_that_lands_in_flight_is_started_at_once(self):
        self.tick(PLANS)
        self.tick(PLANS.replace("## In flight\n", "## In flight\n\n- [ ] PLN-90 **Waiting.**").replace("## To do\n\n- [ ] PLN-90 **Waiting.**\n", "## To do\n"))
        self.assertEqual(self.fake.started, ["PLN-90"])
        self.assertEqual(self.jobs(), [("PLN-90", "started")])

    def test_a_tile_that_seems_to_arrive_again_keeps_the_session_it_has(self):
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n\n## Done\n"
        self.tick("## In flight\n\n## Done\n")
        self.tick(one)
        self.tick("## In flight\n", later=10)  # half a board, read while its session was still new
        self.tick(one)
        self.assertEqual(self.fake.started, ["PLN-01"])
        self.assertEqual(self.jobs(), [("PLN-01", "started")])

    def test_a_tile_that_left_and_comes_back_after_its_session_ended_is_picked_up_afresh(self):
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n\n## Done\n"
        self.tick("## In flight\n\n## Done\n")
        self.tick(one)
        self.fake.idle.add("s1")
        self.tick("## In flight\n\n## Done\n")
        self.tick(one)
        self.assertEqual(self.fake.started, ["PLN-01", "PLN-01"])

    def test_a_master_s_sub_stories_run_two_at_a_time(self):
        kids = "".join(f"- [ ] PLN-0{n} **Kid {n}.**\n  Part of PLN-01.\n" for n in (2, 3, 4))
        family = "## In flight\n\n- [ ] PLN-01 **Master.**\n" + kids + "\n## Done\n"
        self.tick("## In flight\n\n## Done\n")
        state = self.tick(family)
        self.assertEqual(self.jobs(), [("PLN-02", "started"), ("PLN-03", "started"), ("PLN-04", "waiting")])
        self.assertEqual(state["jobs"][2]["behind"], "PLN-02")
        self.fake.idle.add("s1")  # the first one finished its turn
        self.tick(family)
        self.assertEqual(self.jobs(), [("PLN-02", "idle"), ("PLN-03", "started"), ("PLN-04", "started")])

    def test_a_master_whose_last_sub_story_leaves_in_flight_is_picked_up(self):
        master = "- [ ] PLN-01 **Master.**\n  - [ ] **The map**\n"
        kid = lambda n: f"- [ ] PLN-0{n} **Kid {n}.**\n  Part of PLN-01.\n"
        self.tick("## In flight\n\n## Done\n")
        self.tick("## In flight\n\n" + master + kid(2) + kid(3) + "\n## Done\n")
        self.fake.idle.update({"s1", "s2"})
        self.tick("## In flight\n\n" + master + kid(3) + "\n## Done\n\n" + kid(2))
        self.assertEqual(self.fake.started, ["PLN-02", "PLN-03"])  # PLN-03 is still in flight: the master waits
        self.tick("## In flight\n\n" + master + "\n## Done\n\n" + kid(2) + kid(3))
        self.assertEqual(self.fake.started, ["PLN-02", "PLN-03", "PLN-01"])

    def test_a_sub_story_keeps_the_model_it_took_from_its_master(self):
        family = "## In flight\n\n- [ ] PLN-01 **Master.**\n  Model: sonnet\n- [ ] PLN-02 **Kid.**\n  Part of PLN-01.\n"
        self.tick("## In flight\n")
        self.tick(family)
        self.tick(family)
        self.assertEqual([j["model"] for j in pickup.load(self.store)["jobs"]], ["sonnet"])
        self.assertEqual(self.fake.switched, [])

    def test_a_second_tile_waits_for_the_first_session_to_end(self):
        empty = "## In flight\n\n## Done\n"
        self.tick(empty)
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n\n## Done\n")
        both = "## In flight\n\n- [ ] PLN-01 **One.**\n- [ ] PLN-02 **Two.**\n\n## Done\n"
        state = self.tick(both)
        self.assertEqual(self.jobs(), [("PLN-01", "started"), ("PLN-02", "waiting")])
        self.assertEqual(state["jobs"][1]["behind"], "PLN-01")
        self.fake.idle.add("s1")  # the first session finished its turn
        self.tick(both)
        self.assertEqual(self.fake.started, ["PLN-01", "PLN-02"])
        self.assertEqual(self.jobs(), [("PLN-01", "idle"), ("PLN-02", "started")])

    def test_an_idle_session_that_goes_back_to_work_is_live_again(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.fake.idle.add("s1")
        self.tick(one)
        self.assertEqual(self.jobs(), [("PLN-01", "idle")])
        self.fake.idle.clear()
        self.tick(one)
        self.assertEqual(self.jobs(), [("PLN-01", "started")])

    def test_an_idle_session_that_waits_for_input_says_so_until_it_is_at_work_again(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.fake.idle.add("s1")
        self.tick(one)
        self.assertIsNone(pickup.load(self.store)["jobs"][0].get("waiting"))  # it just finished its turn
        self.fake.asking["s1"] = "question"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.tick(one)
        self.assertEqual(pickup.load(self.store)["jobs"][0]["waiting"], "question")
        self.assertIn("PLN-01 session s1 is waiting for your input (it asked a question)", out.getvalue())
        self.fake.idle.clear()
        self.tick(one)
        self.assertNotIn("waiting", pickup.load(self.store)["jobs"][0])

    def test_a_tile_that_says_it_is_ready_for_review_is_marked_and_said_once(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.assertFalse(pickup.load(self.store)["jobs"][0].get("ready"))
        ready = one + "  **Ready for review:** gates green.\n"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.tick(ready)
            self.tick(ready)
        self.assertTrue(pickup.load(self.store)["jobs"][0]["ready"])
        self.assertEqual(out.getvalue().count("PLN-01 is ready for review: gates green."), 1)
        self.tick(one)  # work went on: the line was taken off
        self.assertFalse(pickup.load(self.store)["jobs"][0].get("ready"))

    def test_a_session_that_is_no_longer_there_is_lost_and_the_next_tile_goes(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.fake.live.clear()  # stopped, closed or removed
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n- [ ] PLN-02 **Two.**\n")
        self.assertEqual(self.jobs(), [("PLN-01", "lost"), ("PLN-02", "started")])

    def test_an_idle_or_lost_job_is_closed_once_its_tile_leaves_in_flight(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.fake.idle.add("s1")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.tick("## In flight\n\n## Done\n\n- [x] PLN-01 **One.**\n")
        self.assertEqual(self.jobs(), [("PLN-01", "ended")])

    def test_a_job_an_older_board_closed_while_its_tile_is_still_in_flight_is_looked_at_again(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        state = pickup.load(self.store)
        state["jobs"][0]["state"] = "ended"  # as the first version of pickup left a stopped session
        pickup.save(self.store, state)
        self.fake.live.clear()
        self.tick(one)
        self.assertEqual(self.jobs(), [("PLN-01", "lost")])

    def test_changing_a_tile_s_model_in_flight_moves_its_session_to_that_model(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n  Model: sonnet\n")
        self.assertEqual(self.fake.switched, [("PLN-01", "started", "sonnet")])
        job = pickup.load(self.store)["jobs"][0]
        self.assertEqual((job["state"], job["model"]), ("started", "sonnet"))
        self.assertEqual(self.noted, [("PLN-01", "opus"), ("PLN-01", "sonnet")])  # the tile's session line follows
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n  Model: sonnet\n")
        self.assertEqual(len(self.fake.switched), 1)  # once

    def test_an_idle_session_is_switched_too_and_a_lost_or_queued_one_just_takes_the_model(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.fake.idle.add("s1")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n- [ ] PLN-02 **Two.**\n- [ ] PLN-03 **Three.**\n")
        self.assertEqual(self.jobs(), [("PLN-01", "idle"), ("PLN-02", "started"), ("PLN-03", "waiting")])
        self.fake.live.discard("s2")  # PLN-02's session is lost
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n  Model: haiku\n- [ ] PLN-02 **Two.**\n  Model: haiku\n- [ ] PLN-03 **Three.**\n  Model: haiku\n")
        self.assertEqual(self.fake.switched, [("PLN-01", "idle", "haiku")])
        self.assertEqual({j["key"]: j["model"] for j in pickup.load(self.store)["jobs"]},
                         {"PLN-01": "haiku", "PLN-02": "haiku", "PLN-03": "haiku"})

    def test_a_job_from_before_models_is_not_switched_when_the_board_first_sees_it(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        state = pickup.load(self.store)
        del state["jobs"][0]["model"]
        pickup.save(self.store, state)
        self.tick(one)
        self.assertEqual(self.fake.switched, [])
        self.assertEqual(pickup.load(self.store)["jobs"][0]["model"], "opus")

    def test_a_switch_that_fails_leaves_the_session_as_it_was_and_is_not_tried_again(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.fake.switch = lambda store, job, model: {"state": "failed", "error": "no"}
        changed = "## In flight\n\n- [ ] PLN-01 **One.**\n  Model: sonnet\n"
        self.tick(changed)
        job = pickup.load(self.store)["jobs"][0]
        self.assertEqual((job["state"], job["model"], job["id"]), ("started", "sonnet", "s1"))

    def restart(self, key):
        return pickup.restart(self.store, key, sessions=self.fake)

    def test_restart_resumes_the_same_session(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.fake.idle.add("s1")  # interrupted: it sits idle
        self.tick(one)
        self.assertTrue(self.restart("PLN-01"))
        self.assertEqual((self.fake.resumed, self.fake.started), (["s1-full"], ["PLN-01"]))
        self.assertEqual(self.jobs(), [("PLN-01", "started")])

    def test_restart_starts_afresh_in_the_same_worktree_when_the_session_cannot_be_resumed(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.fake.live.clear()
        self.tick(one)
        self.assertEqual(self.jobs(), [("PLN-01", "lost")])
        self.fake.resume = lambda store, job, text=None: {"state": "failed", "error": "no such conversation"}
        self.assertTrue(self.restart("PLN-01"))
        self.assertEqual(self.fake.started, ["PLN-01", "PLN-01*"])  # the second with the restart prompt
        job = pickup.load(self.store)["jobs"][0]
        self.assertEqual((job["state"], job["id"]), ("started", "s2"))

    def test_restart_is_only_for_a_session_that_stopped(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.assertFalse(self.restart("PLN-01"))  # it is at work
        self.assertFalse(self.restart("PLN-09"))  # never picked up

    def nudge(self, key):
        return pickup.restart(self.store, key, sessions=self.fake, nudge=True)

    def test_continue_stops_a_session_at_work_and_resumes_it_told_to_carry_on(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.assertTrue(self.nudge("PLN-01"))
        self.assertEqual((self.fake.stopped, self.fake.resumed), (["s1"], ["s1-full"]))
        self.assertIn("looked stuck", self.fake.told[0])
        self.assertIn("PLN-01", self.fake.told[0])
        self.assertEqual(self.jobs(), [("PLN-01", "started")])

    def test_continue_stops_an_idle_session_that_waits_for_input_before_resuming_it(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.fake.idle.add("s1")
        self.fake.asking["s1"] = "question"
        self.tick(one)
        self.assertTrue(self.nudge("PLN-01"))
        self.assertEqual((self.fake.stopped, self.fake.resumed), (["s1"], ["s1-full"]))
        self.assertNotIn("waiting", pickup.load(self.store)["jobs"][0])

    def test_continue_on_a_lost_session_resumes_it_without_stopping_anything(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.fake.live.clear()
        self.tick(one)
        self.assertTrue(self.nudge("PLN-01"))
        self.assertEqual((self.fake.stopped, self.fake.resumed), ([], ["s1-full"]))
        self.assertEqual(self.fake.told, [None])  # told it was restarted (RESUME), not that it looked stuck

    def test_continue_starts_a_new_session_when_the_stuck_one_cannot_be_resumed(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.fake.resume = lambda store, job, text=None: {"state": "failed", "error": "no such conversation"}
        self.assertTrue(self.nudge("PLN-01"))
        self.assertEqual((self.fake.stopped, self.fake.started), (["s1"], ["PLN-01", "PLN-01*"]))

    def test_continue_that_cannot_stop_the_session_leaves_it_as_it_was(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        def stuck(sid):
            raise OSError("claude stop hung")
        self.fake.stop = stuck
        self.assertFalse(pickup.restart(self.store, "PLN-01", sessions=self.fake, nudge=True))
        self.assertEqual((self.fake.resumed, self.jobs()), ([], [("PLN-01", "started")]))

    def test_continue_is_only_for_a_tile_the_board_started_a_session_for(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.assertFalse(self.nudge("PLN-09"))
        self.assertEqual(self.fake.stopped, [])

    def pause(self, key, resume=None):
        with mock.patch.object(self.fake, "resume", resume or self.fake.resume):  # for this call only
            return pickup.pause(self.store, key, sessions=self.fake)

    def job(self, key="PLN-01"):
        return next(j for j in reversed(pickup.load(self.store)["jobs"]) if j["key"] == key)

    def test_pause_stops_a_session_at_work_and_has_it_write_its_handoff_and_stop(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.assertTrue(self.pause("PLN-01"))
        self.assertEqual((self.fake.stopped, self.fake.resumed), (["s1"], ["s1-full"]))
        self.assertIn("Pause", self.fake.told[0])
        self.assertIn('"Handoff:" line in full', self.fake.told[0])
        self.assertEqual((self.job()["state"], self.job().get("pausing")), ("started", True))

    def test_a_pausing_session_that_stops_is_paused_and_the_next_tile_starts(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        both = "## In flight\n\n- [ ] PLN-01 **One.**\n- [ ] PLN-02 **Two.**\n"
        self.tick(both)
        self.pause("PLN-01")
        self.tick(both)  # still writing its handoff: PLN-02 waits
        self.assertEqual(self.jobs(), [("PLN-01", "started"), ("PLN-02", "waiting")])
        self.fake.idle.add("s1")  # done: it stopped
        self.tick(both)
        self.assertEqual(self.jobs(), [("PLN-01", "paused"), ("PLN-02", "started")])
        self.assertNotIn("pausing", self.job())

    def test_a_paused_tile_is_left_alone_until_continue_has_a_new_session_take_over(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.pause("PLN-01")
        self.fake.live.clear()  # its session closed after the handoff
        self.tick(one)
        self.tick(one)
        self.assertEqual((self.jobs(), self.fake.started), ([("PLN-01", "paused")], ["PLN-01"]))
        self.assertTrue(self.nudge("PLN-01"))
        self.assertEqual(self.fake.started, ["PLN-01", "PLN-01*"])  # a new session, told it takes over
        self.assertEqual(self.fake.resumed, ["s1-full"])  # only the handoff turn: the old conversation isn't resumed
        self.assertEqual((self.job()["state"], self.job()["id"]), ("started", "s2"))

    def test_pause_is_only_for_a_session_at_work(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.fake.idle.add("s1")
        self.tick(one)
        self.assertFalse(self.pause("PLN-01"))  # idle
        self.assertFalse(self.pause("PLN-09"))  # never picked up
        self.assertEqual(self.fake.stopped, [])

    def test_a_session_that_cannot_be_told_to_write_its_handoff_is_paused_at_once(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.assertTrue(self.pause("PLN-01", resume=lambda store, job, text=None: {"state": "failed", "error": "no such conversation"}))
        self.assertEqual(self.jobs(), [("PLN-01", "paused")])

    def test_pause_that_cannot_stop_the_session_leaves_it_at_work(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        def stuck(sid):
            raise OSError("claude stop hung")
        self.fake.stop = stuck
        self.assertFalse(pickup.pause(self.store, "PLN-01", sessions=self.fake))
        self.assertEqual((self.fake.resumed, self.jobs()), ([], [("PLN-01", "started")]))

    def test_pause_on_a_session_still_writing_its_handoff_stops_it_now(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.pause("PLN-01")
        self.assertTrue(self.pause("PLN-01"))  # it hung on its handoff: Pause now
        self.assertEqual((self.fake.stopped, self.fake.resumed), (["s1", "s1"], ["s1-full"]))
        self.assertEqual(self.jobs(), [("PLN-01", "paused")])
        self.assertNotIn("pausing", self.job())

    def test_a_model_change_while_it_writes_its_handoff_waits_for_the_take_over(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.pause("PLN-01")
        sonnet = "## In flight\n\n- [ ] PLN-01 **One.**\n  Model: sonnet\n"
        self.tick(sonnet)
        self.assertEqual(self.fake.switched, [])  # not resumed with "carry on" over the pause
        self.assertTrue(self.job().get("pausing"))
        self.fake.idle.add("s1")
        self.tick(sonnet)
        self.assertTrue(self.nudge("PLN-01"))
        self.assertEqual((self.fake.started, self.job()["model"]), (["PLN-01", "PLN-01*"], "sonnet"))

    def test_a_paused_story_is_taken_over_with_the_repos_its_tile_names_now(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.pause("PLN-01", resume=lambda store, job, text=None: {"state": "failed"})
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n  Repos: api, web\n")
        self.assertEqual(self.job()["want"], ["api", "web"])
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.assertNotIn("want", self.job())

    def test_a_paused_tile_back_in_flight_queues_behind_those_already_waiting(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-03 **Three.**\n")
        self.pause("PLN-03", resume=lambda store, job, text=None: {"state": "failed"})
        away = "## To do\n\n- [ ] PLN-03 **Three.**\n\n## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(away)
        self.tick(away.replace("- [ ] PLN-01 **One.**\n", "- [ ] PLN-01 **One.**\n- [ ] PLN-02 **Two.**\n"))
        back = "## In flight\n\n- [ ] PLN-01 **One.**\n- [ ] PLN-02 **Two.**\n- [ ] PLN-03 **Three.**\n"
        self.tick(back)
        self.fake.idle.add("s2")  # PLN-01 finishes its turn
        self.tick(back)
        self.assertEqual(self.fake.started, ["PLN-03", "PLN-01", "PLN-02"])  # PLN-02 queued first, so it goes first
        self.assertEqual(dict(self.jobs())["PLN-03"], "waiting")

    def test_an_archived_paused_story_is_done_with(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.pause("PLN-01", resume=lambda store, job, text=None: {"state": "failed"})
        serve.tidy_archived(self.store, ["- [x] PLN-01 **One.**"])
        self.assertEqual(self.jobs(), [("PLN-01", "ended")])

    def test_a_paused_job_is_remembered_however_many_jobs_come_after_it(self):
        paused = {"key": "PLN-01", "title": "One", "state": "paused", "id": "s1"}
        ended = [{"key": f"PLN-{n:02}", "title": "x", "state": "ended"} for n in range(2, 2 + pickup.KEEP + 5)]
        pickup.save(self.store, {"inflight": [], "jobs": [paused, *ended]})
        jobs = pickup.load(self.store)["jobs"]
        self.assertEqual((jobs[0]["key"], len(jobs)), ("PLN-01", pickup.KEEP + 1))

    def test_a_session_the_cli_says_is_blocked_on_input_is_waiting_for_you_not_working(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.fake.blocked.add("s1")
        self.tick(one)
        self.assertEqual((self.job()["state"], self.job()["waiting"]), ("idle", "question"))
        self.fake.blocked.clear()  # answered in the terminal: at work again
        self.tick(one)
        self.assertEqual(self.job()["state"], "started")
        self.assertNotIn("waiting", self.job())

    def test_the_next_queued_tile_starts_when_the_one_at_work_stops_to_wait_for_input(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        three = "## In flight\n\n- [ ] PLN-01 **One.**\n- [ ] PLN-02 **Two.**\n- [ ] PLN-03 **Three.**\n"
        self.tick(three)
        self.assertEqual(self.jobs(), [("PLN-01", "started"), ("PLN-02", "waiting"), ("PLN-03", "waiting")])
        self.fake.blocked.add("s1")  # PLN-01 asks a question mid-turn
        self.tick(three)
        self.assertEqual(self.jobs(), [("PLN-01", "idle"), ("PLN-02", "started"), ("PLN-03", "waiting")])
        self.fake.blocked.clear()  # answered: PLN-01 is at work again, beside PLN-02
        self.tick(three)
        self.assertEqual(self.jobs(), [("PLN-01", "started"), ("PLN-02", "started"), ("PLN-03", "waiting")])
        self.fake.idle.add("s2")
        self.fake.asking["s2"] = "question"  # PLN-02 ends its turn on a question; PLN-01 still works, so PLN-03 waits
        self.tick(three)
        self.assertEqual(self.jobs(), [("PLN-01", "started"), ("PLN-02", "idle"), ("PLN-03", "waiting")])

    def test_a_store_s_parallel_setting_is_how_many_tiles_on_their_own_work_at_once(self):
        (self.store.dir / "board.json").write_text(json.dumps({"parallel": 2}))
        self.store = stores.Store(self.store.dir)
        self.assertEqual((self.store.parallel, stores.Store(tempfile.mkdtemp()).parallel), (2, 1))
        self.tick("## In flight\n")
        three = "## In flight\n\n- [ ] PLN-01 **One.**\n- [ ] PLN-02 **Two.**\n- [ ] PLN-03 **Three.**\n"
        self.tick(three)
        self.assertEqual(self.jobs(), [("PLN-01", "started"), ("PLN-02", "started"), ("PLN-03", "waiting")])
        self.fake.idle.add("s1")
        self.tick(three)
        self.assertEqual(self.jobs(), [("PLN-01", "idle"), ("PLN-02", "started"), ("PLN-03", "started")])

    def test_the_session_list_reads_waiting_and_blocked_as_waiting(self):
        listed = [{"kind": "background", "id": "a", "status": "busy"}, {"kind": "background", "id": "b", "status": "idle", "state": "done"},
                  {"kind": "background", "id": "c", "status": "waiting", "state": "blocked", "waitingFor": "input needed"},
                  {"kind": "background", "id": "d", "state": "blocked"}, {"kind": "background", "id": "e"}]
        with mock.patch.object(agent, "_agents", lambda *flags: listed):
            self.assertEqual(agent.sessions(), {"a": "busy", "b": "idle", "c": "waiting", "d": "waiting"})

    def test_a_story_s_merge_runs_the_full_suite_only_when_asked(self):
        job = {"key": "PLN-01", "branch": "b", "worktree": "/x/app", "ready": True}
        told = pickup.reply_text(self.store, job, "", ["merge", "push"])
        self.assertNotIn("Full suite", told)
        told = pickup.reply_text(self.store, job, "", ["merge", "push"],
                                 snap=reader.Snapshot(self.store, {"build.md": "## In flight\n\n- [ ] PLN-01 **One.**\n  Tests: full\n"}))
        self.assertIn("Run the full suite on main, every test tier this repo has", told)
        self.assertIn("- [ ] **Full suite** on main", told)
        at = [told.index(w) for w in ("fast-forward main to it", "Run the full suite on main", "Then push main")]
        self.assertEqual(at, sorted(at))

    def reply(self, key, text, resume=None, actions=()):
        with mock.patch.object(self.fake, "resume", resume or self.fake.resume):  # for this call only
            return pickup.reply(self.store, key, text, actions, sessions=self.fake)

    def test_a_reply_goes_into_the_session_that_waits_for_input(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.fake.idle.add("s1")
        self.fake.asking["s1"] = "question"
        self.tick(one)
        self.assertIsNone(self.reply("PLN-01", "  Use the blue one.\n"))
        self.assertEqual((self.fake.stopped, self.fake.resumed), (["s1"], ["s1-full"]))
        self.assertIn("Use the blue one.", self.fake.told[0])
        self.assertIn("PLN-01", self.fake.told[0])
        self.assertEqual(self.jobs(), [("PLN-01", "started")])
        self.assertNotIn("waiting", self.job())

    def test_a_reply_to_a_story_ready_for_review_goes_to_its_session(self):
        self.tick("## In flight\n")
        ready = "## In flight\n\n- [ ] PLN-01 **One.**\n  **Ready for review:** gates green.\n"
        self.tick(ready)
        self.fake.idle.add("s1")
        self.tick(ready)
        self.assertTrue(self.job()["ready"])
        self.assertIsNone(self.reply("PLN-01", "Rename the helper, then it's good."))
        self.assertIn("Rename the helper", self.fake.told[0])
        self.assertIn("Ready for review", self.fake.told[0])  # told what to do with the line

    def test_a_review_reply_can_tell_it_to_squash_merge_and_push_in_that_order(self):
        self.tick("## In flight\n")
        ready = "## In flight\n\n- [ ] PLN-01 **One.**\n  **Ready for review:** gates green.\n"
        self.tick(ready)
        self.fake.idle.add("s1")
        self.tick(ready)
        self.assertIsNone(self.reply("PLN-01", "", actions=["push", "squash", "merge"]))  # no words needed
        told = self.fake.told[0]
        steps = [told.index(w) for w in ("`git merge-base main HEAD`", "fast-forward main to it", "Then push main")]
        self.assertEqual(steps, sorted(steps))
        self.assertLess(told.index("Rebase the branch onto main"), told.index("squash the commits"))  # never squash against an old main
        self.assertIn("no merge commit", told)
        self.assertIn('take the "Ready for review" line off', told)
        self.assertIn("move the tile to the top of Done", told)  # merged with nothing outstanding: the story is closed
        self.assertIn("by running `kandalf move KEY COLUMN`", told)  # the board moves it, so no heading is dragged along
        self.assertIn("leave the tile where it is", told)  # something outstanding: it stays, and says what
        self.assertNotIn("Don't move the tile to Done", told)
        self.assertIn("for these steps, now", told)
        self.assertIn("untick its Gates sub-task or add a new unticked one", told)  # a re-run after the rebase shows on the tile
        self.fake.idle.add("s1")
        self.tick(ready)
        self.assertIsNone(self.reply("PLN-01", "", actions=["push"]))  # pushing alone pushes the branch
        self.assertIn("Push the branch", self.fake.told[-1])
        self.assertNotIn("squash the commits", self.fake.told[-1])
        self.assertIn('keep the "Ready for review" line', self.fake.told[-1])  # still not merged: still for review
        self.assertIn("Don't move the tile to Done", self.fake.told[-1])
        self.assertIn("not an action", self.reply("PLN-01", "", actions=["deploy"]))

    def test_every_reply_says_a_run_of_tests_is_an_unticked_sub_task_while_it_runs(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.assertIsNone(self.reply("PLN-01", "fix the header"))  # at work: interrupted
        self.fake.idle.add("s1")
        self.tick(one)
        self.assertIsNone(self.reply("PLN-01", "and the footer"))  # idle: a plain reply
        for told in self.fake.told:
            self.assertIn("untick its Gates sub-task or add a new unticked one", told)

    def test_a_reply_goes_by_the_tile_index_it_is_given(self):
        self.tick("## In flight\n")
        family = "## In flight\n\n- [ ] PLN-02 **Master.**\n- [ ] PLN-01 **One.**\n  Part of PLN-02.\n"
        self.tick(family)
        self.fake.idle.add("s1")
        self.tick(family)
        snap = reader.Snapshot(self.store, {"build.md": family.replace("**Master.**\n", "**Master.**\n  Tests: full\n")})
        self.assertIsNone(pickup.reply(self.store, "PLN-01", "", ["merge"], sessions=self.fake, snap=snap))
        self.assertIn("Run the full suite on main", self.fake.told[-1])

    def test_a_session_told_to_merge_that_moves_its_tile_to_done_is_left_to_finish(self):
        self.tick("## In flight\n")
        ready = "## In flight\n\n- [ ] PLN-01 **One.**\n  **Ready for review:** gates green.\n"
        self.tick(ready)
        self.fake.idle.add("s1")
        self.tick(ready)
        self.assertIsNone(self.reply("PLN-01", "", actions=["merge"]))
        done = "## In flight\n\n## Done\n\n- [x] PLN-01 **One.**\n"
        self.tick(done)  # at work still, writing its last lines: not stopped to write a handoff
        self.assertEqual((self.fake.stopped, self.job()["state"], self.job().get("pausing")), (["s1"], "started", None))
        self.fake.idle.add("s1")
        self.tick(done)
        self.assertEqual(self.jobs(), [("PLN-01", "ended")])

    def test_a_merged_story_left_in_flight_is_paused_again_if_its_tile_is_moved_out_later(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.fake.idle.add("s1")
        self.tick(one)
        self.assertIsNone(self.reply("PLN-01", "", actions=["merge"]))
        self.fake.idle.add("s1")
        self.tick(one)  # it merged, found something outstanding and stopped with the tile where it was
        self.assertIsNone(self.reply("PLN-01", "finish the last sub-task"))
        self.tick("## To do\n\n- [ ] PLN-01 **One.**\n\n## In flight\n")
        self.assertEqual((self.fake.stopped[-1], self.job().get("pausing")), ("s1", True))
        self.assertIn('"Handoff:" line in full', self.fake.told[-1])

    def test_words_and_ticked_steps_go_words_first_and_a_plain_reply_withholds_the_steps(self):
        st = stores.Store(tempfile.mkdtemp())
        job = {"key": "PLN-01", "branch": "b", "worktree": "/x/app", "ready": True}
        both = pickup.reply_text(st, job, "Rename the helper.", ["merge"])
        self.assertLess(both.index("Rename the helper."), both.index("First do what they wrote"))
        self.assertLess(both.index("First do what they wrote"), both.index("fast-forward"))
        plain = pickup.reply_text(st, job, "Rename the helper.")
        self.assertIn("Don't squash, merge or push", plain)

    FAMILY_BOARD = ("## In flight\n\n- [ ] PLN-70 **Dark mode.**\n- [ ] PLN-75 **Switch.**\n  Part of PLN-70.\n"
                    "- [ ] PLN-76 **Tokens.**\n  Part of PLN-70.\n- [ ] PLN-77 **Docs.**\n  Part of PLN-70.\n"
                    "- [ ] PLN-78 **Inner.**\n  Part of PLN-70.\n- [ ] PLN-79 **Inner part.**\n  Part of PLN-78.\n"
                    "\n## Done\n\n- [x] PLN-74 **Colours.**\n  Part of PLN-70.\n")

    def test_the_sub_stories_still_to_merge_are_the_unfinished_ones_below_its_master_but_umbrellas(self):
        st = stores.Store(tempfile.mkdtemp())
        snap = reader.Snapshot(st, {"build.md": self.FAMILY_BOARD})
        job = {"key": "PLN-75", "master": "PLN-70"}
        self.assertEqual(pickup.still_to_merge(st, job, snap), ["PLN-76", "PLN-77", "PLN-79"])  # not PLN-74 (done) nor PLN-78 (an umbrella)
        last = ("## In flight\n\n- [ ] PLN-70 **Dark mode.**\n- [ ] PLN-75 **Switch.**\n  Part of PLN-70.\n- [ ] PLN-78 **Inner.**\n  Part of PLN-70.\n"
                "\n## Done\n\n- [x] PLN-74 **C.** Part of PLN-70.\n- [x] PLN-76 **T.** Part of PLN-70.\n- [x] PLN-77 **D.** Part of PLN-70.\n"
                "- [x] PLN-79 **I.** Part of PLN-78.\n")
        self.assertEqual(pickup.still_to_merge(st, job, reader.Snapshot(st, {"build.md": last})), [])
        self.assertIsNone(pickup.still_to_merge(st, {"key": "PLN-80"}, snap))  # not a sub-story
        self.assertIsNone(pickup.still_to_merge(st, job, None))  # no index to go by

    def test_a_sub_story_whose_master_is_archived_runs_the_full_suite_on_its_own_tile(self):
        st = stores.Store(tempfile.mkdtemp())
        job = {"key": "PLN-80", "of": "PLN-41", "branch": "b", "worktree": "/x/app", "ready": True}
        snap = reader.Snapshot(st, {
            "build.md": "## In flight\n\n- [ ] PLN-80 **S.**\n  Part of PLN-41.\n  Tests: full\n",
            "archive/archived.md": "# Archived plans\n\n## Archived\n\n- [x] PLN-41 **M.**\n  Tests: full\n"})
        told = pickup.reply_text(st, job, "", ["merge"], snap=snap)
        self.assertIn("It is a sub-task on PLN-80's tile", told)
        self.assertNotIn("PLN-41", told)

    def test_a_master_in_a_done_column_still_owns_the_full_suite(self):
        st = stores.Store(tempfile.mkdtemp())
        job = {"key": "PLN-80", "of": "PLN-41", "branch": "b", "worktree": "/x/app", "ready": True}
        board = ("## In flight\n\n- [ ] PLN-80 **S.**\n  Part of PLN-41.\n{more}\n## Done\n\n- [x] PLN-41 **M.**\n  Tests: full\n")
        last = reader.Snapshot(st, {"build.md": board.format(more="")})
        self.assertIn("It is a sub-task on PLN-41's tile", pickup.reply_text(st, job, "", ["merge"], snap=last))
        early = reader.Snapshot(st, {"build.md": board.format(more="- [ ] PLN-81 **T.**\n  Part of PLN-41.\n")})
        self.assertIn("waits for the last of PLN-41's sub-stories to merge, and PLN-81 is still to",
                      pickup.reply_text(st, job, "", ["merge"], snap=early))

    def test_a_sub_story_s_merge_runs_the_full_suite_only_when_it_is_the_last_and_asked(self):
        st = stores.Store(tempfile.mkdtemp())
        (st.dir / "board.json").write_text(json.dumps({"fullSuiteOnMerge": True}))
        st = stores.Store(st.dir)
        job = {"key": "PLN-75", "master": "PLN-70", "branch": "b", "worktree": "/x/app", "ready": True}
        board = "## In flight\n\n- [ ] PLN-70 **M.**\n- [ ] PLN-75 **S.**\n  Part of PLN-70.\n{more}\n## Done\n\n- [x] PLN-74 **C.**\n  Part of PLN-70.\n"
        done = reader.Snapshot(st, {"build.md": board.format(more="")})
        told = pickup.reply_text(st, job, "", ["squash", "merge", "push"], snap=done)
        at = [told.index(w) for w in ("fast-forward main to it", "Run the full suite on main", "Then push main")]
        self.assertEqual(at, sorted(at))
        self.assertIn("add `- [ ] **Full suite** on main` there", told)  # a sub-task on PLN-70's tile
        self.assertIn("stop before any step after it", told)  # a red suite isn't pushed
        left = reader.Snapshot(st, {"build.md": board.format(more="- [ ] PLN-76 **T.**\n  Part of PLN-70.\n")})
        told = pickup.reply_text(st, job, "", ["merge"], snap=left)
        self.assertNotIn("Run the full suite", told)
        self.assertIn("waits for the last of PLN-70's sub-stories to merge, and PLN-76 is still to", told)
        told = pickup.reply_text(st, job, "", ["merge"])  # no snapshot: the session checks the board itself
        self.assertIn("If every other sub-story of PLN-70 is in Done or archived", told)
        self.assertNotIn("Run the full suite", pickup.reply_text(st, job, "", ["squash"], snap=done))  # not merged yet
        off = stores.Store(tempfile.mkdtemp())  # neither the store nor the master's tile asks
        self.assertNotIn("uite", pickup.reply_text(off, job, "", ["merge"], snap=done))
        self.assertNotIn("uite", pickup.reply_text(off, job, "", ["merge"], snap=left))
        asks = lambda more: reader.Snapshot(off, {"build.md": board.format(more=more).replace("**M.**\n", "**M.**\n  Tests: full\n")})
        self.assertIn("Run the full suite on main", pickup.reply_text(off, job, "", ["merge"], snap=asks("")))  # the tile asks
        self.assertIn("waits for the last", pickup.reply_text(off, job, "", ["merge"], snap=asks("- [ ] PLN-76 **T.**\n  Part of PLN-70.\n")))

    def test_the_nearest_tests_line_decides_and_the_store_s_setting_is_the_fallback(self):
        st = stores.Store(tempfile.mkdtemp())
        board = lambda master, sub: f"## In flight\n\n- [ ] PLN-70 **M.**\n{master}- [ ] PLN-75 **S.**\n  Part of PLN-70.\n{sub}"
        snap = lambda store, master="", sub="": reader.Snapshot(store, {"build.md": board(master, sub)})
        full, affected = "  Tests: full\n", "  Tests: affected\n"
        self.assertTrue(pickup.full_suite_on_merge(st, "PLN-75", snap(st, master=full)))
        self.assertFalse(pickup.full_suite_on_merge(st, "PLN-75", snap(st, master=full, sub=affected)))
        self.assertFalse(pickup.full_suite_on_merge(st, "PLN-75", snap(st)))
        self.assertFalse(pickup.full_suite_on_merge(st, "PLN-75", None))
        (st.dir / "board.json").write_text(json.dumps({"fullSuiteOnMerge": True}))
        on = stores.Store(st.dir)
        self.assertTrue(pickup.full_suite_on_merge(on, "PLN-75", snap(on)))
        self.assertTrue(pickup.full_suite_on_merge(on, "PLN-75", None))
        self.assertFalse(pickup.full_suite_on_merge(on, "PLN-75", snap(on, sub=affected)))

    def test_a_story_in_two_repos_runs_the_full_suite_in_each(self):
        st = stores.Store(tempfile.mkdtemp())
        job = {"key": "PLN-01", "branch": "b", "ready": True,
               "repos": [{"name": "api", "worktree": "/x/api-wt", "trunk": "dev"}, {"name": "web", "worktree": "/x/web-wt", "trunk": "main"}]}
        told = pickup.reply_text(st, job, "", ["merge"], snap=reader.Snapshot(st, {"build.md": "## In flight\n\n- [ ] PLN-01 **A.**\n  Tests: full\n"}))
        self.assertIn("- [ ] **Full suite** on api dev", told)
        self.assertIn("- [ ] **Full suite** on web main", told)

    def test_steps_for_a_story_in_several_repos_name_each_repo_and_its_trunk(self):
        st = stores.Store(tempfile.mkdtemp())
        job = {"key": "PLN-01", "branch": "b", "ready": True,
               "repos": [{"name": "api", "worktree": "/x/api-wt", "trunk": "dev"}, {"name": "web", "worktree": "/x/web-wt", "trunk": "main"}]}
        told = pickup.reply_text(st, job, "", ["squash", "merge", "push"])
        self.assertIn("in every repo this story works in", told)
        self.assertIn("api (trunk dev, worktree /x/api-wt)", told)
        self.assertIn("web (trunk main, worktree /x/web-wt)", told)
        self.assertIn("Then push the trunk.", told)

    def test_a_reply_that_stopped_an_idle_session_but_could_not_resume_it_leaves_it_gone(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.fake.idle.add("s1")
        self.fake.asking["s1"] = "question"
        self.tick(one)
        with mock.patch.object(self.fake, "start", lambda store, job, again=False, told=None: {"state": "failed", "error": "no worktree"}):
            why = self.reply("PLN-01", "hello", resume=lambda store, job, text=None: {"state": "failed", "error": "no such conversation"})
        self.assertIn("Continue", why)
        self.assertEqual(self.jobs(), [("PLN-01", "lost")])

    def test_a_reply_whose_conversation_is_gone_is_taken_over_by_a_new_session(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.fake.live.clear()
        self.tick(one)
        why = self.reply("PLN-01", "hello", resume=lambda store, job, text=None: {"state": "failed", "error": "its conversation is gone"})
        self.assertIsNone(why)
        self.assertEqual(self.fake.started, ["PLN-01", "PLN-01*"])
        self.assertIn("hello", self.fake.told[-1])
        self.assertEqual(self.jobs(), [("PLN-01", "started")])

    def test_a_reply_whose_take_over_cannot_start_either_is_not_sent(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.fake.idle.add("s1")
        self.tick(one)
        with mock.patch.object(self.fake, "start", lambda store, job, again=False, told=None: {"state": "failed", "error": "no worktree"}):
            why = self.reply("PLN-01", "hello", resume=lambda store, job, text=None: {"state": "failed", "error": "its conversation is gone"})
        self.assertIn("not sent", why)
        self.assertEqual(self.jobs(), [("PLN-01", "lost")])

    def test_a_reply_to_a_gone_session_resumes_it_without_stopping_anything(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.fake.live.clear()
        self.tick(one)
        self.assertIsNone(self.reply("PLN-01", "Carry on with the tests."))
        self.assertEqual((self.fake.stopped, self.fake.resumed), ([], ["s1-full"]))

    def test_a_message_to_a_session_at_work_interrupts_it_and_it_carries_on_after(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.assertIsNone(self.reply("PLN-01", "Leave the CSS alone."))
        self.assertEqual((self.fake.stopped, self.fake.resumed), (["s1"], ["s1-full"]))
        told = self.fake.told[0]
        self.assertIn("interrupted", told)
        self.assertIn("Leave the CSS alone.", told)
        self.assertIn("carry on", told)
        self.assertEqual(self.jobs(), [("PLN-01", "started")])

    def test_no_message_goes_to_a_paused_or_pausing_story(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.pause("PLN-01")
        self.assertIn("pausing", self.reply("PLN-01", "hello"))
        self.pause("PLN-01")  # Pause now
        self.assertIn("paused", self.reply("PLN-01", "hello"))
        self.assertEqual(self.fake.resumed, ["s1-full"])  # only the handoff turn

    def test_a_close_reply_closes_a_story_with_nothing_to_merge_without_squashing_or_merging(self):
        self.tick("## In flight\n")
        ready = "## In flight\n\n- [ ] PLN-01 **Master.**\n  **Ready for review:** the sub-stories are merged.\n"
        self.tick(ready)
        self.fake.idle.add("s1")
        self.tick(ready)
        self.assertIsNone(self.reply("PLN-01", "", actions=["close"]))
        told = self.fake.told[0]
        self.assertIn("There is nothing to merge", told)
        self.assertIn("Don't squash, merge or push", told)
        self.assertIn('Take the "Ready for review" line off', told)
        self.assertIn("move the tile to the top of Done", told)
        self.assertNotIn("Rebase the branch", told)
        self.assertTrue(self.job().get("closing"))  # it may move its own tile to Done

    def test_a_reply_is_refused_when_it_says_nothing(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.fake.idle.add("s1")
        self.tick(one)
        self.assertIn("empty", self.reply("PLN-01", "  \n "))
        self.assertIn("no session", self.reply("PLN-09", "hello"))
        self.assertEqual((self.fake.stopped, self.fake.resumed), ([], []))

    def test_a_reply_that_cannot_reach_the_conversation_says_so_and_leaves_the_session(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.fake.live.clear()
        self.tick(one)
        with mock.patch.object(self.fake, "start", lambda store, job, again=False, told=None: {"state": "failed", "error": "no worktree"}):
            why = self.reply("PLN-01", "hello", resume=lambda store, job, text=None: {"state": "failed", "error": "no such conversation"})
        self.assertIn("not sent: no worktree", why)
        self.assertEqual(self.jobs(), [("PLN-01", "lost")])

    def test_a_paused_story_can_be_queued_again_and_is_taken_over_in_its_turn(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.pause("PLN-01", resume=lambda store, job, text=None: {"state": "failed"})
        both = "## In flight\n\n- [ ] PLN-01 **One.**\n- [ ] PLN-02 **Two.**\n"
        self.tick(both)  # PLN-02 takes the slot
        self.assertTrue(pickup.requeue(self.store, "PLN-01", sessions=self.fake))
        self.assertEqual(self.jobs(), [("PLN-02", "started"), ("PLN-01", "waiting")])
        self.assertFalse(pickup.requeue(self.store, "PLN-01", sessions=self.fake))  # queued already
        self.assertFalse(pickup.requeue(self.store, "PLN-02", sessions=self.fake))  # at work, not paused
        self.tick(both)
        self.assertEqual(self.fake.started, ["PLN-01", "PLN-02"])  # still waits its turn
        self.fake.idle.add("s2")
        self.tick(both)
        self.assertEqual(self.fake.started, ["PLN-01", "PLN-02", "PLN-01*"])  # taken over from its handoff
        self.assertEqual(dict(self.jobs())["PLN-01"], "started")

    def test_a_tile_moved_out_of_in_flight_while_at_work_is_paused_as_the_button_does(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        todo = "## To do\n\n- [ ] PLN-01 **One.**\n\n## In flight\n"
        self.tick(todo)
        self.assertEqual((self.fake.stopped, self.fake.resumed), (["s1"], ["s1-full"]))
        self.assertIn('"Handoff:" line in full', self.fake.told[0])
        self.assertEqual((self.job()["state"], self.job().get("pausing")), ("started", True))
        self.fake.idle.add("s1")
        self.tick(todo)
        self.assertEqual(self.jobs(), [("PLN-01", "paused")])
        self.tick(todo)  # and it stays paused out there
        self.assertEqual((self.jobs(), self.fake.stopped), ([("PLN-01", "paused")], ["s1"]))

    def test_a_paused_tile_moved_back_into_in_flight_is_taken_over_by_a_new_session(self):
        self.tick("## In flight\n")
        one = "## In flight\n\n- [ ] PLN-01 **One.**\n"
        self.tick(one)
        self.tick("## To do\n\n- [ ] PLN-01 **One.**\n\n## In flight\n")
        self.fake.idle.add("s1")
        self.tick("## To do\n\n- [ ] PLN-01 **One.**\n\n## In flight\n")
        self.tick(one)
        self.assertEqual(self.fake.started, ["PLN-01", "PLN-01*"])  # a new session, told it takes over
        self.assertEqual(self.fake.resumed, ["s1-full"])  # only the handoff turn
        self.assertEqual((self.jobs(), self.job()["id"]), ([("PLN-01", "started")], "s2"))

    def test_a_paused_tile_moved_back_in_waits_its_turn_and_stays_paused_if_it_leaves_first(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.pause("PLN-01")
        self.fake.idle.add("s1")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.tick("## In flight\n\n- [ ] PLN-02 **Two.**\n\n## To do\n\n- [ ] PLN-01 **One.**\n")  # PLN-02 at work, PLN-01 out
        both = "## In flight\n\n- [ ] PLN-01 **One.**\n- [ ] PLN-02 **Two.**\n"
        self.tick(both)
        self.assertEqual(self.jobs(), [("PLN-02", "started"), ("PLN-01", "waiting")])  # at the back of the queue
        self.tick("## In flight\n\n- [ ] PLN-02 **Two.**\n\n## To do\n\n- [ ] PLN-01 **One.**\n")
        self.assertEqual(self.jobs(), [("PLN-02", "started"), ("PLN-01", "paused")])
        self.assertEqual(self.job()["id"], "s1")  # its session and worktree are kept

    def test_a_sub_story_picked_up_alone_is_given_its_master_s_tile_from_wherever_it_sits(self):
        st = stores.Store(tempfile.mkdtemp())
        (st.dir / "plan.md").write_text("## Feature\n\n- [ ] PLN-01 **Grand plan.**\n  The [charter](https://example.com/charter).\n")
        board = ("## To do\n\n- [ ] PLN-02 **Ladder look.**\n  Part of PLN-01. From the [design canvas](https://example.com/canvas).\n  No pickup. Model: haiku\n"
                 "\n## In flight\n\n- [ ] PLN-03 **Session page.**\n  Part of PLN-02.\n- [ ] PLN-04 **On its own.**\n")
        tiles = in_flight(st, board)
        sub_story, alone = tiles
        self.assertEqual(sub_story["of"], "PLN-02")
        self.assertIn("design canvas", sub_story["context"])
        self.assertIn("charter", sub_story["context"])  # the master's own master, on the backlog
        self.assertNotIn("context", alone)
        job = pickup.entered([], tiles)[0]  # the master's No pickup and Model lines don't reach it: it isn't in flight
        self.assertEqual((job["key"], job.get("master"), job["of"]), ("PLN-03", None, "PLN-02"))
        self.assertEqual(pickup.model_for(st, job["text"]), st.model)
        text = pickup.prompt(st, job, "b-name", Path("/x/app-wt"))
        self.assertIn("a sub-story of PLN-02, whose tile follows it for you to read", text)
        self.assertIn("https://example.com/canvas", text)
        self.assertIn("Do only PLN-03", text)

    def test_a_new_session_on_a_paused_story_is_told_it_was_paused_and_to_go_by_the_handoff(self):
        st = stores.Store("/x/plans")
        job = {"key": "PLN-80", "title": "On its own", "with": [], "text": "- [ ] PLN-80 **On its own.**"}
        text = pickup.prompt(st, job, "b-name", Path("/x/app-wt"), "paused")
        self.assertIn("was paused from the board", text)
        self.assertIn('"Handoff:" line', text)
        self.assertNotIn("can't be resumed", text)

    def test_a_session_just_started_counts_as_live_before_it_shows_busy(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.fake.live.clear()  # not listed as busy yet
        both = "## In flight\n\n- [ ] PLN-01 **One.**\n- [ ] PLN-02 **Two.**\n"
        self.tick(both, later=5)
        self.assertEqual(self.jobs(), [("PLN-01", "started"), ("PLN-02", "waiting")])
        self.tick(both, later=pickup.SETTLE)
        self.assertEqual(self.jobs(), [("PLN-01", "lost"), ("PLN-02", "started")])

    def test_a_waiting_tile_can_be_started_in_parallel(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n- [ ] PLN-02 **Two.**\n")
        self.assertTrue(pickup.start_now(self.store, "PLN-02", sessions=self.fake))
        self.assertEqual(self.jobs(), [("PLN-01", "started"), ("PLN-02", "started")])
        self.assertFalse(pickup.start_now(self.store, "PLN-02", sessions=self.fake))  # nothing waiting

    def test_the_console_says_what_was_picked_up_queued_and_ended(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.tick("## In flight\n")
            self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
            both = "## In flight\n\n- [ ] PLN-01 **One.**\n- [ ] PLN-02 **Two.**\n"
            self.tick(both)
            self.fake.live.clear()
            self.tick(both)
        lines = [line.split(" ", 2)[2] for line in out.getvalue().splitlines()]  # after the date and time
        self.assertEqual(lines, [
            'pickup: PLN-01 "One" picked up: session s1 (kandalf attach s1)',
            'pickup: PLN-02 "Two" queued behind PLN-01',
            "pickup: PLN-01 session s1 is gone (stopped, closed or removed): Continue is on its tile",
            'pickup: PLN-02 "Two" picked up: session s2 (kandalf attach s2)'])

    def test_the_console_says_why_a_start_failed(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.tick("## In flight\n")
            pickup.tick(self.store, in_flight(self.store, "## In flight\n\n- [ ] PLN-01 **One.**\n"),
                        sessions=pickup.Sessions(start=lambda store, job: {"state": "failed", "error": "no claude"}, sessions=self.fake.sessions))
        self.assertIn('pickup: PLN-01 "One" could not be started: no claude', out.getvalue())

    def test_a_waiting_tile_moved_out_of_in_flight_is_dropped(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n- [ ] PLN-02 **Two.**\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.assertEqual(self.jobs(), [("PLN-01", "started")])

    def test_when_the_sessions_cannot_be_listed_nothing_more_is_started(self):
        self.tick("## In flight\n")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.fake.sessions = lambda: None
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n- [ ] PLN-02 **Two.**\n")
        self.assertEqual(self.jobs(), [("PLN-01", "started"), ("PLN-02", "waiting")])

    def test_a_start_that_fails_is_kept_with_its_error_and_the_next_one_goes(self):
        def broken(store, job):
            return {"state": "failed", "error": "no claude"}
        self.tick("## In flight\n")
        pickup.tick(self.store, in_flight(self.store, "## In flight\n\n- [ ] PLN-01 **One.**\n"),
                    sessions=pickup.Sessions(start=broken, sessions=self.fake.sessions))
        self.assertEqual(pickup.load(self.store)["jobs"][0]["error"], "no claude")
        self.tick("## In flight\n\n- [ ] PLN-01 **One.**\n- [ ] PLN-02 **Two.**\n")
        self.assertEqual(self.jobs(), [("PLN-01", "failed"), ("PLN-02", "started")])


class Parked(unittest.TestCase):
    """A story whose tile is in the Parked column keeps its job, is never started on its own, and is replied to where it is."""

    ONE = "- [ ] PLN-01 **One.**\n"
    TWO = "- [ ] PLN-02 **Two.**\n"
    LINE = "  Claude session `ab12cd34`: `claude attach ab12cd34`. Branch `pln-01-one`, worktree `.worktrees/pln-01`.\n"

    def setUp(self):
        top = Path(tempfile.mkdtemp()).resolve()
        (top / "app").mkdir()
        (top / "plans").mkdir()
        (top / "plans" / "board.json").write_text(json.dumps({"app": "../app", "trunk": "dev"}))
        self.store = stores.Store(top / "plans")
        self.clock = 1000
        self.fake = Fake(now=lambda: self.clock)
        quiet = contextlib.redirect_stdout(io.StringIO())  # pickup logs to the console
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        self.tick("")

    def board(self, flying="", parked="", done=""):
        return f"## In flight\n\n{flying}\n## Parked\n\n{parked}\n## Done\n\n{done}"

    def tick(self, flying="", parked="", done="", later=600):
        self.clock += later
        snap = reader.Snapshot(self.store, {self.store.build: self.board(flying, parked, done)})
        return pickup.tick(self.store, snap.in_flight(), parked=snap.parked(), sessions=self.fake, snap=snap)

    def jobs(self):
        return [(j["key"], j["state"]) for j in pickup.load(self.store)["jobs"]]

    def job(self, key="PLN-01"):
        return next(j for j in reversed(pickup.load(self.store)["jobs"]) if j["key"] == key)

    def at_work(self):
        self.tick(self.ONE)
        self.assertEqual(self.jobs(), [("PLN-01", "started")])

    def idle_and_parked(self):
        """The story parked from idle: its handoff written, its session removed, so it rests paused."""
        self.at_work()
        self.fake.idle.add("s1")
        self.tick(parked=self.ONE)
        self.fake.idle.add("s1")  # it wrote its handoff and stopped
        self.tick(parked=self.ONE)
        self.assertEqual(self.jobs(), [("PLN-01", "paused")])

    def waiting_and_parked(self):
        """A parked story a reply started, whose session is then at work: busy."""
        self.idle_and_parked()
        self.assertIsNone(pickup.reply(self.store, "PLN-01", "carry on", sessions=self.fake))

    def keep(self, key, repos):
        with ledger.Ledger(self.store).change() as state:
            state["parked"][key] = repos

    def rebased_at(self, **extra):
        return {"app": {"result": "rebased", "why": "", "files": [], "behind": 2, "trunk": "dev", "tip": "abc", "at": 5, "rebased": 5, **extra}}

    def test_the_summary_carries_where_each_parked_branch_stands(self):
        self.idle_and_parked()
        held = self.rebased_at()
        self.keep("PLN-01", held)
        got = pickup.summary(self.store, sessions=self.fake)
        self.assertEqual(got["parked"], {"PLN-01": held})
        self.assertTrue(next(j for j in got["jobs"] if j["key"] == "PLN-01")["parked"])

    def test_resolve_sends_the_parked_storys_session_in_to_rebase(self):
        self.idle_and_parked()
        self.keep("PLN-01", self.rebased_at(result="conflicts", files=["a.txt", "b.txt"]))
        self.assertIsNone(pickup.resolve(self.store, "PLN-01", sessions=self.fake))
        told = self.fake.told[-1]
        for part in ("Rebase the branch onto dev", "a.txt, b.txt", "do not merge or push"):
            self.assertIn(part, told)

    def test_a_reply_that_stopped_a_session_and_could_not_be_sent_says_what_brings_it_back(self):
        failed = {"state": "failed", "error": "no agent"}
        for where in ("flying", "parked"):
            with self.subTest(where=where):
                self.setUp()
                self.at_work()
                self.fake.idle.add("s1")
                self.tick(self.ONE)
                if where == "parked":  # a reply started a session on the parked story, which stopped on a question
                    self.tick(parked=self.ONE)
                    self.fake.idle.add("s1")
                    self.tick(parked=self.ONE)
                    self.assertIsNone(pickup.reply(self.store, "PLN-01", "carry on", sessions=self.fake))
                    self.fake.idle.add("s2")
                    self.fake.asking["s2"] = "question"
                    self.tick(parked=self.ONE)
                    self.assertEqual(self.jobs(), [("PLN-01", "idle")])
                self.fake.resume = self.fake.start = lambda *a, **kw: failed
                said = pickup.reply(self.store, "PLN-01", "carry on", sessions=self.fake)
                self.assertEqual(self.jobs(), [("PLN-01", "lost")])
                self.assertEqual(said, "not sent: no agent. Its session was stopped to take the reply; "
                                 + ("a reply from its card tries again" if where == "parked" else "Continue on its tile resumes it"))

    def test_resolve_is_refused_while_the_storys_session_is_at_work(self):
        self.waiting_and_parked()
        stopped = list(self.fake.stopped)
        self.assertEqual(pickup.resolve(self.store, "PLN-01", sessions=self.fake), "PLN-01's session is at work: wait for it to stop")
        self.assertEqual(self.fake.stopped, stopped)

    def test_resolve_is_refused_for_a_story_that_isnt_parked(self):
        self.at_work()
        self.assertEqual(pickup.resolve(self.store, "PLN-01", sessions=self.fake), "PLN-01 isn't parked")
        self.assertEqual(pickup.resolve(self.store, "PLN-09", sessions=self.fake), "PLN-09 isn't parked")

    def test_a_merge_after_the_board_rebased_asks_for_the_storys_tests_first(self):
        self.idle_and_parked()
        self.keep("PLN-01", self.rebased_at())
        with ledger.Ledger(self.store).change() as state:
            next(j for j in state["jobs"] if j["key"] == "PLN-01")["rebased"] = 5
        told = pickup.reply_text(self.store, self.job(), "", ["merge"])
        self.assertIn("The board rebased this branch onto dev while it was parked, after its gates ran: "
                      "run the tests for what PLN-01 changes before you fast-forward dev.", told)

    def test_a_merge_reply_remembers_a_rebase_after_the_story_left_parked(self):
        self.idle_and_parked()
        with ledger.Ledger(self.store).change() as state:
            next(j for j in state["jobs"] if j["key"] == "PLN-01")["rebased"] = 5
            state["parked"].clear()
        told = pickup.reply_text(self.store, self.job(), "", ["merge"])
        self.assertIn("The board rebased this branch onto dev", told)

    def test_a_merge_with_no_rebase_since_parking_says_nothing_of_it(self):
        self.idle_and_parked()
        self.keep("PLN-01", self.rebased_at(result="current", rebased=None))
        self.assertNotIn("The board rebased", pickup.reply_text(self.store, self.job(), "", ["merge"]))
        self.assertNotIn("The board rebased", pickup.reply_text(self.store, self.job(), "", ["squash"]))

    def test_an_idle_story_that_is_parked_writes_its_handoff_and_loses_its_session(self):
        self.at_work()
        self.fake.idle.add("s1")
        self.tick(parked=self.ONE)
        self.assertEqual((self.fake.stopped, self.job().get("pausing"), self.job()["parked"]), (["s1"], True, True))
        self.assertEqual(self.fake.resumed, ["s1-full"])
        for word in ("parked", "Handoff"):
            self.assertIn(word, self.fake.told[-1])
        self.assertEqual(self.fake.retired, [])  # not before it has stopped
        self.fake.idle.add("s1")
        self.tick(parked=self.ONE)
        job = self.job()
        self.assertEqual((self.jobs(), job["parked"], job.get("retired"), self.fake.retired), ([("PLN-01", "paused")], True, True, ["s1"]))

    def test_a_session_waiting_on_a_question_whose_tile_is_parked_puts_the_question_in_its_handoff(self):
        self.at_work()
        self.fake.idle.add("s1")
        self.fake.asking["s1"] = "question"
        self.tick(self.ONE)
        self.assertEqual(self.job()["waiting"], "question")
        self.tick(parked=self.ONE)
        self.assertEqual((self.fake.stopped, self.job().get("pausing")), (["s1"], True))
        self.assertIn("If you were waiting on an answer from the person, put the question in the handoff", self.fake.told[-1])

    def test_a_session_at_work_whose_tile_is_parked_writes_its_handoff_and_loses_its_session(self):
        self.at_work()
        self.tick(parked=self.ONE)
        self.assertEqual((self.fake.stopped, self.job().get("pausing"), self.fake.retired), (["s1"], True, []))
        self.assertIn("Handoff", self.fake.told[-1])
        self.fake.idle.add("s1")  # it wrote its handoff and stopped
        self.tick(parked=self.ONE)
        self.assertEqual((self.jobs(), self.job()["parked"], self.fake.retired), ([("PLN-01", "paused")], True, ["s1"]))

    def test_a_session_resumed_under_a_new_id_for_its_handoff_is_removed_with_the_one_it_replaced(self):
        self.at_work()
        self.fake.copies = True
        self.tick(parked=self.ONE)
        self.assertEqual((self.job()["id"], self.job()["earlier"], self.fake.retired), ("s2", ["s1"], []))
        self.fake.idle.add("s2")  # the copy wrote the handoff and stopped
        self.tick(parked=self.ONE)
        job = self.job()
        self.assertEqual((job.get("retired"), sorted(self.fake.retired), job.get("earlier")), (True, ["s1", "s2"], None))
        self.tick(parked=self.ONE)
        self.assertEqual(sorted(self.fake.retired), ["s1", "s2"])  # each only once

    def test_an_earlier_session_that_cannot_be_removed_keeps_the_story_from_counting_as_removed(self):
        self.at_work()
        self.fake.copies = True
        self.tick(parked=self.ONE)
        self.fake.idle.add("s2")
        self.fake.stays = True
        self.tick(parked=self.ONE)
        self.assertEqual((self.job().get("retired"), self.job()["earlier"]), (None, ["s1"]))
        self.fake.stays = False
        self.tick(parked=self.ONE)
        self.assertEqual((self.job().get("retired"), sorted(self.fake.retired)), (True, ["s1", "s2"]))

    def test_a_gone_session_whose_tile_is_parked_is_paused_with_the_handoff_it_has(self):
        self.at_work()
        self.fake.live.discard("s1")
        self.tick(self.ONE)
        self.assertEqual(self.jobs(), [("PLN-01", "lost")])
        self.tick(parked=self.ONE)
        self.assertEqual((self.jobs(), self.job()["parked"], self.fake.resumed, self.fake.retired), ([("PLN-01", "paused")], True, [], ["s1"]))

    def test_a_session_that_cannot_be_resumed_for_the_handoff_is_paused_and_removed(self):
        self.at_work()
        self.fake.idle.add("s1")
        self.tick(self.ONE)
        with ledger.Ledger(self.store).change() as state:
            state["jobs"][0].pop("session")
        self.tick(parked=self.ONE)
        self.assertEqual((self.jobs(), self.job()["parked"], self.fake.resumed, self.fake.retired), ([("PLN-01", "paused")], True, [], ["s1"]))

    def test_a_parked_storys_session_is_removed_only_once(self):
        self.idle_and_parked()
        self.tick(parked=self.ONE)
        self.tick(parked=self.ONE)
        self.assertEqual(self.fake.retired, ["s1"])

    def test_a_retire_that_fails_is_tried_again_at_the_next_look(self):
        self.fake.retire_fails = True
        self.at_work()
        self.tick(parked=self.ONE)
        self.fake.idle.add("s1")
        self.tick(parked=self.ONE)
        self.assertEqual((self.jobs(), self.job().get("retired"), self.fake.retired), ([("PLN-01", "paused")], None, []))
        self.fake.retire_fails = False
        self.tick(parked=self.ONE)
        self.assertEqual((self.job().get("retired"), self.fake.retired), (True, ["s1"]))

    def test_a_session_that_is_still_on_the_list_is_not_marked_removed_and_is_tried_again(self):
        self.fake.stays = True
        self.at_work()
        self.tick(parked=self.ONE)
        self.fake.idle.add("s1")
        self.tick(parked=self.ONE)
        self.assertEqual((self.jobs(), self.job().get("retired"), self.fake.retired), ([("PLN-01", "paused")], None, []))
        self.tick(parked=self.ONE)
        self.assertNotIn("retired", self.job())
        self.fake.stays = False
        self.tick(parked=self.ONE)
        self.assertEqual((self.job().get("retired"), self.fake.retired), (True, ["s1"]))

    def test_a_removal_that_cannot_be_done_is_said_once(self):
        self.fake.stays = True
        self.at_work()
        self.tick(parked=self.ONE)
        self.fake.idle.add("s1")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.tick(parked=self.ONE)
            self.tick(parked=self.ONE)
            self.tick(parked=self.ONE)
        self.assertEqual(out.getvalue().count("could not be removed"), 1)

    def test_removed_is_true_only_when_the_agents_list_is_read_and_no_longer_shows_the_session(self):
        lists, done = [], []

        def known():
            return lists.pop(0)

        with mock.patch.object(pickup.agent, "known", known), \
                mock.patch.object(pickup.agent, "stop", lambda sid: done.append(("stop", sid))), \
                mock.patch.object(pickup.agent, "remove", lambda sid: done.append(("remove", sid))):
            lists[:] = [None]
            self.assertFalse(pickup.removed("s1"))  # the list can't be read
            lists[:] = [{"s2": "idle"}]
            self.assertTrue(pickup.removed("s1"))  # not on it
            self.assertEqual(done, [])
            lists[:] = [{"s1": "idle"}, {"s1": "idle"}]
            self.assertFalse(pickup.removed("s1"))  # still listed after it was removed
            lists[:] = [{"s1": "idle"}, None]
            self.assertFalse(pickup.removed("s1"))  # the list can't be read afterwards
            lists[:] = [{"s1": "idle"}, {}]
            self.assertTrue(pickup.removed("s1"))
        self.assertEqual(done, [("stop", "s1"), ("remove", "s1")] * 3)

    def test_a_handoff_turn_that_hangs_on_a_parked_card_can_be_stopped(self):
        self.at_work()
        self.tick(parked=self.ONE)
        self.assertTrue(self.job()["pausing"])
        self.assertTrue(pickup.pause(self.store, "PLN-01", sessions=self.fake))
        self.assertEqual((self.jobs(), self.job()["parked"], self.fake.stopped), ([("PLN-01", "paused")], True, ["s1", "s1"]))
        self.tick(parked=self.ONE)
        self.assertEqual((self.job().get("retired"), self.fake.retired), (True, ["s1"]))

    def test_pause_is_still_refused_for_a_parked_story_that_is_not_pausing(self):
        self.idle_and_parked()
        self.assertIsNone(pickup.reply(self.store, "PLN-01", "carry on", sessions=self.fake))
        self.assertFalse(pickup.pause(self.store, "PLN-01", sessions=self.fake))

    def test_a_session_another_live_job_has_is_not_removed_for_a_copied_session_line(self):
        self.tick(self.TWO)
        self.assertEqual(self.jobs(), [("PLN-02", "started")])
        with ledger.Ledger(self.store).change() as state:
            state["jobs"][0]["id"] = "ab12cd34"  # the session the copied line names
        self.fake.live.add("ab12cd34")
        self.fake.idle.add("ab12cd34")
        self.tick(self.TWO, parked=self.ONE + self.LINE)
        self.tick(self.TWO, parked=self.ONE + self.LINE)
        self.assertEqual((self.fake.retired, self.job()["state"]), ([], "paused"))
        self.assertNotIn("retired", self.job())

    def test_a_story_paused_with_the_pause_button_and_then_parked_has_its_session_removed(self):
        self.at_work()
        self.assertTrue(pickup.pause(self.store, "PLN-01", sessions=self.fake))
        self.fake.idle.add("s1")
        self.tick(self.ONE)
        self.assertEqual(self.jobs(), [("PLN-01", "paused")])
        self.tick(parked=self.ONE)
        self.assertEqual((self.job()["parked"], self.job().get("retired"), self.fake.retired), (True, True, ["s1"]))

    def test_a_parked_story_whose_session_could_not_be_stopped_is_not_marked_parked_and_holds_no_slot(self):
        self.at_work()
        def failing(sid):
            raise OSError("no")
        self.fake.stop = failing
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.tick(parked=self.ONE)
            self.tick(parked=self.ONE)
        self.assertNotIn("parked", self.job())
        self.assertNotIn("is parked", out.getvalue())
        self.assertEqual(out.getvalue().count("could not be stopped"), 1)
        self.tick(self.TWO, parked=self.ONE)  # it holds no slot: PLN-02 starts beside it
        self.assertEqual((self.jobs(), self.fake.started), ([("PLN-01", "started"), ("PLN-02", "started")], ["PLN-01", "PLN-02"]))
        self.assertTrue(self.job("PLN-01")["stuck"])
        self.tick(self.ONE + self.TWO)  # back in flight: no longer parked, so the note goes
        self.assertNotIn("stuck", self.job("PLN-01"))

    def test_a_story_told_to_merge_and_then_parked_is_left_to_finish(self):
        self.at_work()
        self.fake.idle.add("s1")
        self.tick(self.ONE)
        self.assertIsNone(pickup.reply(self.store, "PLN-01", "", ["merge"], sessions=self.fake))
        self.assertTrue(self.job()["closing"])
        stopped, resumed = list(self.fake.stopped), list(self.fake.resumed)
        self.tick(parked=self.ONE)
        self.assertEqual((self.jobs(), self.job()["parked"], self.job().get("pausing")), ([("PLN-01", "started")], True, None))
        self.assertEqual((self.fake.stopped, self.fake.resumed, self.fake.retired), (stopped, resumed, []))

    def test_a_reply_to_a_parked_story_ends_with_its_session_removed_again(self):
        self.idle_and_parked()
        resumed = len(self.fake.resumed)
        self.assertIsNone(pickup.reply(self.store, "PLN-01", "carry on", sessions=self.fake))
        self.assertEqual(self.job()["id"], "s2")
        self.assertNotIn("retired", self.job())
        self.tick(parked=self.ONE)
        self.assertEqual(self.jobs(), [("PLN-01", "started")])
        self.fake.idle.add("s2")
        self.tick(parked=self.ONE)
        self.assertEqual((self.jobs(), self.fake.retired, len(self.fake.resumed)), ([("PLN-01", "paused")], ["s1", "s2"], resumed))

    def test_a_parked_session_that_asked_a_question_is_kept_for_the_answer(self):
        self.idle_and_parked()
        self.assertIsNone(pickup.reply(self.store, "PLN-01", "carry on", sessions=self.fake))
        self.fake.idle.add("s2")
        self.fake.asking["s2"] = "question"
        self.tick(parked=self.ONE)
        self.tick(parked=self.ONE)
        self.assertEqual((self.jobs(), self.job()["waiting"], self.fake.retired), ([("PLN-01", "idle")], "question", ["s1"]))

    def test_a_new_session_on_a_parked_story_clears_the_removed_mark(self):
        self.idle_and_parked()
        self.assertTrue(self.job()["retired"])
        self.assertIsNone(pickup.reply(self.store, "PLN-01", "carry on", sessions=self.fake))
        self.assertNotIn("retired", self.job())

    def test_a_queued_story_that_is_parked_gives_up_its_place(self):
        self.tick(self.ONE + self.TWO)
        self.assertEqual(self.jobs(), [("PLN-01", "started"), ("PLN-02", "waiting")])
        self.tick(self.ONE, parked=self.TWO)
        self.assertEqual(self.jobs(), [("PLN-01", "started")])

    def test_a_parked_story_is_never_picked_up(self):
        for text in ("- [ ] PLN-01 **One.**\n  No pickup.\n", self.ONE):
            self.tick(parked=text)
            self.tick(parked=text)
            self.assertEqual((self.jobs(), self.fake.started), ([], []))

    def test_a_parked_story_at_work_holds_no_slot(self):
        self.idle_and_parked()
        self.assertIsNone(pickup.reply(self.store, "PLN-01", "carry on", sessions=self.fake))
        self.assertEqual(self.jobs(), [("PLN-01", "started")])
        self.tick(self.TWO, parked=self.ONE)
        self.assertEqual((self.jobs(), self.fake.started), ([("PLN-01", "started"), ("PLN-02", "started")], ["PLN-01", "PLN-01*", "PLN-02"]))

    def test_a_parked_story_that_waits_for_the_person_moved_back_in_flight_is_not_picked_up_again(self):
        self.idle_and_parked()
        self.assertIsNone(pickup.reply(self.store, "PLN-01", "carry on", sessions=self.fake))
        self.fake.idle.add("s2")
        self.fake.asking["s2"] = "question"
        self.tick(parked=self.ONE)
        self.tick(self.ONE)
        self.assertEqual((self.jobs(), self.fake.started), ([("PLN-01", "idle")], ["PLN-01", "PLN-01*"]))
        self.assertNotIn("parked", self.job())

    def test_a_paused_parked_story_moved_back_in_flight_is_taken_over(self):
        self.at_work()
        self.tick(parked=self.ONE)
        self.fake.idle.add("s1")
        self.tick(parked=self.ONE)
        self.tick(self.ONE)
        self.assertEqual((self.jobs(), self.fake.started), ([("PLN-01", "started")], ["PLN-01", "PLN-01*"]))
        self.assertNotIn("parked", self.job())

    def test_a_tile_parked_after_its_job_ended_gets_it_back_as_gone(self):
        self.at_work()
        self.fake.idle.add("s1")
        self.tick(done=self.ONE)
        self.assertEqual(self.jobs(), [("PLN-01", "ended")])
        self.fake.live.discard("s1")  # its session has gone since
        self.tick(parked=self.ONE + self.LINE)
        self.assertEqual((self.jobs(), self.job()["parked"], self.job()["id"], self.fake.retired), ([("PLN-01", "paused")], True, "s1", ["s1"]))
        self.tick(parked=self.ONE + self.LINE)
        self.assertEqual((self.jobs(), self.fake.retired), ([("PLN-01", "paused")], ["s1"]))  # not ended again, nor removed again

    def test_a_tile_parked_with_only_a_session_line_gets_a_job_that_leaves_its_session_alone(self):
        self.fake.live.add("ab12cd34")
        self.fake.idle.add("ab12cd34")
        self.tick(parked=self.ONE + self.LINE)
        self.assertEqual((self.jobs(), self.fake.retired, self.fake.stopped), ([("PLN-01", "paused")], [], []))
        job = self.job()
        self.assertEqual((job["parked"], job["adopted"], job["id"], job["branch"], job["title"]), (True, True, "ab12cd34", "pln-01-one", "One"))
        self.assertEqual(job["repos"], [{"name": self.store.main_repo.name, "worktree": job["worktree"], "trunk": "dev"}])
        self.assertTrue(job["worktree"].endswith(".worktrees/pln-01"))
        self.tick(parked=self.ONE + self.LINE)
        self.assertEqual((self.jobs(), self.fake.started, self.fake.retired, self.fake.stopped), ([("PLN-01", "paused")], [], [], []))

    def test_a_reply_to_an_adopted_story_starts_the_boards_own_session_and_only_that_one_is_removed(self):
        self.fake.live.add("ab12cd34")
        self.fake.idle.add("ab12cd34")
        self.tick(parked=self.ONE + self.LINE)
        self.assertIsNone(pickup.reply(self.store, "PLN-01", "carry on", sessions=self.fake))
        self.assertNotIn("adopted", self.job())
        self.assertNotIn("ab12cd34", self.fake.stopped)
        self.fake.idle.add("s1")
        self.tick(parked=self.ONE + self.LINE)
        self.assertEqual((self.jobs(), self.fake.retired), ([("PLN-01", "paused")], ["s1"]))

    def test_a_reply_that_resumes_an_adopted_session_keeps_it_adopted_and_it_is_never_removed(self):
        for waiting in (None, "question"):  # the person's session at work, or waiting on a question, when the tile is parked
            with self.subTest(waiting=waiting):
                self.setUp()
                self.fake.live.add("ab12cd34")
                if waiting:
                    self.fake.idle.add("ab12cd34")
                    self.fake.asking["ab12cd34"] = waiting
                self.tick(parked=self.ONE + self.LINE)
                self.assertTrue(self.job()["adopted"])
                with mock.patch.object(self.fake, "full_id", lambda sid: sid + "-full", create=True):
                    self.assertIsNone(pickup.reply(self.store, "PLN-01", "carry on", sessions=self.fake))
                self.assertEqual((self.fake.resumed, self.fake.started, self.job()["id"]), (["ab12cd34-full"], [], "ab12cd34"))
                self.assertTrue(self.job()["adopted"])
                self.fake.idle.add("ab12cd34")
                self.fake.asking.pop("ab12cd34", None)
                for _ in range(3):
                    self.tick(parked=self.ONE + self.LINE)
                self.assertEqual((self.jobs(), self.fake.retired), ([("PLN-01", "paused")], []))

    def test_a_tile_that_opts_out_of_pickup_gets_no_job_when_parked_and_its_session_is_left_alone(self):
        self.fake.live.add("ab12cd34")
        self.fake.idle.add("ab12cd34")
        for extra in ("  No pickup: a session of mine has this.\n", "  Task.\n"):
            with self.subTest(extra=extra):
                self.tick(parked=self.ONE + extra + self.LINE)
                self.tick(parked=self.ONE + extra + self.LINE)
                self.assertEqual((self.jobs(), self.fake.retired, self.fake.stopped), ([], [], []))

    def test_a_tile_parked_after_a_failed_start_gets_a_job_of_its_own_and_the_failed_one_stays(self):
        with ledger.Ledger(self.store).change() as state:
            state["jobs"].append({"key": "PLN-01", "title": "One", "state": "failed", "id": "s9", "error": "no", "at": 0})
        self.tick(parked=self.ONE + self.LINE)
        self.assertEqual(self.jobs(), [("PLN-01", "failed"), ("PLN-01", "paused")])
        self.assertEqual((self.job()["id"], self.job()["adopted"], self.fake.retired), ("ab12cd34", True, []))

    def test_a_reply_to_a_parked_story_is_not_paused_for_being_out_of_in_flight(self):
        self.idle_and_parked()
        self.assertIsNone(pickup.reply(self.store, "PLN-01", "carry on", sessions=self.fake))
        self.tick(parked=self.ONE)
        self.assertEqual((self.jobs(), self.fake.stopped[-1:], self.job().get("pausing")), ([("PLN-01", "started")], ["s1"], None))
        self.assertEqual(self.fake.resumed, ["s1-full"])

    def test_a_merge_reply_to_a_paused_parked_story_is_taken_over_by_a_new_session(self):
        self.at_work()
        self.tick(parked=self.ONE)
        self.fake.idle.add("s1")
        self.tick(parked=self.ONE)
        self.assertEqual(self.jobs(), [("PLN-01", "paused")])
        self.assertIsNone(pickup.reply(self.store, "PLN-01", "", ["merge"], sessions=self.fake))
        self.assertEqual((self.fake.started, self.fake.resumed), (["PLN-01", "PLN-01*"], ["s1-full"]))  # resumed once, to write its handoff
        self.assertIn("fast-forward dev to it", self.fake.told[-1])
        self.assertEqual((self.jobs(), self.job()["parked"]), ([("PLN-01", "started")], True))

    def test_a_parked_story_whose_tile_reaches_done_is_ended(self):
        self.idle_and_parked()
        self.assertIsNone(pickup.reply(self.store, "PLN-01", "", ["merge"], sessions=self.fake))
        self.fake.idle.add("s2")
        self.tick(done=self.ONE)
        self.assertEqual(self.jobs(), [("PLN-01", "ended")])
        self.assertNotIn("parked", self.job())

    def test_a_closing_reply_says_to_leave_the_tile_where_it_is(self):
        self.idle_and_parked()
        self.assertIsNone(pickup.reply(self.store, "PLN-01", "", ["merge"], sessions=self.fake))
        self.assertIn("leave the tile where it is", self.fake.told[-1])
        self.assertNotIn("leave the tile in In flight", self.fake.told[-1])

    def test_the_buttons_a_parked_card_does_not_have_are_refused(self):
        self.idle_and_parked()
        self.assertFalse(pickup.restart(self.store, "PLN-01", sessions=self.fake))
        self.assertFalse(pickup.restart(self.store, "PLN-01", sessions=self.fake, nudge=True))
        self.assertEqual((self.fake.started, self.fake.resumed), (["PLN-01"], ["s1-full"]))  # only the handoff resume

    def test_pause_is_refused_for_a_parked_story_at_work(self):
        self.idle_and_parked()
        pickup.reply(self.store, "PLN-01", "carry on", sessions=self.fake)
        self.assertFalse(pickup.pause(self.store, "PLN-01", sessions=self.fake))
        self.assertNotIn("pausing", self.job())

    def test_requeue_is_refused_for_a_paused_parked_story(self):
        self.at_work()
        self.tick(parked=self.ONE)
        self.fake.idle.add("s1")
        self.tick(parked=self.ONE)
        self.assertFalse(pickup.requeue(self.store, "PLN-01", sessions=self.fake))
        self.assertFalse(pickup.restart(self.store, "PLN-01", sessions=self.fake, nudge=True))
        self.assertEqual(self.jobs(), [("PLN-01", "paused")])

    def being_rebased(self, key="PLN-01", on=True):
        with ledger.Ledger(self.store).change() as state:
            if on:
                state["rebasing"][f"{key}/app"] = {"worktree": "/x/wt", "branch": "pln-01-one", "tip": "0" * 40, "at": self.clock}
            else:
                state["rebasing"].clear()

    def test_a_reply_and_resolve_are_refused_while_the_branch_is_being_rebased(self):
        self.idle_and_parked()
        self.being_rebased()
        why = "PLN-01's branch is being rebased: try again in a moment"
        self.assertEqual(pickup.reply(self.store, "PLN-01", "", ["merge"], sessions=self.fake), why)
        self.assertEqual(pickup.resolve(self.store, "PLN-01", sessions=self.fake), why)
        self.assertEqual((self.fake.started, self.jobs()), (["PLN-01"], [("PLN-01", "paused")]))
        self.being_rebased(on=False)
        self.assertIsNone(pickup.reply(self.store, "PLN-01", "", ["merge"], sessions=self.fake))
        self.assertEqual(self.fake.started, ["PLN-01", "PLN-01*"])

    def test_another_storys_rebase_does_not_hold_a_reply(self):
        self.idle_and_parked()
        self.being_rebased("PLN-011")
        self.assertIsNone(pickup.reply(self.store, "PLN-01", "carry on", sessions=self.fake))

    def test_a_tile_moved_back_in_flight_while_its_branch_is_rebased_starts_at_a_later_look(self):
        self.idle_and_parked()
        self.being_rebased()
        self.tick(self.ONE)
        self.tick(self.ONE)
        self.assertEqual((self.jobs(), self.fake.started), ([("PLN-01", "waiting")], ["PLN-01"]))
        self.being_rebased(on=False)
        self.tick(self.ONE)
        self.assertEqual((self.jobs(), self.fake.started), ([("PLN-01", "started")], ["PLN-01", "PLN-01*"]))

    def test_continue_and_start_now_wait_while_the_branch_is_being_rebased(self):
        self.at_work()
        self.fake.idle.add("s1")
        self.tick(self.ONE)
        self.being_rebased()
        self.assertFalse(pickup.restart(self.store, "PLN-01", sessions=self.fake, nudge=True))
        self.assertEqual((self.fake.stopped, self.fake.resumed), ([], []))
        with ledger.Ledger(self.store).change() as state:
            state["jobs"].append({"key": "PLN-03", "title": "Three", "state": "waiting", "at": 0})
        self.being_rebased("PLN-03")
        self.assertFalse(pickup.start_now(self.store, "PLN-03", sessions=self.fake))
        self.being_rebased(on=False)
        self.assertTrue(pickup.start_now(self.store, "PLN-03", sessions=self.fake))
        self.assertTrue(pickup.restart(self.store, "PLN-01", sessions=self.fake, nudge=True))

    def test_a_story_queued_behind_one_being_rebased_is_started_in_its_place(self):
        self.idle_and_parked()
        self.being_rebased()
        self.tick(self.ONE + self.TWO)
        self.assertEqual(self.jobs(), [("PLN-01", "waiting"), ("PLN-02", "started")])

    def test_start_now_is_refused_for_a_parked_job(self):
        self.idle_and_parked()
        state = pickup.load(self.store)
        state["jobs"][0].update(state="waiting")  # tick never leaves a parked job waiting; the guard holds anyway
        pickup.save(self.store, state)
        self.assertFalse(pickup.start_now(self.store, "PLN-01", sessions=self.fake))
        self.assertEqual(self.fake.started, ["PLN-01"])


class MergeAll(unittest.TestCase):
    """Merge finished sub-stories: a master's ready sub-stories merged one at a time, each by its own session."""

    TITLES = {"PLN-90": "One", "PLN-91": "Two", "PLN-92": "Three"}

    def setUp(self):
        self.store = stores.Store(tempfile.mkdtemp())
        self.clock = 1000
        self.fake = Fake(now=lambda: self.clock)
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        self.ready, self.done, self.lines, self.aside = set(), set(), {}, set()  # aside: moved back to To do

    def board(self, master_lines=""):
        """The Build board: master PLN-70 in flight with its three sub-stories, each in Done if
        self.done has it, with a Ready for review line if self.ready has it, and any line in self.lines."""
        def tile(k):
            box = "x" if k in self.done else " "
            extra = "".join(f"\n  {line}" for line in self.lines.get(k, []))
            ready = "\n  **Ready for review:** gates green." if k in self.ready and k not in self.done else ""
            return f"- [{box}] {k} **{self.TITLES[k]}.**\n  Part of PLN-70.{extra}{ready}\n"
        flying = "".join(tile(k) for k in self.TITLES if k not in self.done and k not in self.aside)
        landed = "".join(tile(k) for k in self.TITLES if k in self.done)
        todo = "".join(tile(k) for k in self.TITLES if k in self.aside and k not in self.done)
        return f"## To do\n\n{todo}\n## In flight\n\n- [ ] PLN-70 **Dark mode.**\n  Sessions: 3\n{master_lines}{flying}\n## Done\n\n{landed}"

    def snap(self, text=None):
        return reader.Snapshot(self.store, {self.store.build: text or self.board()})

    def tick(self, fake=None):
        self.clock += 600
        text = self.board()
        return pickup.tick(self.store, in_flight(self.store, text), sessions=fake or self.fake, snap=self.snap(text))

    def sid(self, key):
        return next(j["id"] for j in reversed(pickup.load(self.store)["jobs"]) if j["key"] == key)

    def started(self, *ready):
        """All three sub-stories picked up, and the ready ones idle with a Ready for review line."""
        pickup.tick(self.store, in_flight(self.store, "## In flight\n"), sessions=self.fake)  # the first look
        self.tick()
        self.ready = set(ready)
        for k in ready:
            self.fake.idle.add(self.sid(k))
        self.tick()

    def merge(self, steps=(), fake=None):
        return pickup.merge_finished(self.store, "PLN-70", list(steps), sessions=fake or self.fake, snap=self.snap())

    def the_run(self):
        return pickup.load(self.store).get("merges", {}).get("PLN-70")

    def about(self, told):
        return re.search(r"replied about (PLN-\d+)", told).group(1)

    def land(self, key):
        """Its session moved its tile to Done, as a merge does."""
        self.done.add(key)
        self.tick()

    def test_merge_finished_sends_the_first_ready_sub_story_its_merge_and_queues_the_rest(self):
        self.started("PLN-90", "PLN-91")
        self.assertEqual(self.merge(), {"merging": ["PLN-90", "PLN-91"], "skipped": []})
        self.assertEqual(len(self.fake.told), 1)
        self.assertEqual(self.about(self.fake.told[0]), "PLN-90")
        self.assertIn("fast-forward main to it", self.fake.told[0])
        self.assertEqual((self.the_run()["current"], self.the_run()["left"]), ("PLN-90", ["PLN-91"]))

    def test_the_next_sub_story_is_sent_its_merge_once_the_last_is_in_done(self):
        self.started("PLN-90", "PLN-91")
        self.merge()
        self.tick()  # still merging: nothing more is sent
        self.assertEqual(len(self.fake.told), 1)
        self.land("PLN-90")
        self.assertEqual([self.about(t) for t in self.fake.told], ["PLN-90", "PLN-91"])
        self.assertEqual(self.the_run()["merged"], ["PLN-90"])
        self.land("PLN-91")
        self.assertIsNone(self.the_run())
        self.assertEqual(len(self.fake.told), 2)

    def test_a_merge_that_does_not_land_is_left_out_and_the_run_goes_on(self):
        self.started("PLN-90", "PLN-91")
        self.merge()
        self.fake.idle.add(self.sid("PLN-90"))  # it stopped, its tile still in flight: the merge didn't land
        self.tick()
        self.assertEqual(self.the_run()["skipped"], [{"key": "PLN-90", "why": "its merge didn't land: its tile's Handoff line says why"}])
        self.assertEqual([self.about(t) for t in self.fake.told], ["PLN-90", "PLN-91"])
        self.land("PLN-91")
        self.assertEqual((self.the_run()["state"], self.the_run()["merged"]), ("finished", ["PLN-91"]))

    def test_pausing_the_sub_story_being_merged_leaves_it_out(self):
        self.started("PLN-90", "PLN-91")
        self.merge()
        self.assertTrue(pickup.pause(self.store, "PLN-90", sessions=self.fake))
        self.fake.idle.add(self.sid("PLN-90"))  # it wrote its handoff and stopped: paused
        self.tick()
        self.assertEqual(self.the_run()["skipped"], [{"key": "PLN-90", "why": "its merge didn't land: its tile's Handoff line says why"}])
        self.assertEqual(self.about(self.fake.told[-1]), "PLN-91")

    def test_a_finished_run_s_note_is_cleared_once_what_it_left_out_is_done(self):
        self.started("PLN-90", "PLN-91")
        self.merge()
        self.fake.idle.add(self.sid("PLN-90"))
        self.tick()
        self.land("PLN-91")
        self.assertEqual(self.the_run()["state"], "finished")
        self.land("PLN-90")  # merged by hand
        self.assertIsNone(self.the_run())

    def test_a_sub_story_merged_by_hand_mid_run_is_skipped(self):
        self.started("PLN-90", "PLN-91", "PLN-92")
        self.merge()
        self.done.add("PLN-91")  # merged from its own tile meanwhile
        self.tick()
        self.land("PLN-90")
        self.assertEqual([self.about(t) for t in self.fake.told], ["PLN-90", "PLN-92"])
        self.assertEqual(self.the_run()["merged"], ["PLN-90", "PLN-91"])

    def test_the_next_sub_story_is_left_out_once_its_tile_has_left_in_flight(self):
        self.started("PLN-90", "PLN-91")
        self.merge()
        self.TITLES = {k: v for k, v in self.TITLES.items() if k != "PLN-91"}  # moved back to To do, say
        self.tick()
        self.land("PLN-90")
        self.assertEqual(self.the_run()["skipped"], [{"key": "PLN-91", "why": "left In flight"}])
        self.assertEqual(len(self.fake.told), 1)

    def test_a_tile_that_leaves_in_flight_without_reaching_done_is_left_out_and_the_run_goes_on(self):
        self.started("PLN-90", "PLN-91")
        self.merge()
        self.TITLES = {k: v for k, v in self.TITLES.items() if k != "PLN-90"}  # dragged off the board's In flight and Done
        self.tick()
        self.assertEqual(self.the_run()["skipped"], [{"key": "PLN-90", "why": "left In flight without reaching Done"}])
        self.assertEqual([self.about(t) for t in self.fake.told], ["PLN-90", "PLN-91"])

    def test_a_sub_story_no_longer_ready_when_its_turn_comes_is_left_out(self):
        self.started("PLN-90", "PLN-91", "PLN-92")
        self.merge()
        self.ready.discard("PLN-91")  # its Ready for review line came off while PLN-90 merged
        self.tick()
        self.land("PLN-90")
        self.assertEqual(self.the_run()["skipped"], [{"key": "PLN-91", "why": "no longer ready to merge"}])
        self.assertEqual([self.about(t) for t in self.fake.told], ["PLN-90", "PLN-92"])

    def test_a_run_waits_for_a_sub_story_at_work_and_sends_it_once_it_is_idle(self):
        self.started("PLN-90", "PLN-91")
        self.merge()
        self.fake.idle.discard(self.sid("PLN-91"))  # replied to by hand: at work again
        self.tick()
        self.land("PLN-90")
        self.assertEqual((self.the_run()["state"], self.the_run()["current"], self.the_run()["waiting"]), ("merging", "PLN-91", "at work"))
        self.tick()  # still at work: still waiting
        self.assertEqual(len(self.fake.told), 1)
        self.fake.idle.add(self.sid("PLN-91"))
        self.tick()
        self.assertEqual([self.about(t) for t in self.fake.told], ["PLN-90", "PLN-91"])
        self.assertTrue(self.the_run()["sent"])

    def test_a_sent_merge_whose_session_asks_a_question_is_waited_for(self):
        self.started("PLN-90", "PLN-91")
        self.merge()
        self.fake.idle.add(self.sid("PLN-90"))
        self.fake.asking[self.sid("PLN-90")] = "question"  # a conflict mid-merge, say: it waits for you
        self.tick()
        self.assertEqual((self.the_run()["current"], self.the_run()["sent"], self.the_run()["waiting"]), ("PLN-90", True, "it asked a question"))
        self.assertEqual(len(self.fake.told), 1)
        self.fake.asking.clear()
        self.assertIsNone(pickup.reply(self.store, "PLN-90", "Take theirs.", sessions=self.fake))  # answered: at work again
        self.tick()
        self.assertNotIn("waiting", self.the_run())
        self.land("PLN-90")  # it finishes the merge and moves its tile to Done
        self.assertEqual([self.about(t) for t in self.fake.told], ["PLN-90", "PLN-90", "PLN-91"])
        self.assertFalse(any("Pause button" in t for t in self.fake.told))  # not paused for leaving In flight mid-merge

    def test_a_sent_merge_given_another_message_is_waited_for_until_its_session_stops(self):
        self.started("PLN-90", "PLN-91")
        self.merge()
        self.assertIsNone(pickup.reply(self.store, "PLN-90", "Also fix the typo.", sessions=self.fake))  # it carries on, told something else
        self.tick()
        self.assertEqual((self.the_run()["current"], self.the_run()["sent"]), ("PLN-90", True))
        self.assertEqual(len(self.fake.told), 2)  # nothing for PLN-91 while PLN-90's session works
        self.fake.idle.add(self.sid("PLN-90"))  # it stopped with its tile in flight: the merge didn't land
        self.tick()
        self.assertEqual(self.the_run()["skipped"][0]["key"], "PLN-90")
        self.assertEqual(self.about(self.fake.told[-1]), "PLN-91")

    def test_a_finished_run_s_note_is_cleared_once_what_it_left_out_leaves_in_flight(self):
        self.started("PLN-90", "PLN-91")
        self.merge()
        self.fake.idle.add(self.sid("PLN-90"))
        self.tick()
        self.land("PLN-91")
        self.assertEqual(self.the_run()["state"], "finished")
        self.aside.add("PLN-90")  # moved back to To do
        self.tick()
        self.assertIsNone(self.the_run())

    def test_a_run_that_merges_nothing_finishes_with_its_note(self):
        self.started("PLN-90", "PLN-91")
        self.merge()
        self.ready.discard("PLN-91")
        self.fake.idle.add(self.sid("PLN-90"))  # PLN-90's merge doesn't land
        self.tick()
        run = self.the_run()
        self.assertEqual((run["state"], run["merged"], [x["key"] for x in run["skipped"]]), ("finished", [], ["PLN-90", "PLN-91"]))
        offer = pickup.summary(self.store)["merges"]["PLN-70"]
        self.assertEqual((offer["ready"], offer["run"]["state"]), (["PLN-90"], "finished"))  # PLN-90 is still ready: the button is back

    def test_a_run_carries_on_from_the_ledger_after_a_restart(self):
        self.started("PLN-90", "PLN-91")
        self.merge()
        again = Fake(now=lambda: self.clock)  # the server started again: a new adapter, the same ledger
        again.live, again.idle = set(self.fake.live), set(self.fake.idle)
        self.done.add("PLN-90")
        self.tick(again)
        self.tick(again)
        self.assertEqual((len(self.fake.told), [self.about(t) for t in again.told]), (1, ["PLN-91"]))

    def test_merge_finished_is_refused_while_a_run_is_going_or_nothing_is_ready(self):
        self.started()
        self.assertEqual(self.merge(), {"error": "none of PLN-70's sub-stories is ready to merge"})
        self.ready = {"PLN-90", "PLN-91"}
        for k in self.ready:
            self.fake.idle.add(self.sid(k))
        self.tick()
        self.merge()
        self.assertEqual(self.merge(), {"error": "already merging PLN-90"})
        self.assertEqual(len(self.fake.told), 1)

    def test_a_blocker_in_the_batch_is_merged_before_the_story_it_blocks(self):
        self.started("PLN-90", "PLN-91")
        self.lines = {"PLN-90": ["Blocked by PLN-91."]}  # added once both were at work: neither is held back
        self.tick()
        self.assertEqual(self.merge()["merging"], ["PLN-91", "PLN-90"])
        self.assertEqual(self.about(self.fake.told[0]), "PLN-91")

    def test_merge_order_is_key_order_when_the_blockers_go_round_in_a_ring(self):
        self.lines = {"PLN-90": ["Blocked by PLN-91."], "PLN-91": ["Blocked by PLN-90."]}
        self.assertEqual(pickup.merge_order(self.store, ["PLN-91", "PLN-90"], self.snap()), ["PLN-90", "PLN-91"])

    def test_the_button_s_steps_go_with_each_merge_and_others_are_refused(self):
        self.started("PLN-90", "PLN-91")
        self.assertEqual(self.merge(["merge"]), {"error": "merge is not a step: squash or push"})
        self.merge(["push", "squash"])
        self.land("PLN-90")
        for told in self.fake.told:
            self.assertIn("squash the commits", told)
            self.assertIn("Then push main", told)

    def test_pressing_again_after_a_run_merges_what_has_become_ready_since(self):
        self.started("PLN-90")
        self.merge()
        self.land("PLN-90")
        self.assertIsNone(self.the_run())
        self.ready.add("PLN-92")
        self.fake.idle.add(self.sid("PLN-92"))
        self.tick()
        self.assertEqual(self.merge(), {"merging": ["PLN-92"], "skipped": []})
        self.assertEqual(self.about(self.fake.told[-1]), "PLN-92")

    def test_pressing_again_after_a_run_left_some_out_starts_a_new_one(self):
        self.started("PLN-90", "PLN-91")
        self.merge()
        self.fake.idle.add(self.sid("PLN-90"))
        self.tick()
        self.land("PLN-91")
        self.assertEqual(self.the_run()["state"], "finished")
        self.assertEqual(self.merge()["merging"], ["PLN-90"])
        self.assertEqual((self.the_run()["state"], self.the_run()["skipped"]), ("merging", []))

    def test_a_merge_run_takes_over_a_sub_story_whose_conversation_is_gone(self):
        self.started("PLN-90", "PLN-91")
        gone = self.sid("PLN-91")
        real = self.fake.resume

        def resume(store, job, text=None):
            if job["id"] == gone:
                return {"state": "failed", "error": "its conversation is gone"}
            return real(store, job, text)

        with mock.patch.object(self.fake, "resume", resume):
            self.merge()
            self.land("PLN-90")
        self.assertEqual(self.fake.started[-1], "PLN-91*")
        self.assertIn("fast-forward main to it", self.fake.told[-1])
        self.assertEqual((self.the_run()["state"], self.the_run()["current"]), ("merging", "PLN-91"))

    def test_summary_offers_the_merge_on_the_master(self):
        self.started("PLN-90", "PLN-91")
        offer = pickup.summary(self.store)["merges"]["PLN-70"]
        self.assertEqual((offer["ready"], offer["run"]), (["PLN-90", "PLN-91"], None))

    def test_only_the_last_merge_of_a_run_runs_the_full_suite(self):
        self.started("PLN-90", "PLN-91", "PLN-92")
        real = self.board
        self.board = lambda: real("  Tests: full\n")
        self.merge()
        self.land("PLN-90")
        self.land("PLN-91")
        self.assertEqual([self.about(t) for t in self.fake.told], ["PLN-90", "PLN-91", "PLN-92"])
        self.assertIn("the full suite on main waits", self.fake.told[0])
        self.assertIn("Run the full suite on main", self.fake.told[2])


class Blocked(unittest.TestCase):
    """A tile in flight that is blocked by tiles not yet done waits, and a done blocker's decision reaches the session."""
    def setUp(self):
        self.store = stores.Store(tempfile.mkdtemp())
        self.clock = 1000
        self.fake = Fake(now=lambda: self.clock, announce=lambda store, job: None)
        self.out = io.StringIO()
        quiet = contextlib.redirect_stdout(self.out)
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def file(self, name, text):
        path = self.store.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def tick(self, text, later=600):
        self.clock += later
        return pickup.tick(self.store, in_flight(self.store, text), sessions=self.fake)

    EMPTY = "## In flight\n\n## Done\n"
    BLOCKED = "## In flight\n\n- [ ] PLN-41 **Nav.** Blocked by PLN-30.\n\n## Done\n"
    AUTH = "## Ideas\n\n- [ ] PLN-30 **Auth.**\n"
    DONE_AUTH = "## Archived\n\n- [x] PLN-30 **Auth.**\n  **Decision 2026-11-23:** retire it.\n"

    def test_a_blocked_tile_in_flight_is_left_alone(self):
        self.file("plan.md", self.AUTH)
        self.tick(self.EMPTY)
        state = self.tick(self.BLOCKED)
        self.assertEqual(self.fake.started, [])
        self.assertEqual(pickup.load(self.store)["jobs"], [])
        self.assertEqual(state["blocked"], {"PLN-41": ["PLN-30"]})

    def test_a_blocked_tile_is_logged_once_however_many_looks_pass(self):
        self.file("plan.md", self.AUTH)
        self.tick(self.EMPTY)
        for _ in range(3):
            self.tick(self.BLOCKED)
        want = "PLN-41 is in flight but blocked by PLN-30: left alone until it is done"
        self.assertEqual(self.out.getvalue().count(want), 1)

    def test_the_log_names_several_blockers_and_says_they_are_done(self):
        self.file("plan.md", "## Ideas\n\n- [ ] PLN-30 **A.**\n- [ ] PLN-31 **B.**\n- [ ] PLN-32 **C.**\n")
        self.tick(self.EMPTY)
        self.tick(self.BLOCKED.replace("PLN-30.", "PLN-30, PLN-31, PLN-32."))
        self.assertIn("PLN-41 is in flight but blocked by PLN-30, PLN-31 and PLN-32: left alone until they are done", self.out.getvalue())

    def test_a_tile_is_picked_up_on_the_look_after_its_last_blocker_is_done(self):
        self.file("plan.md", self.AUTH)
        self.tick(self.EMPTY)
        self.tick(self.BLOCKED)
        self.file("plan.md", "## Ideas\n")
        self.file(reader.ARCHIVE_LOG, self.DONE_AUTH)
        state = self.tick(self.BLOCKED)
        self.assertEqual(self.fake.started, ["PLN-41"])
        self.assertEqual(state["blocked"], {})

    def test_a_blocked_master_is_no_umbrella_and_its_sub_stories_wait_with_it(self):
        self.file("plan.md", self.AUTH)
        board = ("## In flight\n\n- [ ] PLN-70 **Dark mode.** Blocked by PLN-30.\n\n"
                 "- [ ] PLN-71 **Switch.** Part of PLN-70.\n\n## Done\n")
        self.tick(self.EMPTY)
        state = self.tick(board)
        self.assertEqual(self.fake.started, [])
        self.assertEqual(state["umbrellas"], [])
        self.assertEqual(state["blocked"], {"PLN-70": ["PLN-30"], "PLN-71": ["PLN-30"]})

    def test_a_tile_at_work_carries_on_when_a_blocker_is_added_and_is_not_listed_as_blocked(self):
        free = "## In flight\n\n- [ ] PLN-41 **Nav.**\n\n## Done\n"
        self.file("plan.md", self.AUTH)
        self.tick(self.EMPTY)
        self.tick(free)
        self.assertEqual(self.fake.started, ["PLN-41"])
        state = self.tick(self.BLOCKED)
        self.assertEqual(state["blocked"], {})
        self.assertEqual(self.fake.started, ["PLN-41"])
        self.assertNotIn("left alone until", self.out.getvalue())

    def job(self, archive):
        self.file(reader.ARCHIVE_LOG, archive)
        return pickup.entered([], in_flight(self.store, self.BLOCKED))[0]

    def test_the_prompt_gives_the_decisions_made_for_the_story(self):
        job = self.job(self.DONE_AUTH)
        self.assertIn("**Decision 2026-11-23:** retire it.", job["decisions"])
        text = pickup.prompt(self.store, job, "b", Path("/x/wt"))
        self.assertIn("\n\nThese decisions were made before PLN-41 started. Follow them:\n", text)
        self.assertIn("retire it.", text)

    def test_a_plain_blocker_that_is_done_adds_nothing_to_the_prompt(self):
        job = self.job("## Archived\n\n- [x] PLN-30 **Auth.**\n")
        self.assertNotIn("decisions", job)
        self.assertNotIn("These decisions were made", pickup.prompt(self.store, job, "b", Path("/x/wt")))

    def test_the_startup_report_says_a_tile_is_blocked(self):
        self.file("plan.md", self.AUTH)
        report = pickup.startup_report(self.store, in_flight(self.store, self.BLOCKED), sessions=pickup.Sessions(sessions=lambda: {}))
        self.assertIn('  PLN-41 "Nav": no session: blocked by PLN-30', report)

    def test_the_summary_lists_the_blocked_tiles(self):
        self.file("plan.md", self.AUTH)
        self.assertEqual(pickup.summary(self.store)["blocked"], {})
        self.tick(self.EMPTY)
        self.tick(self.BLOCKED)
        self.assertEqual(pickup.summary(self.store)["blocked"], {"PLN-41": ["PLN-30"]})

    def test_a_blocked_tile_is_not_adopted_when_the_server_starts(self):
        self.file("plan.md", self.AUTH)
        self.assertEqual(pickup.adopt(self.store, in_flight(self.store, self.BLOCKED)), [])

    MASTER = ("## In flight\n\n- [ ] PLN-70 **Dark mode.**{extra}\n\n"
              "- [ ] PLN-71 **Switch.** Part of PLN-70.\n\n## Done\n")

    def test_a_master_blocked_after_its_sub_story_started_stays_an_umbrella_once_unblocked(self):
        self.file("plan.md", self.AUTH)
        self.tick(self.EMPTY)
        self.tick(self.MASTER.format(extra=""))
        self.assertEqual(self.fake.started, ["PLN-71"])
        self.tick(self.MASTER.format(extra=" Blocked by PLN-30."))
        self.file("plan.md", "## Ideas\n")
        self.file(reader.ARCHIVE_LOG, self.DONE_AUTH)
        self.tick(self.MASTER.format(extra=" Blocked by PLN-30."))
        self.assertEqual(self.fake.started, ["PLN-71"])
        self.assertEqual([k for k, _ in self.jobs()], ["PLN-71"])

    def test_a_master_that_loses_no_pickup_while_a_sub_story_is_in_flight_stays_an_umbrella(self):
        sub = "## To do\n\n- [ ] PLN-70 **Dark mode.** No pickup.\n\n## In flight\n\n- [ ] PLN-71 **Switch.** Part of PLN-70.\n\n## Done\n"
        self.tick(self.EMPTY)
        self.tick(sub)
        self.tick(self.MASTER.format(extra=" No pickup."))
        self.tick(self.MASTER.format(extra=""))
        self.assertEqual([k for k, _ in self.jobs()], ["PLN-71"])

    def jobs(self):
        return [(j["key"], j["state"]) for j in pickup.load(self.store)["jobs"]]

    def paused_and_blocked(self):
        """PLN-41 started, paused, its tile out of In flight and back blocked by PLN-30."""
        free = "## In flight\n\n- [ ] PLN-41 **Nav.**\n\n## Done\n"
        self.file("plan.md", self.AUTH)
        self.tick(self.EMPTY)
        self.tick(free)
        self.fake.live.clear()
        with pickup.ledger.Ledger(self.store).change() as state:
            state["jobs"][0]["state"] = "paused"
        self.tick(self.EMPTY)
        return self.tick(self.BLOCKED)

    def test_a_paused_job_whose_tile_comes_back_blocked_waits_and_is_requeued_once_unblocked(self):
        state = self.paused_and_blocked()
        self.assertEqual(state["blocked"], {"PLN-41": ["PLN-30"]})
        self.assertEqual(self.out.getvalue().count("PLN-41 is in flight but blocked by PLN-30"), 1)
        self.assertEqual(self.jobs(), [("PLN-41", "paused")])
        self.file("plan.md", "## Ideas\n")
        self.file(reader.ARCHIVE_LOG, self.DONE_AUTH)
        self.tick(self.BLOCKED)
        self.assertIn(self.jobs()[0][1], ("waiting", "started"))

    def test_a_requeued_job_carries_the_decisions_made_while_it_was_paused(self):
        self.paused_and_blocked()
        self.file("plan.md", "## Ideas\n")
        self.file(reader.ARCHIVE_LOG, self.DONE_AUTH)
        self.tick(self.BLOCKED)
        job = pickup.load(self.store)["jobs"][0]
        self.assertIn("retire it.", job["decisions"])
        self.assertIn("These decisions were made before PLN-41 started. Follow them:", pickup.prompt(self.store, job, "b", Path("/x/wt"), again="paused"))

    def paused_in_place(self):
        """PLN-41 started, then paused by the Pause button with its tile still in In flight."""
        free = "## In flight\n\n- [ ] PLN-41 **Nav.**\n\n## Done\n"
        self.file("plan.md", self.AUTH)
        self.tick(self.EMPTY)
        self.tick(free)
        self.fake.live.clear()
        with pickup.ledger.Ledger(self.store).change() as state:
            state["jobs"][0]["state"] = "paused"

    def test_a_story_paused_in_place_stays_paused_when_it_gains_a_blocker(self):
        self.paused_in_place()
        state = self.tick(self.BLOCKED)
        self.assertEqual(state["blocked"], {})
        self.assertEqual(self.jobs(), [("PLN-41", "paused")])
        self.assertNotIn("left alone until", self.out.getvalue())

    def test_a_story_paused_in_place_is_still_paused_on_the_look_after_its_blocker_is_done(self):
        self.paused_in_place()
        self.tick(self.BLOCKED)
        self.file("plan.md", "## Ideas\n")
        self.file(reader.ARCHIVE_LOG, self.DONE_AUTH)
        self.tick(self.BLOCKED)
        self.assertEqual(self.jobs(), [("PLN-41", "paused")])

    TWO = "## In flight\n\n- [ ] PLN-40 **Menu.**\n\n- [ ] PLN-41 **Nav.**{extra}\n\n## Done\n"

    def queued_behind(self):
        """PLN-40 at work and PLN-41 queued behind it (parallel 1)."""
        self.file("plan.md", self.AUTH)
        self.tick(self.EMPTY)
        self.tick(self.TWO.format(extra=""))
        self.assertEqual(self.jobs(), [("PLN-40", "started"), ("PLN-41", "waiting")])

    def test_a_queued_job_whose_tile_gains_a_blocker_does_not_start_when_its_turn_comes(self):
        self.queued_behind()
        state = self.tick(self.TWO.format(extra=" Blocked by PLN-30."))
        self.assertEqual(state["blocked"], {"PLN-41": ["PLN-30"]})
        self.assertEqual(self.out.getvalue().count("PLN-41 is in flight but blocked by PLN-30: left alone until it is done"), 1)
        self.fake.live.clear()  # PLN-40's session ends: it would be PLN-41's turn
        state = self.tick(self.TWO.format(extra=" Blocked by PLN-30."))
        self.assertEqual(self.fake.started, ["PLN-40"])
        self.assertEqual(state["blocked"], {"PLN-41": ["PLN-30"]})
        self.assertNotIn("PLN-41", [k for k, _ in self.jobs()])

    def test_a_queued_job_that_became_blocked_is_queued_again_on_the_look_after_its_blocker_is_done(self):
        self.queued_behind()
        self.tick(self.TWO.format(extra=" Blocked by PLN-30."))
        self.file("plan.md", "## Ideas\n")
        self.file(reader.ARCHIVE_LOG, self.DONE_AUTH)
        state = self.tick(self.TWO.format(extra=" Blocked by PLN-30."))
        self.assertEqual(state["blocked"], {})
        self.assertEqual(self.jobs(), [("PLN-40", "started"), ("PLN-41", "waiting")])
        self.assertIn("retire it.", pickup.load(self.store)["jobs"][1]["decisions"])

    def test_a_waiting_take_over_whose_tile_gains_a_blocker_comes_back_as_a_take_over(self):
        alone = "## In flight\n\n- [ ] PLN-41 **Nav.**\n\n## Done\n"
        self.file("plan.md", self.AUTH)
        self.tick(self.EMPTY)
        self.tick(alone)
        self.fake.live.clear()
        with pickup.ledger.Ledger(self.store).change() as state:
            state["jobs"][0]["state"] = "paused"
        self.tick(self.EMPTY)
        self.tick(self.TWO.format(extra=""))  # PLN-40 starts; PLN-41, back, waits to be taken over
        self.assertEqual(self.fake.started, ["PLN-41", "PLN-40"])
        self.assertEqual(self.jobs(), [("PLN-40", "started"), ("PLN-41", "waiting")])
        state = self.tick(self.TWO.format(extra=" Blocked by PLN-30."))
        self.assertEqual(state["blocked"], {"PLN-41": ["PLN-30"]})
        self.assertEqual(self.jobs(), [("PLN-40", "started"), ("PLN-41", "paused")])
        self.file("plan.md", "## Ideas\n")
        self.file(reader.ARCHIVE_LOG, self.DONE_AUTH)
        self.tick(self.TWO.format(extra=" Blocked by PLN-30."))
        self.assertEqual(self.jobs(), [("PLN-40", "started"), ("PLN-41", "waiting")])
        self.assertEqual(pickup.load(self.store)["jobs"][1]["again"], "paused")
        self.fake.live.clear()  # PLN-40's session ends: PLN-41's turn
        self.tick(self.TWO.format(extra=" Blocked by PLN-30."))
        self.assertEqual(self.fake.started, ["PLN-41", "PLN-40", "PLN-41*"])


class Startup(unittest.TestCase):
    """What the server prints about In flight when it starts."""

    BOARD = """## In flight

- [ ] PLN-01 **At work.**
  Claude session `aaaa1111`: `claude attach aaaa1111`. Branch `pln-01-at-work`.
- [ ] PLN-02 **Idle one.**
  Claude session `bbbb2222`: `claude attach bbbb2222`.
- [ ] PLN-03 **Gone one.**
  Claude session `cccc3333`: `claude attach cccc3333`.
- [ ] PLN-04 **Queued one.**
- [ ] PLN-05 **By hand.**
"""

    def setUp(self):
        self.store = stores.Store(tempfile.mkdtemp())
        self.tiles = in_flight(self.store, self.BOARD)
        pickup.save(self.store, {"inflight": ["PLN-01"], "jobs": [
            {"key": "PLN-04", "title": "Queued one", "state": "waiting", "behind": "PLN-01"},
            {"key": "PLN-09", "title": "Moved to Done", "state": "started", "id": "dddd4444"}]})

    def test_each_in_flight_tile_is_listed_with_its_session(self):
        there = {"aaaa1111": "busy", "bbbb2222": "idle", "dddd4444": "busy"}
        self.assertEqual(pickup.startup_report(self.store, self.tiles, sessions=pickup.Sessions(sessions=lambda: there)), [
            "5 in flight:",
            '  PLN-01 "At work": session aaaa1111 at work',
            '  PLN-02 "Idle one": session bbbb2222 idle',
            '  PLN-03 "Gone one": session cccc3333 gone (Continue is on its tile)',
            '  PLN-04 "Queued one": queued behind PLN-01',
            '  PLN-05 "By hand": no session',
            "1 other session the board started:",
            '  PLN-09 "Moved to Done": session dddd4444 at work'])

    def test_it_says_so_when_the_sessions_cannot_be_listed_or_nothing_is_in_flight(self):
        lines = pickup.startup_report(self.store, self.tiles[:1], sessions=pickup.Sessions(sessions=lambda: None))
        self.assertEqual(lines, ["1 in flight:", '  PLN-01 "At work": session aaaa1111 (the Claude sessions could not be listed)'])
        pickup.save(self.store, {"inflight": [], "jobs": []})
        self.assertEqual(pickup.startup_report(self.store, [], sessions=pickup.Sessions(sessions=lambda: {})), ["Nothing in flight."])


DAY = time.strftime("%Y-%m-%d", time.localtime(1795000000))


class Note(unittest.TestCase):
    """The session's id is written into the tile it was started for."""

    def setUp(self):
        self.store = stores.Store(tempfile.mkdtemp())
        self.job = {"key": "PLN-70", "id": "ab12cd34", "branch": "pln-70-dark-mode", "worktree": "/x/app-pln-70", "model": "opus", "started": 1795000000}
        self.line = "  Claude session `ab12cd34`: `kandalf attach ab12cd34`. Branch `pln-70-dark-mode`, worktree `app-pln-70`. Model `opus`. Started " + DAY + "."

    def round_trips(self, text):
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
            f.write(text)
        try:
            return subprocess.run(["node", str(Path(__file__).resolve().parent / "kandalf" / "check.js"), f.name], capture_output=True).returncode == 0
        finally:
            Path(f.name).unlink()

    def test_the_line_goes_after_the_description_and_before_the_sub_tasks(self):
        new = serve.with_session(self.store, PLANS, self.job)
        self.assertIn("- [ ] PLN-70 **Dark mode.** The master.\n"
                      + self.line + "\n"
                      "  - [ ] **Agree the scope.**\n", new)
        self.assertEqual(new.count("Claude session"), 1)
        self.assertTrue(self.round_trips(new))

    def test_a_tile_with_no_sub_tasks_gets_it_as_its_last_line(self):
        new = serve.with_session(self.store, PLANS, {**self.job, "key": "PLN-75"})
        self.assertIn("  Part of PLN-70.\n" + self.line + "\n- [ ] PLN-80", new)
        self.assertTrue(self.round_trips(new))

    def test_a_tile_picked_up_again_has_its_line_replaced(self):
        once = serve.with_session(self.store, PLANS, self.job)
        edited = once.replace("Started " + DAY, "(cut from dev at `ebf12a01b`). Started " + DAY)  # the session added to it
        twice = serve.with_session(self.store, edited, {**self.job, "id": "ffff0000"})
        self.assertEqual(twice.count("Claude session"), 1)
        self.assertIn("  Claude session `ffff0000`: `kandalf attach ffff0000`. Branch `pln-70-dark-mode`", twice)

    def test_a_tile_that_is_gone_leaves_the_board_as_it_was(self):
        self.assertEqual(serve.with_session(self.store, PLANS, {**self.job, "key": "PLN-99"}), PLANS)

    def test_tick_hands_a_started_job_to_be_noted(self):
        noted = []
        fake = Fake(announce=lambda store, job: noted.append((job["key"], job["id"])))
        look = lambda text: pickup.tick(self.store, in_flight(self.store, text), sessions=fake)
        with contextlib.redirect_stdout(io.StringIO()):
            look("## In flight\n")
            look("## In flight\n\n- [ ] PLN-01 **One.**\n")
        self.assertEqual(noted, [("PLN-01", "s1")])

    def test_the_server_s_sessions_write_each_one_started_into_its_tile(self):
        self.assertIs(serve.SESSIONS.announce, serve.note_session)
        self.assertIsNone(pickup.SESSIONS.announce(self.store, self.job))  # the CLI's writes nothing

    def test_a_sessions_adapter_takes_only_the_effects_it_has(self):
        with self.assertRaises(TypeError):
            pickup.Sessions(on_start=lambda store, job: None)
        self.assertEqual(pickup.Sessions(now=lambda: 5).now(), 5)


class Waiting(unittest.TestCase):
    """Reading a session's recent output for whether it waits for input."""

    def test_the_last_thing_on_its_screen_says_whether_it_waits(self):
        esc = "\x1b[2K\x1b[1G"
        self.assertEqual(agent.waiting_for(f"Ran{esc}shell commands{esc}⎿ Interrupted · What should Claude do instead?{esc}⏵⏵ auto mode on"), "interrupted")
        self.assertEqual(agent.waiting_for(f"Bash(rm -rf build){esc}Do you want to proceed?{esc}❯ 1. Yes{esc}  2. No"), "question")
        self.assertIsNone(agent.waiting_for(f"⎿ Interrupted · What should Claude do instead?{esc}carry on{esc}Worked for 2m 4s · done 2:20 PM"))
        self.assertIsNone(agent.waiting_for("Flambéing… (2s)"))
        self.assertIsNone(agent.waiting_for(""))

    def test_the_last_of_its_screen_is_read_without_the_terminal_s_own_furniture(self):
        esc = "\x1b[2K\x1b[1G"
        parts = ["Old words that scrolled away " * 20, "a23438d43", "committed,", "one small follow-up edit", "waiting on the gate.",
                 "I'll report as soon as it **finishes**.", "Befuddling…", "(2s · ↓ 12 tokens)", "1 shell", "Brewed for 8s ·",
                 "done 3:30 PM · 1 shell still running", "⏵⏵ auto mode on", "(shift+tab to cycle)", "· ← for agents · esc to interrupt"]
        want = "a23438d43 committed, one small follow-up edit waiting on the gate. I'll report as soon as it finishes."
        self.assertEqual(agent.screen_tail(esc.join(parts), limit=len(want)), "… " + want)
        self.assertEqual(agent.screen_tail(esc.join(parts), limit=len(want) - 3), "… " + want.split(" ", 1)[1])  # never half a word
        self.assertEqual(agent.screen_tail("short and whole"), "short and whole")
        self.assertEqual(agent.screen_tail(esc.join(["Befuddling…", "⏵⏵ auto mode on"])), "")
        footer = ["Running the gate", "──── PLN-78 Stripe statuses ──", "· ↓", "to manage", "2 shells", "· ↓ to manage"]
        self.assertEqual(agent.screen_tail(esc.join(footer)), "Running the gate")

    def test_the_status_says_a_waiting_session_waits(self):
        self.assertEqual(pickup.status_text("ab12cd34", "question", None, "dev", now=0),
                         "session `ab12cd34` waiting for your input (it asked a question). Its worktree isn't there.")
        self.assertIn("waiting for your input (it was interrupted)", pickup.status_text("ab12cd34", "interrupted", None, "dev", now=0))


class Status(unittest.TestCase):
    """Refresh status: where a story's session and branch stand right now, written into the tile."""

    def test_the_status_says_what_the_session_is_doing_and_where_the_branch_is(self):
        git_facts = {"ahead": 3, "last_at": 1000 - 12 * 60, "last": "feat: the snippet (PLN-01)", "dirty": 2}
        self.assertEqual(pickup.status_text("ab12cd34", "busy", git_facts, "dev", now=1000),
                         'session `ab12cd34` at work. Branch 3 commits ahead of dev; last commit 12 min ago: "feat: the snippet (PLN-01)". 2 files not committed.')
        self.assertEqual(pickup.status_text("ab12cd34", "idle", {"ahead": 1, "last_at": 1000 - 3 * 3600, "last": "x", "dirty": 0}, "dev", now=1000),
                         'session `ab12cd34` idle. Branch 1 commit ahead of dev; last commit 3 h ago: "x". Nothing uncommitted.')
        self.assertEqual(pickup.status_text("ab12cd34", None, {"ahead": 0, "last_at": 0, "last": "", "dirty": 1}, "dev", now=1000),
                         "session `ab12cd34` gone. Branch has no commits yet. 1 file not committed.")
        self.assertEqual(pickup.status_text("ab12cd34", "unknown", None, "dev", now=1000),
                         "session `ab12cd34` could not be checked. Its worktree isn't there.")
        self.assertEqual(pickup.age(2 * 86400 + 5), "2 d")

    def test_the_eta_goes_by_the_pace_of_the_sub_tasks_else_by_the_estimate(self):
        hour, now = 3600, 1795000000
        at = lambda secs: time.strftime("%Y-%m-%d %H:%M", time.localtime(now + secs))
        tile = lambda head, ticks: "- [ ] PLN-01 " + head + "**One.**\n" + "".join(f"  - [{t}] **Step.**\n" for t in ticks)
        eta = lambda head, ticks, ago: pickup.eta_text(tile(head, ticks), now - ago if ago else None, now)
        self.assertEqual(eta("", "xx   ", 2 * hour), f"2 of 5 sub-tasks ticked in 2 h; at that pace about 3 h to go (ETA {at(3 * hour)}).")
        self.assertEqual(eta("~4h ", "   ", hour), f"0 of 3 sub-tasks ticked after 1 h; by its ~4h estimate about 3 h to go (ETA {at(3 * hour)}).")
        self.assertEqual(eta("P2 ~1-3h ", "", 5 * hour), "It is 3 h past its ~1-3h estimate.")
        self.assertEqual(eta("~1d ", "", 6 * hour), f"By its ~1d estimate about 18 h to go (ETA {at(18 * hour)}).")
        self.assertEqual(eta("", "xxx", 2 * hour), "All 3 sub-tasks ticked, but not done yet: its tests and review are still to finish (no Ready for review line).")
        ready = tile("", "xxx") + "\n  **Ready for review:** every tier green."
        self.assertEqual(pickup.eta_text(ready, now - hour, now), "All 3 sub-tasks ticked, and it is ready for review.")
        self.assertEqual(eta("", " x", None), "1 of 2 sub-tasks ticked. No ETA: when it started isn't known.")
        self.assertEqual(eta("", "", hour), "No ETA: no sub-tasks ticked and no estimate to go by.")
        self.assertEqual(eta("", "  ", hour), "0 of 2 sub-tasks ticked after 1 h. No ETA: no sub-tasks ticked and no estimate to go by.")

    def test_the_status_ends_with_what_is_on_the_session_s_screen(self):
        store = stores.Store(tempfile.mkdtemp())
        tile = "- [ ] PLN-01 **One.**\n  Claude session `ab12cd34`: `claude attach ab12cd34`."
        line = pickup.status(store, "PLN-01", tile, sessions=pickup.Sessions(sessions=lambda: {"ab12cd34": "busy"}, why=lambda sid: None,
                                                                         screen=lambda sid: "running the e2e tier", now=lambda: 1795000000))
        self.assertTrue(line.endswith('On its screen (rough): "running the e2e tier".'), line)
        gone = pickup.status(store, "PLN-01", tile, sessions=pickup.Sessions(sessions=lambda: {}, why=lambda sid: None,
                                                                         screen=lambda sid: "should not be asked", now=lambda: 1795000000))
        self.assertNotIn("On its screen", gone)

    def test_the_branch_facts_come_from_the_worktree(self):
        app = Path(tempfile.mkdtemp()).resolve()
        git(app, "init", "-q", "-b", "dev")
        (app / "a.txt").write_text("a")
        git(app, "add", "-A")
        git(app, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        git(app, "switch", "-qc", "pln-01-x")
        (app / "b.txt").write_text("b")
        git(app, "add", "-A")
        git(app, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "feat: b (PLN-01)")
        (app / "c.txt").write_text("c")
        facts = pickup.git_facts(app, "dev")
        self.assertEqual((facts["ahead"], facts["last"], facts["dirty"]), (1, "feat: b (PLN-01)", 1))
        self.assertIsNone(pickup.git_facts(app / "nowhere", "dev"))

    def test_a_ready_story_has_nothing_to_merge_until_its_branch_has_a_commit_or_a_change(self):
        store = stores.Store(tempfile.mkdtemp())
        app = Path(tempfile.mkdtemp()).resolve()
        git(app, "init", "-q", "-b", "dev")
        (app / "a.txt").write_text("a")
        git(app, "add", "-A")
        git(app, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        git(app, "switch", "-qc", "pln-01-x")
        job = {"key": "PLN-01", "state": "idle", "ready": True, "repos": [{"name": "app", "worktree": str(app), "trunk": "dev"}]}
        pickup.save(store, {"inflight": ["PLN-01"], "jobs": [job]})
        self.assertTrue(pickup.nothing_to_merge(store, job))
        self.assertTrue(pickup.summary(store)["jobs"][0]["empty"])
        (app / "b.txt").write_text("b")
        self.assertFalse(pickup.nothing_to_merge(store, job))  # not committed is still something
        git(app, "add", "-A")
        git(app, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "feat: b (PLN-01)")
        self.assertFalse(pickup.nothing_to_merge(store, job))
        self.assertNotIn("empty", pickup.summary(store)["jobs"][0])
        self.assertFalse(pickup.nothing_to_merge(store, {**job, "repos": [{"name": "app", "worktree": str(app / "gone"), "trunk": "dev"}]}))

    def test_the_status_line_sits_under_the_session_line_in_bold_and_is_replaced_each_time(self):
        store = stores.Store(tempfile.mkdtemp())
        session = "  Claude session `ab12cd34`: `claude attach ab12cd34`.\n"
        board = PLANS.replace("- [ ] PLN-70 **Dark mode.** The master.\n", "- [ ] PLN-70 **Dark mode.** The master.\n" + session)
        once = reader.with_status(store, board, "PLN-70", "Status 2026-11-18 14:58: session `ab12cd34` at work.")
        self.assertIn(session + "  **Status 2026-11-18 14:58:** session `ab12cd34` at work.\n  - [ ] **Agree the scope.**\n- [ ] PLN-75", once)
        old = once.replace("  **Status 2026-11-18 14:58:** session `ab12cd34` at work.\n", "").replace(
            "  - [ ] **Agree the scope.**\n", "  - [ ] **Agree the scope.**\n  **Status 2026-11-18 14:00:** as an earlier board left it, last.\n")
        twice = reader.with_status(store, old, "PLN-70", "Status 2026-11-18 15:10: session `ab12cd34` idle.")
        self.assertEqual(twice.count("**Status "), 1)
        self.assertIn(session + "  **Status 2026-11-18 15:10:** session `ab12cd34` idle.\n  - [ ] **Agree", twice)
        bare = reader.with_status(store, PLANS, "PLN-70", "Status 2026-11-18 14:58: x.")  # no session line: the tile's last line
        self.assertIn("  - [ ] **Agree the scope.**\n  **Status 2026-11-18 14:58:** x.\n- [ ] PLN-75", bare)
        self.assertEqual(reader.with_status(store, PLANS, "PLN-99", "Status 2026-11-18 14:58: x."), PLANS)
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
            f.write(twice)
        self.assertEqual(subprocess.run(["node", str(Path(__file__).resolve().parent / "kandalf" / "check.js"), f.name], capture_output=True).returncode, 0)
        Path(f.name).unlink()


class Worktree(unittest.TestCase):
    def test_prepare_cuts_a_worktree_from_the_trunk_and_links_the_store_in(self):
        top = Path(tempfile.mkdtemp()).resolve()
        app, plans = top / "app", top / "plans"
        (app / "docs").mkdir(parents=True)
        plans.mkdir()
        (plans / "board.json").write_text(json.dumps({"app": "../app", "trunk": "dev"}))
        (app / "docs" / "plans").symlink_to("../../plans")
        (app / ".gitignore").write_text("docs/plans\n")
        git(app, "init", "-q", "-b", "dev")
        git(app, "add", "-A")
        git(app, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        git(app, "switch", "-qc", "elsewhere")  # the app's own checkout is on some other branch
        st = stores.Store(plans)
        job = {"key": "PLN-07", "title": "Small thing"}
        path, branch = pickup.prepare(st, job)
        self.assertEqual((path, branch), (top / "app" / ".worktrees" / "pln-07", "pln-07-small-thing"))
        head = subprocess.run(["git", "-C", str(path), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True)
        self.assertEqual(head.stdout.strip(), "pln-07-small-thing")
        self.assertEqual((path / "docs" / "plans").resolve(), plans)
        self.assertEqual(pickup.prepare(st, job), (path, branch))  # again: the same worktree, untouched

    def app_with_store(self, gitignore):
        top = Path(tempfile.mkdtemp()).resolve()
        app, plans = top / "app", top / "plans"
        (app / "docs").mkdir(parents=True)
        plans.mkdir()
        (plans / "board.json").write_text(json.dumps({"app": "../app", "trunk": "dev"}))
        (app / "docs" / "plans").symlink_to("../../plans")
        (app / ".gitignore").write_text(gitignore)
        git(app, "init", "-q", "-b", "dev")
        git(app, "add", "-A")
        git(app, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        return app, stores.Store(plans)

    def exclude(self, app):
        found = app / ".git" / "info" / "exclude"
        return found.read_text() if found.is_file() else ""

    def test_a_worktree_inside_the_app_is_kept_out_of_the_app_s_git_status(self):
        app, st = self.app_with_store("docs/plans\n")
        pickup.prepare(st, {"key": "PLN-07", "title": "Small thing"})
        pickup.prepare(st, {"key": "PLN-08", "title": "Next thing"})
        self.assertEqual(subprocess.run(["git", "-C", str(app), "status", "--porcelain"], capture_output=True, text=True).stdout, "")
        self.assertEqual(self.exclude(app).count("/.worktrees/"), 1)  # once, for every story's worktree

    def test_an_app_that_already_ignores_its_worktrees_gets_no_exclude_line(self):
        app, st = self.app_with_store("docs/plans\n.worktrees/\n")
        pickup.prepare(st, {"key": "PLN-07", "title": "Small thing"})
        self.assertNotIn(".worktrees", self.exclude(app))

    def test_a_worktree_beside_the_app_gets_no_exclude_line(self):
        app, st = self.app_with_store("docs/plans\n")
        (st.dir / "board.json").write_text(json.dumps({"app": "../app", "trunk": "dev", "worktree": "{app}-{key}"}))
        st = stores.Store(st.dir)
        path, _ = pickup.prepare(st, {"key": "PLN-07", "title": "Small thing"})
        self.assertEqual(path, app.parent / "app-pln-07")
        self.assertNotIn("pln-07", self.exclude(app))


class Tidy(unittest.TestCase):
    """An archived story's worktree and branch go, when nothing would be lost."""

    def setUp(self):
        self.top = top = Path(tempfile.mkdtemp()).resolve()
        self.app, plans = top / "app", top / "plans"
        (self.app / "docs").mkdir(parents=True)
        plans.mkdir()
        (plans / "board.json").write_text(json.dumps({"app": "../app", "trunk": "dev"}))
        (self.app / "docs" / "plans").symlink_to("../../plans")
        (self.app / "README").write_text("app\n")
        git(self.app, "init", "-q", "-b", "dev")
        self.commit(self.app, "init")
        self.store = stores.Store(plans)
        self.path, self.branch = pickup.prepare(self.store, {"key": "PLN-07", "title": "Small thing"})
        (self.path / "feature").write_text("done\n")
        self.commit(self.path, "the work")
        self.tile = ("- [x] PLN-07 **Small thing.**\n  Claude session `ab12cd34`: `claude attach ab12cd34`. "
                     f"Branch `{self.branch}`, worktree `{pickup.worktree_label(self.store, self.path)}`. Model `opus`. Started {DAY}.")

    def commit(self, repo, message):
        git(repo, "add", "-A")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)

    def has_branch(self):
        return pickup._git(self.app, "rev-parse", "--verify", "--quiet", f"refs/heads/{self.branch}").returncode == 0

    def tidy(self, merged=True, sessions=lambda: {}, there=False):
        self.retired = []
        return pickup.tidy(self.store, self.tile, merged=lambda r, b: merged,
                           sessions=pickup.Sessions(sessions=sessions, retire=lambda sid: self.retired.append(sid) or there))

    def test_tidying_closes_the_sessions_the_storys_session_replaced_too(self):
        self.retired = []
        said = pickup.tidy(self.store, self.tile, merged=lambda r, b: True, job={"earlier": ["old1", "ab12cd34", "old2"]},
                           sessions=pickup.Sessions(sessions=lambda: {}, retire=lambda sid: self.retired.append(sid) or True))
        self.assertEqual((said[:3], self.retired), (["closed session ab12cd34", "closed session old1", "closed session old2"], ["ab12cd34", "old1", "old2"]))

    def test_a_landed_story_loses_its_worktree_and_its_branch(self):
        said = self.tidy()
        self.assertEqual(said[0], "removed worktree pln-07")
        self.assertRegex(said[1], r"^deleted branch pln-07-small-thing \(was [0-9a-f]{7,}\)$")
        self.assertFalse(self.path.exists())
        self.assertFalse(self.has_branch())
        self.assertEqual(self.tidy(), [])  # nothing left to do

    def test_its_session_is_closed_first_when_it_is_still_listed(self):
        said = self.tidy(sessions=lambda: {"ab12cd34": "idle"}, there=True)
        self.assertEqual(said[:2], ["closed session ab12cd34", "removed worktree pln-07"])
        self.assertEqual(self.retired, ["ab12cd34"])

    def test_a_session_is_closed_even_when_the_worktree_and_branch_are_gone(self):
        self.tidy()
        self.assertEqual(self.tidy(there=True), ["closed session ab12cd34"])

    def test_a_branch_that_is_not_in_the_trunk_keeps_both(self):
        self.assertEqual(self.tidy(merged=False), ["kept branch pln-07-small-thing and worktree pln-07 and session ab12cd34: the branch isn't in dev yet"])
        self.assertTrue(self.path.exists() and self.has_branch())
        self.assertEqual(self.retired, [])

    def test_uncommitted_work_keeps_both(self):
        (self.path / "scratch").write_text("not committed\n")
        self.assertEqual(self.tidy(), ["kept branch pln-07-small-thing and worktree pln-07 and session ab12cd34: 1 uncommitted file in the worktree"])
        self.assertTrue(self.path.exists() and self.has_branch())

    def test_a_session_still_at_work_keeps_both(self):
        self.assertEqual(self.tidy(sessions=lambda: {"ab12cd34": "busy"}),
                         ["kept branch pln-07-small-thing and worktree pln-07 and session ab12cd34: the session is still at work"])
        self.assertTrue(self.path.exists() and self.has_branch())

    def test_the_branch_goes_when_the_worktree_is_already_gone(self):
        git(self.app, "worktree", "remove", "--force", str(self.path))
        self.assertRegex(self.tidy()[0], "^deleted branch pln-07-small-thing")

    def test_a_tile_that_lost_its_session_line_goes_by_the_board_s_record_of_the_pickup(self):
        job = {"key": "PLN-07", "id": "ab12cd34", "branch": self.branch, "worktree": str(self.path)}
        said = pickup.tidy(self.store, "- [x] PLN-07 **Small thing.**\n  Merged.", merged=lambda r, b: True, job=job,
                           sessions=pickup.Sessions(sessions=lambda: {}, retire=lambda sid: True))
        self.assertEqual(said[:2], ["closed session ab12cd34", "removed worktree pln-07"])
        self.assertFalse(self.path.exists() or self.has_branch())

    def test_a_deleted_story_loses_its_session_and_worktree_but_keeps_a_branch_with_commits(self):
        (self.path / "scratch").write_text("not committed\n")
        pickup.save(self.store, {"inflight": ["PLN-07"], "jobs": [{"key": "PLN-07", "id": "ab12cd34", "state": "started"}]})
        retired = []
        said = pickup.discard(self.store, "PLN-07", self.tile, sessions=pickup.Sessions(retire=lambda sid: retired.append(sid) or True))
        self.assertEqual(said, ["closed session ab12cd34", "removed worktree pln-07",
                                "kept branch pln-07-small-thing: 1 commit not in dev"])
        self.assertEqual(retired, ["ab12cd34"])
        self.assertFalse(self.path.exists())
        self.assertTrue(self.has_branch())
        self.assertEqual([j["state"] for j in pickup.load(self.store)["jobs"]], ["ended"])

    def test_a_deleted_story_with_no_commits_loses_its_branch_too(self):
        git(self.path, "reset", "-q", "--hard", "HEAD~1")
        said = pickup.discard(self.store, "PLN-07", self.tile, sessions=pickup.Sessions(retire=lambda sid: False))
        self.assertEqual(said, ["removed worktree pln-07", "deleted branch pln-07-small-thing"])
        self.assertFalse(self.has_branch())

    def test_a_deleted_tile_that_was_never_picked_up_touches_nothing(self):
        self.assertEqual(pickup.discard(self.store, "PLN-99", "- [ ] PLN-99 **Other.**"), [])
        self.assertTrue(self.path.exists() and self.has_branch())

    def test_a_story_archived_behind_the_server_s_back_is_tidied_on_the_next_look(self):
        from kandalf import serve
        pickup.save(self.store, {"inflight": None, "jobs": [
            {"key": "PLN-07", "id": "", "state": "ended", "branch": self.branch, "worktree": str(self.path)}]})
        git(self.app, "merge", "-q", "--ff-only", self.branch)
        plans = self.store.dir
        (plans / "build.md").write_text("# Plans\n\n## Done\n\n- [x] PLN-07 **Small thing.**\n")
        (plans / "archive").mkdir()
        (plans / "archive" / "archived.md").write_text("# Archived plans\n\n## Archived\n")
        told = set()
        serve.tidy_stragglers(self.store, told)  # still on the board: left alone
        self.assertTrue(self.path.exists())
        (plans / "build.md").write_text("# Plans\n\n## Done\n")
        (plans / "archive" / "archived.md").write_text("# Archived plans\n\n## Archived\n\n- [x] PLN-07 **Small thing.**\n")
        serve.tidy_stragglers(self.store, told)
        self.assertFalse(self.path.exists() or self.has_branch())
        self.assertIn(("tidied", "PLN-07"), told)

    def test_a_tile_without_a_session_line_is_left_alone(self):
        self.assertEqual(pickup.tidy(self.store, "- [x] PLN-08 **Other.** Branch `dev`.", merged=lambda r, b: True), [])

    def test_a_store_with_tidy_off_keeps_the_worktree_the_branch_and_the_session(self):
        (self.store.dir / "board.json").write_text(json.dumps({"app": "../app", "trunk": "dev", "tidy": False}))
        self.store = stores.Store(self.store.dir)
        self.assertEqual(self.tidy(sessions=lambda: {"ab12cd34": "idle"}, there=True), [])
        self.assertTrue(self.path.exists() and self.has_branch())
        self.assertEqual(self.retired, [])

    def test_a_done_story_on_a_default_named_branch_is_outlined_until_it_is_merged(self):
        top = Path(tempfile.mkdtemp()).resolve()
        app, plans = top / "app", top / "plans"
        app.mkdir()
        plans.mkdir()
        (plans / "board.json").write_text(json.dumps({"app": "../app", "trunk": "dev"}))
        (app / "README").write_text("app\n")
        git(app, "init", "-q", "-b", "dev")
        git(app, "add", "-A")
        git(app, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        st = stores.Store(plans)
        job = {"key": "PLN-07", "title": "Small thing"}
        path, name = pickup.prepare(st, job)
        self.assertEqual(name, "pln-07-small-thing")  # no slash in it
        (path / "feature").write_text("done\n")
        git(path, "add", "feature")
        git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "the work (PLN-07)")
        started = {**job, "id": "ab12cd34", "branch": name, "worktree": str(path), "model": "opus", "started": 1795000000}
        board = serve.with_session(st, "## Done\n\n- [x] PLN-07 **Small thing.**\n", started)
        self.assertEqual(serve.unmerged_done(st, board), {"PLN-07": ["pln-07-small-thing"]})
        git(app, "merge", "-q", "--ff-only", name)
        self.assertEqual(serve.unmerged_done(st, board), {})


class LandedByKey(unittest.TestCase):
    """A Done tile whose branch was rebased and squashed by hand onto a trunk that has changed the same lines since."""

    def setUp(self):
        top = Path(tempfile.mkdtemp()).resolve()
        self.app, plans = top / "app", top / "plans"
        self.app.mkdir()
        plans.mkdir()
        (plans / "board.json").write_text(json.dumps({"app": "../app", "trunk": "dev"}))
        self.store = stores.Store(plans)
        git(self.app, "init", "-q", "-b", "dev")
        self.commit("init", 100, "one\n")
        for branch in ("feat/first-try", "feat/small-thing"):
            git(self.app, "switch", "-q", "-c", branch, "dev")
            self.commit("the work", 200, branch + "\n")
        git(self.app, "switch", "-q", "dev")
        self.board = "## Done\n\n- [x] PLN-07 **Small thing.** Branch `feat/small-thing`, after `feat/first-try`.\n"

    def commit(self, message, at, text):
        """Commit text as the one file, with the commit time at seconds after a fixed one."""
        (self.app / "file").write_text(text)
        git(self.app, "add", "-A")
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": f"{1795000000 + at} +0000"}):
            git(self.app, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)

    def unmerged(self):
        return serve.unmerged_done(self.store, self.board).get("PLN-07", [])

    def test_a_trunk_commit_with_the_key_made_after_the_branches_last_ones_has_landed_them(self):
        self.commit("feat: small thing (PLN-07)", 300, "landed\n")
        self.commit("feat: something else", 400, "changed since\n")
        self.assertEqual(self.unmerged(), [])

    def test_work_committed_on_the_branch_after_that_is_not_merged(self):
        self.commit("feat: small thing (PLN-07)", 300, "landed\n")
        git(self.app, "switch", "-q", "feat/small-thing")
        self.commit("more work", 400, "more\n")
        git(self.app, "switch", "-q", "dev")
        self.assertEqual(self.unmerged(), ["feat/small-thing"])

    def test_another_story_s_key_or_a_key_only_in_the_body_does_not_count(self):
        self.commit("feat: other (PLN-071)", 300, "other\n")
        self.commit("feat: another\n\nBears on PLN-07.", 400, "another\n")
        self.assertEqual(self.unmerged(), ["feat/small-thing", "feat/first-try"])

    def test_a_reverted_landing_does_not_count(self):
        self.commit("feat: small thing (PLN-07)", 300, "landed\n")
        self.commit('Revert "feat: small thing (PLN-07)"', 400, "one\n")
        self.assertEqual(self.unmerged(), ["feat/small-thing", "feat/first-try"])

    def test_tidying_still_asks_git_alone(self):
        self.commit("feat: small thing (PLN-07)", 300, "landed\n")
        self.assertIs(serve._branch_merged(self.store, "feat/small-thing"), False)


class TidyMerged(unittest.TestCase):
    """A story merged from the board and in Done is tidied at once, and its branch on the remote goes when that is safe."""

    def setUp(self):
        self.top = top = Path(tempfile.mkdtemp()).resolve()
        self.app, plans, self.origin = top / "app", top / "plans", top / "origin.git"
        (self.app / "docs").mkdir(parents=True)
        plans.mkdir()
        (plans / "board.json").write_text(json.dumps({"app": "../app", "trunk": "dev"}))
        (self.app / "docs" / "plans").symlink_to("../../plans")
        (self.app / "README").write_text("app\n")
        git(self.app, "init", "-q", "-b", "dev")
        self.commit(self.app, "init")
        git(top, "init", "-q", "--bare", str(self.origin))  # the remote is always a bare repo in a temp dir
        git(self.app, "remote", "add", "origin", str(self.origin))
        self.store = stores.Store(plans)
        self.path, self.branch = pickup.prepare(self.store, {"key": "PLN-07", "title": "Small thing"})
        (self.path / "feature").write_text("done\n")
        self.commit(self.path, "the work")
        self.tile = ("- [x] PLN-07 **Small thing.**\n  Claude session `ab12cd34`: `claude attach ab12cd34`. "
                     f"Branch `{self.branch}`, worktree `{pickup.worktree_label(self.store, self.path)}`. Model `opus`. Started {DAY}.")
        self.clock = 5000
        self.said = []
        self.set_job()
        quiet = contextlib.redirect_stdout(io.StringIO())  # a reply logs to the console
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def set_job(self, **extra):
        job = {"key": "PLN-07", "title": "Small thing", "id": "ab12cd34", "state": "ended", "tidy": True,
               "branch": self.branch, "worktree": str(self.path), **extra}
        pickup.save(self.store, {"inflight": [], "jobs": [job]})

    def commit(self, repo, message):
        git(repo, "add", "-A")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)

    def merge_into_trunk(self):
        git(self.app, "merge", "-q", "--ff-only", self.branch)

    def has_branch(self):
        return pickup._git(self.app, "rev-parse", "--verify", "--quiet", f"refs/heads/{self.branch}").returncode == 0

    def on_origin(self, ref):
        got = subprocess.run(["git", "-C", str(self.origin), "rev-parse", "--verify", "--quiet", f"refs/heads/{ref}"], capture_output=True)
        return got.returncode == 0

    def push(self, *refs):
        git(self.app, "push", "-q", "origin", *refs)  # only ever to the bare repo in the temp dir

    def board(self, column="Done"):
        tile = self.tile if column == "Done" else self.tile.replace("[x]", "[ ]")
        return reader.Snapshot(self.store, {self.store.build: f"## In flight\n\n## Parked\n\n## Done\n\n".replace(f"## {column}\n\n", f"## {column}\n\n{tile}\n\n")})

    def job(self):
        return pickup.load(self.store)["jobs"][-1]

    def run_it(self, snap=None, later=0, sessions=lambda: {}):
        self.clock += later
        return pickup.tidy_merged(self.store, snap or self.board(),
                                  sessions=pickup.Sessions(sessions=sessions, retire=lambda sid: True),
                                  now=self.clock, log=self.said.append)

    def reply(self, actions, state="idle", parked=False):
        fake = Fake(now=lambda: 9000)
        fake.live.add("s1")
        fake.idle.add("s1")
        job = {"key": "PLN-07", "title": "Small thing", "id": "s1", "session": "s1-full", "state": state,
               "branch": self.branch, "worktree": str(self.path), **({"parked": True} if parked else {})}
        pickup.save(self.store, {"inflight": [], "jobs": [job]})
        return pickup.reply(self.store, "PLN-07", "", actions, sessions=fake)

    def test_a_squash_without_a_merge_is_refused_for_a_parked_story(self):
        self.assertEqual(self.reply(["squash"], parked=True), "PLN-07 is parked: it is squashed when it is merged, so tick Merge too")
        self.assertEqual(self.reply(["squash", "push"], parked=True), "PLN-07 is parked: it is squashed when it is merged, so tick Merge too")

    def test_a_squash_with_a_merge_is_sent_for_a_parked_story(self):
        self.assertIsNone(self.reply(["squash", "merge"], parked=True))

    def test_a_squash_alone_is_still_sent_for_a_story_in_flight(self):
        self.assertIsNone(self.reply(["squash"]))

    def test_a_merge_reply_marks_the_story_to_be_tidied(self):
        self.assertIsNone(self.reply(["merge"]))
        self.assertTrue(self.job()["tidy"])

    def test_a_reply_without_a_merge_does_not_mark_the_story(self):
        self.assertIsNone(self.reply(["push"]))
        self.assertNotIn("tidy", self.job())

    def test_a_story_merged_from_the_board_and_in_done_is_tidied(self):
        self.merge_into_trunk()
        said = self.run_it()
        self.assertIn("removed worktree pln-07", said)
        self.assertFalse(self.path.exists() or self.has_branch())
        self.assertNotIn("tidy", self.job())

    def test_a_story_whose_merge_did_not_land_is_left_alone(self):
        self.merge_into_trunk()
        for column in ("In flight", "Parked"):
            self.assertEqual(self.run_it(self.board(column)), [])
            self.assertTrue(self.path.exists() and self.has_branch())
            self.assertTrue(self.job()["tidy"])

    def test_a_story_in_done_whose_branch_is_not_in_the_trunk_is_kept_and_said_once(self):
        self.assertEqual(self.run_it(), [])
        self.assertEqual(len(self.said), 1)
        self.assertIn("the branch isn't in dev yet", self.said[0])
        self.run_it(later=60)
        self.assertEqual(len(self.said), 1)
        self.assertTrue(self.path.exists() and self.has_branch() and self.job()["tidy"])
        self.merge_into_trunk()
        self.assertIn("removed worktree pln-07", self.run_it(later=60))
        self.assertNotIn("tidy", self.job())

    def test_a_story_whose_tile_leaves_done_unmerged_loses_its_tidy_mark(self):
        for column in ("Parked", "In flight"):
            self.set_job()
            self.run_it(later=60)  # in Done, its branch not in the trunk: kept
            self.assertEqual((self.job()["tidy"], self.job()["tidy_in_done"]), (True, True))
            self.run_it(self.board(column), later=60)
            self.assertEqual([k for k in ("tidy", "tidy_in_done", "tidy_said", "remote") if k in self.job()], [], column)
        self.merge_into_trunk()
        self.assertEqual(self.run_it(later=60), [])  # back in Done much later: nothing is tidied at once
        self.assertTrue(self.path.exists() and self.has_branch())

    def test_a_story_told_to_merge_keeps_its_mark_until_its_tile_has_been_in_done(self):
        self.merge_into_trunk()
        self.run_it(self.board("Parked"))
        self.assertTrue(self.job()["tidy"])
        self.assertIn("removed worktree pln-07", self.run_it(later=60))

    def test_a_new_message_to_the_session_takes_the_tidy_mark_off(self):
        self.assertIsNone(self.reply(["merge"]))
        self.assertTrue(self.job()["tidy"])
        fake = Fake(now=lambda: 9100)
        fake.live.add("s1")
        fake.idle.add("s1")
        self.assertIsNone(pickup.reply(self.store, "PLN-07", "hold on, don't merge yet", sessions=fake))
        self.assertNotIn("tidy", self.job())

    def test_a_story_whose_branch_is_being_rebased_is_tidied_at_a_later_look(self):
        self.merge_into_trunk()
        with ledger.Ledger(self.store).change() as state:
            state["rebasing"]["PLN-07/app"] = {"worktree": str(self.path), "branch": self.branch, "tip": "0" * 40, "at": self.clock}
        self.assertEqual(self.run_it(), [])
        self.assertTrue(self.path.exists() and self.has_branch() and self.job()["tidy"])
        with ledger.Ledger(self.store).change() as state:
            state["rebasing"].clear()
        self.assertIn("removed worktree pln-07", self.run_it(later=60))

    def test_a_story_whose_session_is_still_at_work_is_not_tidied_yet(self):
        self.set_job(state="started")
        self.assertEqual(self.run_it(sessions=lambda: {"ab12cd34": "busy"}), [])
        self.assertTrue(self.path.exists() and self.has_branch() and self.job()["tidy"])

    def test_the_branch_is_deleted_on_the_remote_when_the_trunk_is_pushed(self):
        self.merge_into_trunk()
        self.push("dev", self.branch)
        self.assertTrue(self.on_origin(self.branch))
        said = self.run_it()
        self.assertTrue(any("deleted branch" in l for l in said))
        self.assertFalse(self.on_origin(self.branch))
        self.assertTrue(self.on_origin("dev"))
        self.assertNotIn("remote", self.job())

    def test_the_remote_branch_stays_while_the_trunk_is_not_pushed_and_goes_once_it_is(self):
        self.push(self.branch)
        self.merge_into_trunk()
        self.run_it()
        self.assertTrue(self.on_origin(self.branch))
        self.assertTrue(any("can't be shown to be in origin/dev" in l for l in self.said))
        self.assertEqual(list(self.job()["remote"]), ["app"])
        self.push("dev")
        self.run_it(later=pickup.REMOTE_RETRY + 1)
        self.assertFalse(self.on_origin(self.branch))
        self.assertNotIn("remote", self.job())

    def test_a_branch_never_pushed_asks_nothing_of_the_remote(self):
        self.merge_into_trunk()
        with mock.patch.object(pickup, "_push_delete") as pushed:
            self.run_it()
            self.run_it(later=pickup.REMOTE_RETRY + 1)
        pushed.assert_not_called()
        self.assertFalse(self.has_branch())
        self.assertNotIn("remote", self.job())

    def test_a_remote_delete_that_fails_is_tried_again_no_sooner_than_ten_minutes(self):
        self.merge_into_trunk()
        self.push("dev", self.branch)
        failing = mock.Mock(return_value=(False, "remote: permission denied"))
        with mock.patch.object(pickup, "_push_delete", failing):
            self.run_it()
            self.assertEqual(failing.call_count, 1)
            self.run_it(later=pickup.REMOTE_RETRY - 1)
            self.assertEqual(failing.call_count, 1)
            self.run_it(later=2)
            self.assertEqual(failing.call_count, 2)
        self.assertTrue(self.on_origin(self.branch))
        self.assertIn("remote", self.job())
        self.assertEqual(len([l for l in self.said if "permission denied" in l]), 1)  # said once while it does not change
        self.run_it(later=pickup.REMOTE_RETRY + 1)
        self.assertFalse(self.on_origin(self.branch))

    def test_a_story_merged_by_hand_is_not_tidied_at_once(self):
        self.set_job()
        pickup.save(self.store, {"inflight": [], "jobs": [{k: v for k, v in self.job().items() if k != "tidy"}]})
        self.merge_into_trunk()
        self.assertEqual(self.run_it(), [])
        self.assertTrue(self.path.exists() and self.has_branch())

    def test_tidy_false_keeps_everything(self):
        (self.store.dir / "board.json").write_text(json.dumps({"app": "../app", "trunk": "dev", "tidy": False}))
        self.store = stores.Store(self.store.dir)
        self.merge_into_trunk()
        self.push("dev", self.branch)
        self.assertEqual(self.run_it(), [])
        self.assertTrue(self.path.exists() and self.has_branch() and self.on_origin(self.branch))
        self.assertTrue(self.job()["tidy"])

    def test_a_tidy_that_keeps_everything_deletes_nothing_on_the_remote(self):
        self.merge_into_trunk()
        self.push("dev", self.branch)
        (self.path / "scratch").write_text("not committed\n")
        self.run_it()
        self.assertTrue(self.on_origin(self.branch) and self.has_branch())

    def test_only_the_storys_branch_is_deleted_on_the_remote(self):
        git(self.app, "branch", "other")
        self.merge_into_trunk()
        self.push("dev", self.branch, "other")
        self.run_it()
        self.assertFalse(self.on_origin(self.branch))
        self.assertTrue(self.on_origin("dev") and self.on_origin("other"))

    def test_a_remote_branch_is_kept_when_the_trunk_was_rewound_after_the_first_try(self):
        self.push("dev")
        self.push(self.branch)
        self.merge_into_trunk()
        self.run_it()  # the trunk with the merge isn't on origin: it stays
        self.assertTrue(self.on_origin(self.branch) and not self.has_branch())
        git(self.app, "reset", "-q", "--hard", "origin/dev")  # the merge is thrown away, the remote branch is the only copy
        self.run_it(later=pickup.REMOTE_RETRY + 1)
        self.assertTrue(self.on_origin(self.branch))

    def test_a_remote_branch_is_kept_when_the_local_branch_was_gone_before_the_tidy(self):
        self.push("dev")
        self.push(self.branch)
        git(self.app, "worktree", "remove", "--force", str(self.path))
        git(self.app, "branch", "-q", "-D", self.branch)  # in the temp repo only
        self.run_it()
        self.run_it(later=pickup.REMOTE_RETRY + 1)
        self.assertTrue(self.on_origin(self.branch))
        self.assertNotIn("tidy", self.job())

    def test_a_remote_branch_ahead_of_the_local_one_is_kept(self):
        self.push("dev")
        (self.path / "more").write_text("pushed from elsewhere\n")
        self.commit(self.path, "more work")
        self.push(self.branch)
        git(self.path, "reset", "-q", "--hard", "HEAD~1")
        self.merge_into_trunk()
        self.push("dev")
        self.run_it()
        self.run_it(later=pickup.REMOTE_RETRY + 1)
        self.assertTrue(self.on_origin(self.branch))

    @NEEDS_MERGE_TREE
    def test_a_branch_pushed_before_a_rebase_goes_once_the_rebased_trunk_is_pushed(self):
        self.push("dev", self.branch)
        (self.app / "other").write_text("trunk moved\n")
        self.commit(self.app, "trunk moves")
        git(self.path, "rebase", "-q", "dev")
        self.merge_into_trunk()
        self.push("dev")  # the branch on origin has the old commits: not ancestors of dev
        self.run_it()
        self.assertFalse(self.on_origin(self.branch))

    @NEEDS_MERGE_TREE
    def test_a_squash_merged_branch_goes_though_the_remote_trunk_moved_on_after_it(self):
        git(self.app, "merge", "-q", "--squash", self.branch)
        self.commit(self.app, "the squash")
        self.push("dev", self.branch)
        other = self.top / "other"
        git(self.top, "clone", "-q", str(self.origin), str(other))
        git(other, "checkout", "-q", "dev")
        (other / "feature").write_text("changed after the squash\n")
        git(other, "add", "-A")
        git(other, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "trunk moves on")
        git(other, "push", "-q", "origin", "dev")  # to the bare repo in the temp dir
        git(self.app, "fetch", "-q", "origin")
        self.run_it()
        self.assertFalse(self.on_origin(self.branch))

    def test_a_remote_branch_that_moved_on_after_the_check_is_not_deleted(self):
        self.push("dev", self.branch)
        self.merge_into_trunk()
        self.push("dev")
        other = self.top / "other"
        git(self.top, "clone", "-q", str(self.origin), str(other))
        git(other, "checkout", "-q", self.branch)
        (other / "late").write_text("pushed after the check's ref was read\n")
        git(other, "add", "-A")
        git(other, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "late")
        git(other, "push", "-q", "origin", self.branch)  # to the bare repo; the app's remote-tracking ref is stale
        self.run_it()
        self.assertTrue(self.on_origin(self.branch))
        self.assertIn("remote", self.job())

    def test_a_story_in_two_repos_deletes_only_where_the_remote_trunk_has_the_merge(self):
        api, api_origin = self.top / "api", self.top / "api-origin.git"
        api.mkdir()
        git(api, "init", "-q", "-b", "dev")
        (api / "README").write_text("api\n")
        self.commit(api, "init")
        git(self.top, "init", "-q", "--bare", str(api_origin))
        git(api, "remote", "add", "origin", str(api_origin))
        (self.store.dir / "board.json").write_text(json.dumps({"app": "../app", "trunk": "dev", "repos": {"api": "../api"}}))
        self.store = stores.Store(self.store.dir)
        git(self.app, "worktree", "remove", "--force", str(self.path))
        git(self.app, "branch", "-q", "-D", self.branch)
        job = {"key": "PLN-07", "title": "Small thing"}
        cuts, _ = pickup.prepare_all(self.store, job, [self.store.repo("app"), self.store.repo("api")])
        for cut in cuts:
            wt = Path(cut["worktree"])
            (wt / "feature").write_text("done\n")
            self.commit(wt, "the work")
        self.set_job(repos=cuts, worktree=cuts[0]["worktree"])
        for repo in (self.app, api):
            git(repo, "push", "-q", "origin", "dev")
            git(repo, "merge", "-q", "--ff-only", self.branch)
            git(repo, "push", "-q", "origin", self.branch)
        git(self.app, "push", "-q", "origin", "dev")  # only app's origin has the trunk with the merge
        self.tile = "- [x] PLN-07 **Small thing.**"
        self.run_it()
        got = lambda origin_dir: subprocess.run(["git", "-C", str(origin_dir), "rev-parse", "--verify", "--quiet", f"refs/heads/{self.branch}"],
                                                capture_output=True).returncode == 0
        self.assertFalse(got(self.origin))
        self.assertTrue(got(api_origin))
        self.assertEqual(list(self.job()["remote"]), ["api"])

    def test_a_story_cut_from_a_base_branch_goes_by_that_branch(self):
        git(self.app, "branch", "release", "dev")
        self.push("dev", "release", self.branch)
        git(self.app, "checkout", "-q", "release")
        self.merge_into_trunk()
        git(self.app, "checkout", "-q", "dev")
        self.push("release")  # release has the merge on origin, dev doesn't
        self.set_job(repos=[{"name": "app", "worktree": str(self.path), "trunk": "release"}])
        self.run_it()
        self.assertFalse(self.on_origin(self.branch))

    def test_a_merge_reply_that_interrupts_a_session_at_work_marks_the_job(self):
        self.assertIsNone(self.reply(["merge"], state="started"))
        self.assertTrue(self.job()["tidy"])

    def test_a_remote_entry_is_given_to_the_job_that_was_read(self):
        self.merge_into_trunk()
        self.push("dev", self.branch)
        real = pickup._tidy_merged_one

        def with_a_newer_job(store, job, *args):
            state = pickup.load(store)
            state["jobs"].append({"key": "PLN-07", "title": "Small thing", "id": "new1", "state": "started", "branch": self.branch})
            pickup.save(store, state)
            return real(store, job, *args)
        with mock.patch.object(pickup, "_tidy_merged_one", with_a_newer_job):
            self.run_it()
        self.assertNotIn("remote", pickup.load(self.store)["jobs"][-1])
        self.assertNotIn("tidy", pickup.load(self.store)["jobs"][0])

    def test_a_story_waiting_to_be_tidied_or_to_lose_its_remote_branch_is_pending(self):
        self.assertTrue(pickup.pending(self.store))
        pickup.save(self.store, {"inflight": [], "jobs": [{"key": "PLN-07", "title": "Small thing", "id": "a", "state": "ended", "remote": {"app": {}}}]})
        self.assertTrue(pickup.pending(self.store))
        pickup.save(self.store, {"inflight": [], "jobs": [{"key": "PLN-07", "title": "Small thing", "id": "a", "state": "ended"}]})
        self.assertFalse(pickup.pending(self.store))

    def test_a_remote_branch_is_kept_when_a_failed_look_left_an_entry_and_the_local_branch_was_deleted_after(self):
        self.push("dev", self.branch)  # work pushed, never merged
        self.run_it()
        self.assertTrue(self.has_branch() and self.on_origin(self.branch))
        git(self.app, "worktree", "remove", "--force", str(self.path))
        git(self.app, "branch", "-q", "-D", self.branch)  # in the temp repo only
        self.run_it(later=pickup.REMOTE_RETRY + 1)
        self.run_it(later=2 * pickup.REMOTE_RETRY + 2)
        self.assertTrue(self.on_origin(self.branch))

    def test_a_remote_branch_with_work_after_a_marker_squash_is_kept(self):
        git(self.app, "merge", "-q", "--squash", self.branch)
        self.commit(self.app, f"Squash of {self.branch}")
        (self.path / "feature").write_text("done, and more after the squash\n")
        self.commit(self.path, "late work")
        self.push("dev", self.branch)
        self.run_it()
        self.run_it(later=pickup.REMOTE_RETRY + 1)
        self.assertTrue(self.on_origin(self.branch))

    def test_a_branch_named_like_a_ref_path_never_names_the_trunk_on_the_remote(self):
        self.push("dev")
        git(self.app, "push", "-q", "origin", "dev:refs/heads/heads/dev")
        git(self.app, "fetch", "-q", "origin")
        subprocess.run(["git", "-C", str(self.origin), "update-ref", "-d", "refs/heads/heads/dev"], check=True)  # the bare repo in the temp dir
        self.assertFalse(pickup.drop_remote(self.app, "origin", "heads/dev", "dev")[0])
        self.assertTrue(self.on_origin("dev"))

    def test_a_story_kept_on_one_look_and_tidied_on_the_next_deletes_by_the_entry_of_the_look_that_tidied(self):
        self.merge_into_trunk()
        self.push("dev", self.branch)
        (self.path / "scratch").write_text("not committed\n")
        self.run_it()
        self.assertTrue(self.has_branch() and self.on_origin(self.branch))
        (self.path / "scratch").unlink()
        self.run_it(later=pickup.REMOTE_RETRY + 1)
        self.assertFalse(self.on_origin(self.branch))

    def kept_with_an_entry(self):
        """A look that kept everything (an uncommitted file) after noting where the merged branch was pushed."""
        self.push("dev", self.branch)
        self.merge_into_trunk()
        (self.path / "scratch").write_text("x\n")
        self.run_it()
        self.assertEqual(list(self.job()["remote"]), ["app"])

    def test_a_look_whose_trunk_was_rewound_replaces_the_last_looks_entry_with_none(self):
        self.kept_with_an_entry()
        git(self.app, "reset", "-q", "--hard", "origin/dev")  # the merge is thrown away
        self.run_it(later=pickup.REMOTE_RETRY + 1)
        self.assertNotIn("remote", self.job())
        self.assertTrue(self.on_origin(self.branch))

    def test_a_look_after_new_work_was_pushed_drops_the_entry_even_when_tidy_fails(self):
        for error in (OSError("boom"), RuntimeError("boom")):
            with self.subTest(error=type(error).__name__):
                self.setUp()
                self.kept_with_an_entry()
                (self.path / "feature").write_text("more\n")
                self.commit(self.path, "more work")
                self.push(self.branch)
                with mock.patch.object(pickup, "tidy", side_effect=error):
                    if isinstance(error, OSError):
                        self.run_it(later=pickup.REMOTE_RETRY + 1)
                    else:
                        with self.assertRaises(RuntimeError):
                            self.run_it(later=pickup.REMOTE_RETRY + 1)
                self.assertNotIn("remote", self.job())
                self.assertTrue(self.job()["tidy"] and self.on_origin(self.branch))

    def test_a_story_with_no_repos_left_drops_an_entry_it_had(self):
        self.push("dev", self.branch)
        state = pickup.load(self.store)
        job = state["jobs"][-1]
        job.pop("worktree")
        job["repos"] = []
        job["remote"] = {"app": {"remote": "origin", "branch": self.branch, "trunk": "dev",
                                 "tip": pickup._rev(self.app, f"refs/heads/{self.branch}"), "trunk_at": pickup._rev(self.app, "refs/heads/dev")}}
        pickup.save(self.store, state)
        self.run_it()
        self.run_it(later=pickup.REMOTE_RETRY + 1)
        self.assertNotIn("remote", self.job())
        self.assertTrue(self.on_origin(self.branch))

    def test_the_watch_notes_the_same_time_for_its_tidy_and_the_remote_try(self):
        self.push(self.branch)  # its trunk isn't on origin: the delete is tried, and waits
        state = pickup.load(self.store)
        state["jobs"][-1].pop("tidy")
        state["jobs"][-1]["remote"] = {"app": {"remote": "origin", "branch": self.branch, "trunk": "dev"}}
        pickup.save(self.store, state)
        ctx = {}
        with mock.patch.object(serve, "SESSIONS", pickup.Sessions(sessions=lambda: {}, retire=lambda sid: True)), \
                mock.patch.object(serve.time, "time", return_value=7000.5):
            serve.tidy_merged_now(self.store, self.board(), ctx)
        self.assertEqual((ctx["tidied"], self.job()["remote_tried"]), (7000.5, 7000.5))

    def server_look(self):
        """The watch's own call (serve.tidy_merged_now), with sessions that run no agent."""
        with mock.patch.object(serve, "SESSIONS", pickup.Sessions(sessions=lambda: {}, retire=lambda sid: True)):
            serve.tidy_merged_now(self.store, self.board(), {})

    def test_a_squash_named_only_by_its_commit_message_is_not_taken_for_a_merge(self):
        git(self.app, "merge", "-q", "--squash", self.branch)
        self.commit(self.app, f"Squash of {self.branch}")
        (self.app / "feature").write_text("changed on the trunk after the squash\n")
        self.commit(self.app, "trunk moves on")
        self.server_look()
        self.assertTrue(self.path.exists() and self.has_branch() and self.job()["tidy"])

    def test_a_reopened_story_whose_branch_reuses_a_merged_ones_name_is_not_tidied(self):
        git(self.app, "merge", "-q", "--squash", self.branch)
        self.commit(self.app, f"Squash of {self.branch}")
        git(self.app, "worktree", "remove", "--force", str(self.path))
        git(self.app, "branch", "-q", "-D", self.branch)  # the first story was merged and tidied
        path, branch = pickup.prepare(self.store, {"key": "PLN-07", "title": "Small thing"})
        self.assertEqual(branch, self.branch)  # the same name again, cut from a trunk that names it
        (path / "again").write_text("new work, not merged\n")
        self.commit(path, "the new work")
        self.server_look()
        self.assertTrue(path.exists() and self.has_branch() and self.job()["tidy"])

    def test_a_delete_on_the_remote_never_waits_on_a_person(self):
        got = []
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(pickup.subprocess, "run", side_effect=lambda *a, **kw: got.append(kw) or done), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GIT_SSH_COMMAND", None)
            os.environ.pop("GIT_SSH", None)
            pickup._push_delete(self.app, "origin", self.branch, "0" * 40)
            os.environ["GIT_SSH_COMMAND"] = "ssh -i my-key"
            pickup._push_delete(self.app, "origin", self.branch, "0" * 40)
        pushes = [kw for kw in got if kw.get("env")]
        self.assertEqual(len(pushes), 2)
        for kw in pushes:
            self.assertEqual((kw["stdin"], kw["start_new_session"], kw["env"]["GIT_TERMINAL_PROMPT"]),
                             (subprocess.DEVNULL, os.name == "posix", "0"))
        self.assertEqual([kw["env"]["GIT_SSH_COMMAND"] for kw in pushes], ["ssh -o BatchMode=yes", "ssh -i my-key"])

    def test_a_delete_on_the_remote_keeps_the_persons_own_ssh_command(self):
        git(self.app, "config", "core.sshCommand", "ssh -i repo-key")
        got = []
        done = subprocess.CompletedProcess([], 0, "", "")
        real = subprocess.run
        with mock.patch.object(pickup.subprocess, "run", side_effect=lambda cmd, **kw: real(cmd, **kw) if "config" in cmd else (got.append(kw) or done)), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GIT_SSH_COMMAND", None)
            os.environ.pop("GIT_SSH", None)
            pickup._push_delete(self.app, "origin", self.branch, "0" * 40)
        self.assertNotIn("GIT_SSH_COMMAND", got[0]["env"])

    def test_the_trunk_is_never_deleted_on_the_remote(self):
        self.push("dev")
        with mock.patch.object(pickup, "_push_delete") as pushed:
            self.assertFalse(pickup.drop_remote(self.app, "origin", "dev", "dev")[0])
        pushed.assert_not_called()
        self.assertTrue(self.on_origin("dev"))


class Naming(unittest.TestCase):
    """A store's own branch and worktree patterns, from the pickup to the tidy."""

    def test_a_patterned_branch_and_worktree_round_trip_from_the_pickup_to_the_tidy(self):
        top = Path(tempfile.mkdtemp()).resolve()
        app, plans = top / "app", top / "plans"
        (app / "docs").mkdir(parents=True)
        plans.mkdir()
        (plans / "board.json").write_text(json.dumps({"app": "../app", "trunk": "dev", "branch": "feat/{key}-{slug}", "worktree": "wt/{app}-{key}"}))
        (app / "docs" / "plans").symlink_to("../../plans")
        (app / "README").write_text("app\n")
        git(app, "init", "-q", "-b", "dev")
        git(app, "add", "-A")
        git(app, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        st = stores.Store(plans)
        job = {"key": "PLN-07", "title": "Small thing"}
        path, name = pickup.prepare(st, job)
        self.assertEqual((path, name), (top / "wt" / "app-pln-07", "feat/pln-07-small-thing"))
        (path / "feature").write_text("done\n")
        git(path, "add", "feature")
        git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "the work (PLN-07)")
        started = {**job, "id": "ab12cd34", "branch": name, "worktree": str(path), "model": "opus", "started": 1795000000}
        board = serve.with_session(st, "## Done\n\n- [x] PLN-07 **Small thing.**\n", started)
        self.assertIn("Branch `feat/pln-07-small-thing`, worktree `wt/app-pln-07`.", board)
        tile = board.split("\n\n", 1)[1]
        self.assertEqual(pickup.tile_worktree(st, tile), path)
        self.assertEqual(serve.unmerged_done(st, board), {"PLN-07": ["feat/pln-07-small-thing"]})  # Done, not merged: outlined
        line = pickup.status(st, "PLN-07", tile, sessions=pickup.Sessions(sessions=lambda: {}, why=lambda sid: None, screen=lambda sid: ""))
        self.assertIn("Branch 1 commit ahead of dev", line)  # found the worktree from the tile alone
        agents.use("copilot")
        self.addCleanup(agents.use, "claude")
        tile = serve.with_session(st, "## Done\n\n- [x] PLN-07 **Small thing.**\n", started).split("\n\n", 1)[1]
        self.assertIn("Copilot session `ab12cd34`: `kandalf attach ab12cd34`.", tile)
        self.assertEqual(pickup.tile_worktree(st, tile), path)
        line = pickup.status(st, "PLN-07", tile, sessions=pickup.Sessions(sessions=lambda: {"ab12cd34": "idle"}, why=lambda sid: "error", screen=lambda sid: ""))
        self.assertIn("session `ab12cd34` waiting for your input (it ended on an error).", line)
        self.assertEqual(pickup.prepare(st, {**job, "worktree": str(path)}), (path, name))  # a restart carries on in it
        git(app, "merge", "-q", "--ff-only", name)
        self.assertEqual(serve.unmerged_done(st, board), {})
        said = pickup.tidy(st, tile, merged=lambda r, b: b == name, sessions=pickup.Sessions(sessions=lambda: {}, retire=lambda sid: True))
        self.assertEqual(said[:2], ["closed session ab12cd34", "removed worktree app-pln-07"])
        self.assertRegex(said[2], r"^deleted branch feat/pln-07-small-thing \(was [0-9a-f]{7,}\)$")
        self.assertFalse(path.exists())
        self.assertNotEqual(pickup._git(app, "rev-parse", "--verify", "--quiet", "refs/heads/" + name).returncode, 0)

    def test_a_restart_takes_over_in_the_worktree_its_job_has_even_after_the_pattern_changed(self):
        top = Path(tempfile.mkdtemp()).resolve()
        app, plans = top / "app", top / "plans"
        app.mkdir()
        plans.mkdir()
        (plans / "board.json").write_text(json.dumps({"app": "../app", "trunk": "dev"}))
        git(app, "init", "-q", "-b", "dev")
        git(app, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
        job = {"key": "PLN-07", "title": "Small thing"}
        path, name = pickup.prepare(stores.Store(plans), job)
        (plans / "board.json").write_text(json.dumps({"app": "../app", "trunk": "dev", "worktree": "wt/{key}"}))
        self.assertEqual(pickup.prepare(stores.Store(plans), {**job, "worktree": str(path)}), (path, name))


class OldNames(unittest.TestCase):
    """A store still on plans.md and backlog.md picks up, prompts and promotes exactly as it did."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "plans.md").write_text("## To do\n\n## In flight\n\n## Done\n", encoding="utf-8")
        (self.dir / "backlog.md").write_text("## Feature\n\n- [ ] PLN-60 **Later.**\n\n- [ ] PLN-01 **Grand plan.**\n  The [charter](https://example.com/charter).\n", encoding="utf-8")
        (self.dir / "board.json").write_text(json.dumps({"name": "Shop"}), encoding="utf-8")
        self.store = stores.Store(self.dir)
        self.clock = 1000
        self.fake = Fake(now=lambda: self.clock, announce=lambda store, job: None)
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def test_the_store_s_boards_are_plans_md_and_backlog_md(self):
        self.assertEqual((self.store.build, self.store.plan), ("plans.md", "backlog.md"))

    def test_a_tile_that_lands_in_flight_on_plans_md_is_picked_up(self):
        self.clock += 600
        pickup.tick(self.store, in_flight(self.store, "## In flight\n\n## Done\n"), sessions=self.fake)
        self.clock += 600
        pickup.tick(self.store, in_flight(self.store, "## In flight\n\n- [ ] PLN-06 **Fresh.**\n"), sessions=self.fake)
        self.assertEqual(self.fake.started, ["PLN-06"])

    def test_a_session_started_on_the_old_names_is_told_plans_md(self):
        job = {"key": "PLN-80", "title": "On its own", "with": [], "text": "- [ ] PLN-80 **On its own.**"}
        for again in (False, True):
            text = pickup.prompt(self.store, job, "b", Path("/x/wt"), again)
            self.assertIn(str(self.dir / "plans.md"), text)
            self.assertIn("header of plans.md", text)
            self.assertNotIn("build.md", text)

    def test_a_master_in_backlog_md_is_found_for_a_sub_story_in_flight(self):
        board = "## In flight\n\n- [ ] PLN-03 **Session page.**\n  Part of PLN-01.\n"
        tile = in_flight(self.store, board)[0]
        self.assertEqual(tile["of"], "PLN-01")
        self.assertIn("charter", tile["context"])

    def test_a_tile_promoted_from_backlog_md_lands_in_plans_md_s_to_do(self):
        import http.client
        import threading
        with mock.patch.object(serve.gitlog, "record"):
            srv = serve.ThreadingHTTPServer(("127.0.0.1", 0), type("Handler", (serve.Handler,), {"store": self.store}))
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            text = (self.dir / "backlog.md").read_text(encoding="utf-8")
            rest, _ = reader.take(self.store, text, ["PLN-60"])
            tile = next(t for t in reader.parse(self.store, text, file="backlog.md") if t.key == "PLN-60").text
            body = json.dumps({"mtime": serve.mtime(self.dir / "backlog.md"), "text": rest, "tile": tile, "column": "To do"}).encode()
            c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
            c.request("POST", "/api/move?file=backlog.md", body=body, headers={"Content-Type": "application/json"})
            r = c.getresponse()
            reply = json.loads(r.read())
            c.close()
        self.assertEqual(r.status, 200, reply)
        self.assertNotIn("PLN-60", (self.dir / "backlog.md").read_text(encoding="utf-8"))
        self.assertTrue((self.dir / "plans.md").read_text(encoding="utf-8").split("## To do\n\n", 1)[1].startswith("- [ ] PLN-60 **Later.**"))


# What `claude --help` and `claude agents --help` print (Claude Code 2.1), cut down.
HELP = """Usage: claude [options] [command] [prompt]

Options:
  --bg, --background                    Start the session in the background and
                                        return immediately. Prints the id that
                                        `claude attach`, `logs`, `stop` and `rm`
                                        take
  --permission-mode <mode>              Permission mode to use for the session

Commands:
  agents [options]                      Manage background agents
  attach <id|name>                      Open a background session in this
                                        terminal.
  logs <id|name>                        Print a background session's recent
                                        terminal output
  rm <id>                               If it's safe, remove a background
                                        session from the list
  stop|kill <id>                        Stop a background session.
"""
AGENTS_HELP = """Usage: claude agents [options]

Options:
  --all                                 With --json: also include completed
  --json                                Print active sessions as a JSON array
"""


def helps(top=HELP, agents=AGENTS_HELP):
    """Stands in for `claude [sub] --help`: the help text for those args."""
    return lambda *args: agents if args == ("agents",) else top


class Settings(unittest.TestCase):
    """What board.json lets pickup, tidy and the commit queue do on your machine."""

    def store(self, **cfg):
        folder = Path(tempfile.mkdtemp())
        if cfg:
            (folder / "board.json").write_text(json.dumps(cfg))
        return stores.Store(folder)

    def test_a_store_that_says_nothing_has_pickup_off_and_tidies_and_pushes_in_auto_mode(self):
        st = self.store()
        self.assertEqual((st.pickup, st.permission, st.tidy, st.push), (False, "auto", True, True))

    def test_each_setting_is_read_from_board_json(self):
        st = self.store(pickup=True, permission="acceptEdits", tidy=False, push=False)
        self.assertEqual((st.pickup, st.permission, st.tidy, st.push), (True, "acceptEdits", False, False))

    def test_sessions_start_in_the_store_s_permission_mode(self):
        failed = subprocess.CompletedProcess([], 1, "", "no")
        with mock.patch("kandalf.claude_code.subprocess.run", return_value=failed) as run:
            pickup._launch(self.store(permission="plan"), {"key": "PLN-01"}, ["-n", "PLN-01 One"], ".", "go", {})
        self.assertEqual(run.call_args[0][0], ["claude", "--bg", "-n", "PLN-01 One", "--permission-mode", "plan", "go"])

    def test_sessions_load_the_store_s_hooks_when_it_has_them(self):
        st = self.store()
        st.hooks_file.parent.mkdir()
        st.hooks_file.write_text("{}")
        failed = subprocess.CompletedProcess([], 1, "", "no")
        with mock.patch("kandalf.claude_code.subprocess.run", return_value=failed) as run:
            pickup._launch(st, {"key": "PLN-01"}, ["-n", "PLN-01 One"], ".", "go", {})
        self.assertEqual(run.call_args[0][0][:4], ["claude", "--bg", "--settings", str(st.hooks_file)])


    def test_the_commit_delay_is_the_store_s_unless_the_environment_says_otherwise(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("BOARD_COMMIT_DELAY", None)
            self.assertEqual(self.store().commit_delay(), 300)
            self.assertEqual(self.store(commitDelay=60).commit_delay(), 60)
            os.environ["BOARD_COMMIT_DELAY"] = "5"
            self.assertEqual(self.store(commitDelay=60).commit_delay(), 5)
            self.assertEqual(self.store().commit_delay(), 5)

    def test_commit_status_counts_down_from_the_store_s_delay(self):
        folder = Path(tempfile.mkdtemp()).resolve()
        git(folder, "init", "-q")
        (folder / "board.json").write_text(json.dumps({"commitDelay": 120}))
        st = stores.Store(folder)
        with gitlog.queue(st.root) as q:
            q.update(paths=["plans.md"], steps=["12:00:00 a change"], last=time.time())
        out = io.StringIO()
        with mock.patch.dict(os.environ), contextlib.redirect_stdout(out):
            os.environ.pop("BOARD_COMMIT_DELAY", None)
            gitlog.main(st, ["status"])
        self.assertRegex(out.getvalue(), r"^1 paths queued, committing in (1m59s|2m00s) ")

    def test_a_started_session_s_id_is_read_from_what_the_cli_prints(self):
        said = subprocess.CompletedProcess([], 0, "Session backgrounded as ab12cd34 (attach with ...)\n", "")
        with mock.patch("kandalf.claude_code.subprocess.run", return_value=said):
            self.assertEqual(agent.start(["-n", "x"], ".", "auto", "go"), {"id": "ab12cd34"})
        listed = subprocess.CompletedProcess([], 0, json.dumps([{"id": "ab12cd34", "sessionId": "full-1"}, {"id": "ab12cd34", "sessionId": "full-2"}, {"kind": "x"}]), "")
        with mock.patch("kandalf.claude_code.subprocess.run", return_value=listed):
            self.assertEqual(agent.known(), {"ab12cd34": "full-1"})
            self.assertEqual(pickup.full_id("ab12cd34"), "full-1")
        with mock.patch("kandalf.claude_code.subprocess.run", side_effect=OSError("no claude")):
            self.assertEqual(agent.start([], ".", "auto", "go"), {"error": "no claude"})
            self.assertIsNone(agent.sessions())
            self.assertEqual((pickup.session_screen("ab12cd34"), pickup.idle_reason("ab12cd34")), ("", None))

    def test_only_the_seam_runs_the_claude_cli(self):
        package = Path(__file__).resolve().parent / "kandalf"
        runs = re.compile(r"""\[\s*["']claude["']|which\(\s*["']claude["']""")
        found = [f.name for f in package.glob("*.py") if f.name != "claude_code.py" and runs.search(f.read_text(encoding="utf-8"))]
        self.assertEqual(found, [])


class Cli(unittest.TestCase):
    """Pickup runs only when it can: switched on, with an app, and a claude that has what it needs."""

    def setUp(self):
        self.top = Path(tempfile.mkdtemp()).resolve()
        (self.top / "app").mkdir()
        (self.top / "plans").mkdir()
        self.write(pickup=True, app="../app")

    def write(self, **cfg):
        (self.top / "plans" / "board.json").write_text(json.dumps(cfg))
        self.store = stores.Store(self.top / "plans")

    def why(self, which="/usr/local/bin/claude", lacking=()):
        return pickup.why_off(self.store, installed=lambda: bool(which), lacks=lambda: list(lacking))

    def test_the_installed_claude_has_all_pickup_needs(self):
        self.assertEqual(agent.cli_lacks(helps()), [])

    def test_a_claude_without_a_command_or_flag_pickup_needs_says_which(self):
        old = HELP.replace("  --bg, --background", "  --verbose").replace("  rm <id>", "  remove <id>")
        self.assertEqual(agent.cli_lacks(helps(top=old, agents="Usage: claude agents\n")),
                         ["claude --bg", "claude agents --json", "claude rm"])
        self.assertEqual(agent.cli_lacks(helps(top=HELP.replace("  agents [options]", "  other"))),
                         ["claude agents --json"])

    def test_a_claude_whose_help_cannot_be_read_lacks_everything(self):
        self.assertEqual(len(agent.cli_lacks(lambda *args: "")), 5)

    def test_pickup_runs_when_nothing_is_in_its_way(self):
        self.assertIsNone(self.why())

    def test_each_reason_pickup_is_off_says_how_to_fix_it(self):
        self.assertRegex(self.why(which=None), r"`claude` isn't on your PATH")
        self.assertRegex(self.why(lacking=["claude logs", "claude rm"]), r"lacks claude logs and claude rm.*[Uu]pdate it")
        self.write(pickup=True, app="../nowhere")
        self.assertIn(str(self.top / "nowhere"), self.why())
        self.write(pickup=True)
        self.assertRegex(self.why(), r'no "app"')
        self.write(app="../app")
        self.assertRegex(self.why(), r'"pickup": true')

    def test_a_store_with_pickup_off_never_asks_the_cli(self):
        self.write(app="../app")
        asked = []
        pickup.why_off(self.store, installed=lambda: asked.append("which"), lacks=lambda: asked.append("help") or [])
        self.assertEqual(asked, [])
        self.assertFalse(pickup.enabled(self.store))

    def test_the_page_is_told_why_pickup_is_off(self):
        self.write(app="../app")
        said = pickup.summary(self.store)
        self.assertFalse(said["enabled"])
        self.assertRegex(said["why"], r'"pickup": true')


class Transcript(unittest.TestCase):
    """A session's log as the board shows it: what was said, the tools run, their results."""

    def setUp(self):
        self.projects = Path(tempfile.mkdtemp())
        patch = mock.patch.object(agent, "PROJECTS", self.projects)
        patch.start()
        self.addCleanup(patch.stop)

    def write(self, session, records):
        folder = self.projects / "-x-app-pln-01"
        folder.mkdir(exist_ok=True)
        (folder / f"{session}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))

    def test_a_claude_transcript_reads_as_what_was_said_the_tools_run_and_their_results(self):
        said = lambda kind, *blocks: {"type": kind, "message": {"content": list(blocks)}}
        self.write("aaaa-1111", [
            {"type": "permission-mode", "mode": "auto"},
            {"type": "user", "message": {"content": "You are picking up PLN-01.\nRead the tile."}},
            said("assistant", {"type": "thinking", "thinking": "hmm", "signature": "x"}, {"type": "text", "text": "Reading the tile first."}),
            said("assistant", {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "go test ./internal/...", "description": "tests"}}),
            said("user", {"type": "tool_result", "tool_use_id": "t1", "content": "\x1b[32mok\x1b[0m  internal/service  4.2s\nok  internal/models  1.1s\nShell cwd was reset to /x/app"}),
            said("assistant", {"type": "tool_use", "id": "t2", "name": "Edit", "input": {"file_path": "/x/app/main.go", "old_string": "a", "new_string": "b"}}),
            said("user", {"type": "tool_result", "tool_use_id": "t2", "is_error": True, "content": [{"type": "text", "text": "File has not been read yet."}]}),
            said("user", {"type": "text", "text": "[Image: original 1280x2425, displayed at 1056x2000.]"}),
            said("user", {"type": "text", "text": "[Request interrupted by user]"}),
            said("assistant", {"type": "text", "text": "No response requested."}),
            said("user", {"type": "text", "text": "carry on"}),
        ])
        self.assertEqual(agent.transcript("aaaa-1111").splitlines(), [
            "❯ You are picking up PLN-01.",
            "  Read the tile.",
            "",
            "⏺ Reading the tile first.",
            "",
            "⏺ Bash(go test ./internal/...)",
            "  ⎿  ok  internal/service  4.2s",
            "     ok  internal/models  1.1s",
            "",
            "⏺ Edit(/x/app/main.go)",
            "  ⎿  Error: File has not been read yet.",
            "",
            "❯ carry on",
        ])
        self.assertIsNone(agent.transcript("no-such-session"))

    def test_the_log_comes_from_the_agent_that_ran_the_session_and_keeps_its_last_lines(self):
        self.write("bbbb-2222", [{"type": "assistant", "message": {"content": [{"type": "text", "text": f"line {n}"}]}} for n in range(10)])
        with mock.patch.object(copilot_cli, "has", lambda sid: False):
            self.assertEqual(agents.transcript("bbbb", "bbbb-2222", limit=3).splitlines(), ["⏺ line 8", "", "⏺ line 9"])
        with mock.patch.object(copilot_cli, "has", lambda sid: sid == "cccc"), mock.patch.object(copilot_cli, "logs", lambda sid: "● bash  ls\nCopilot said hi"):
            self.assertEqual(agents.transcript("cccc", "cccc-full"), "● bash  ls\nCopilot said hi")

    def test_the_board_serves_a_tile_s_log_by_its_key(self):
        store = stores.Store(tempfile.mkdtemp())
        pickup.save(store, {"inflight": [], "jobs": [{"key": "PLN-01", "title": "One", "state": "started", "id": "bbbb", "session": "bbbb-2222"}]})
        self.write("bbbb-2222", [{"type": "assistant", "message": {"content": [{"type": "text", "text": "at it"}]}}])
        with mock.patch.object(copilot_cli, "has", lambda sid: False):
            view = serve.log_view(store, "PLN-01")
        self.assertEqual((view["id"], view["state"], view["text"]), ("bbbb", "started", "⏺ at it"))
        self.assertIsNone(serve.log_view(store, "PLN-09"))


class Base(unittest.TestCase):
    """A story is cut from and merged into the store's trunk, or the branch its Base line names."""

    def setUp(self):
        top = Path(tempfile.mkdtemp()).resolve()
        self.app, self.plans = top / "app", top / "plans"
        (self.app / "docs").mkdir(parents=True)
        self.plans.mkdir()
        (self.plans / "board.json").write_text(json.dumps({"app": "../app"}))  # no trunk: dev, which the app has
        (self.app / "README").write_text("app\n")
        git(self.app, "init", "-q", "-b", "dev")
        self.commit("init")
        git(self.app, "switch", "-qc", "feature-x")
        (self.app / "feature").write_text("x\n")
        self.commit("feature x")
        git(self.app, "switch", "-q", "dev")
        self.store = stores.Store(self.plans)

    def commit(self, message, repo=None):
        git(repo or self.app, "add", "-A")
        git(repo or self.app, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)

    def job(self, tile):
        return pickup.entered([], in_flight(self.store, "## In flight\n\n" + tile))[0]

    def test_a_base_line_names_a_branch_with_or_without_backticks_and_a_full_stop(self):
        for line, want in (("  Base: feature-x", "feature-x"), ("  base: `release/2.0`.", "release/2.0"), ("\tBase:dev", "dev")):
            self.assertEqual(reader.base("- [ ] PLN-01 **One.**\n" + line), want, line)
        for line in ("Base: dev", "  Based on dev", "  Base: two words", "  Base: -x"):  # not indented, no colon, not a branch
            self.assertIsNone(reader.base("- [ ] PLN-01 **One.**\n" + line), line)

    def test_a_store_s_trunk_is_dev_when_the_app_has_one_unless_board_json_names_another(self):
        self.assertEqual(self.store.trunk, "dev")
        self.assertEqual(init.default_trunk(self.app), "dev")
        git(self.app, "branch", "-qm", "dev", "main")
        self.assertEqual(stores.Store(self.plans).trunk, "main")  # no dev: main
        (self.plans / "board.json").write_text(json.dumps({"app": "../app", "trunk": "feature-x"}))
        self.assertEqual(stores.Store(self.plans).trunk, "feature-x")

    def test_a_story_with_a_base_line_is_cut_from_that_branch_and_merged_into_it(self):
        job = self.job("- [ ] PLN-07 **Small thing.**\n  Base: feature-x\n")
        self.assertEqual(job["base"], "feature-x")
        cuts, name = pickup.prepare_all(self.store, job, [self.store.main_repo])
        path = Path(cuts[0]["worktree"])
        self.assertEqual(cuts[0]["trunk"], "feature-x")
        self.assertEqual(pickup._git(path, "merge-base", "--is-ancestor", "feature-x", "HEAD").returncode, 0)
        cut = {**job, "repos": cuts, "branch": name, "worktree": str(path)}
        self.assertIn("cut from feature-x.", pickup.prompt(self.store, cut, name, path))
        told = pickup.reply_text(self.store, cut, "", ["squash", "merge", "push"])
        for part in ("Rebase the branch onto feature-x", "fast-forward feature-x to it", "Then push feature-x."):
            self.assertIn(part, told)
        self.assertEqual(pickup.story_trunk(self.store, self.store.main_repo, {**cut, "base": "dev"}), "feature-x")  # as it was cut

    def test_a_base_the_repo_has_not_got_falls_back_to_the_trunk_and_the_session_is_told(self):
        job = self.job("- [ ] PLN-07 **Small thing.**\n  Base: nowhere\n")
        cuts, name = pickup.prepare_all(self.store, job, [self.store.main_repo])
        self.assertEqual(cuts[0]["trunk"], "dev")
        path = Path(cuts[0]["worktree"])
        text = pickup.prompt(self.store, {**job, "repos": cuts, "worktree": str(path)}, name, path)
        self.assertIn("cut from dev. Its Base line names nowhere, which isn't a branch there, so it was cut from dev.", text)

    def test_a_sub_story_takes_its_master_s_base_and_its_own_line_wins(self):
        tiles = in_flight(self.store, "## In flight\n\n- [ ] PLN-70 **Master.**\n  Base: feature-x\n"
                                      "- [ ] PLN-71 **One.**\n  Part of PLN-70.\n- [ ] PLN-72 **Two.**\n  Part of PLN-70.\n  Base: dev\n")
        self.assertEqual([(j["key"], j.get("base")) for j in pickup.entered([], tiles)], [("PLN-71", "feature-x"), ("PLN-72", "dev")])

    def test_a_story_merged_into_its_base_is_tidied_and_not_outlined_unmerged(self):
        job = self.job("- [ ] PLN-07 **Small thing.**\n  Base: feature-x\n")
        cuts, name = pickup.prepare_all(self.store, job, [self.store.main_repo])
        path = Path(cuts[0]["worktree"])
        (path / "more").write_text("more\n")
        self.commit("the work", path)
        git(self.app, "switch", "-q", "feature-x")
        git(self.app, "merge", "-q", "--ff-only", name)
        git(self.app, "switch", "-q", "dev")
        tile = (f"- [x] PLN-07 **Small thing.**\n  Base: feature-x\n  Claude session `ab12cd34`: `claude attach ab12cd34`. "
                f"Branch `{name}`, worktree `{pickup.worktree_label(self.store, path)}`. Model `opus`. Started {DAY}.")
        self.assertEqual(serve.unmerged_done(self.store, "## Done\n\n" + tile + "\n"), {})  # in feature-x, though not in dev
        self.assertIn(name, serve.unmerged_done(self.store, "## Done\n\n" + tile.replace("  Base: feature-x\n", "") + "\n")["PLN-07"])
        trunks = []
        done = pickup.tidy(self.store, tile, merged=lambda r, b: trunks.append(r.trunk) or serve._branch_merged(self.store, b, r),
                           sessions=pickup.Sessions(sessions=lambda: {}, retire=lambda sid: False))
        self.assertEqual(trunks, ["feature-x"])
        self.assertIn(f"deleted branch {name}", " ".join(done))


if __name__ == "__main__":
    unittest.main()
