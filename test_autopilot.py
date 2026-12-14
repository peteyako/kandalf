import contextlib
import hashlib
import io
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from kandalf import autopilot
from kandalf import pickup
from kandalf import store as stores
from kandalf import tiles as reader
from test_pickup import DAY, Fake, git, in_flight


class Landing(Fake):
    """Fake sessions whose starts record the branch each story was cut from, as a real start does.
    trunk None: each story is cut from its own Base. repo: the git repo every cut is in (the cuts'
    worktree), each story on a branch named by its key."""

    def __init__(self, trunk="demo", repo=None, **effects):
        self.trunk, self.repo = trunk, repo
        super().__init__(**effects)

    def start(self, store, job, again=False, told=None):
        got = super().start(store, job, again, told)
        self.prompts = getattr(self, "prompts", []) + [job]
        trunk = self.trunk if self.trunk is not None else job.get("base")
        worktree = str(self.repo) if self.repo else f"/x/{job['key']}"
        return {**got, "branch": job["key"].lower(), "repos": [{"name": "app", "worktree": worktree, "trunk": trunk}]}


class Git:
    """A throwaway git repo with a main branch, left detached so every branch can be moved."""

    def __init__(self):
        self.path = Path(tempfile.mkdtemp())
        self("init", "-q", "-b", "main")
        self("commit", "-q", "--allow-empty", "-m", "start")
        self("checkout", "-q", "--detach")
        self.n = 0

    def __call__(self, *args):
        return subprocess.run(["git", "-C", str(self.path), "-c", "user.email=a@b", "-c", "user.name=a", *args],
                              check=True, capture_output=True, text=True)

    def work(self, branch, on="main"):
        """A branch from on with one commit of its own."""
        self.n += 1
        self("checkout", "-q", "-B", branch, on)
        (self.path / f"f{self.n}.txt").write_text(f"{branch}\n")
        self("add", ".")
        self("commit", "-q", "-m", f"work on {branch}")
        self("checkout", "-q", "--detach")

    def move(self, branch, to):
        self("branch", "-f", branch, to)

    def has(self, branch):
        return subprocess.run(["git", "-C", str(self.path), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
                              capture_output=True).returncode == 0


class Autopilot(unittest.TestCase):
    """A master on autopilot with three sub-stories: nudged, restarted and merged by the board alone."""

    TITLES = {"PLN-90": "One", "PLN-91": "Two", "PLN-92": "Three"}

    def setUp(self):
        self.store = stores.Store(tempfile.mkdtemp())
        self.clock = 1000
        self.fake = Landing(now=lambda: self.clock)
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        self.ready, self.done, self.memo = set(), set(), {}
        self.master_lines = "  Autopilot\n  Base: demo\n  Sessions: 3\n"

    def board(self):
        def tile(k):
            box = "x" if k in self.done else " "
            ready = "\n  **Ready for review:** gates green." if k in self.ready and k not in self.done else ""
            return f"- [{box}] {k} **{self.TITLES[k]}.**\n  Part of PLN-70.{ready}\n"
        flying = "".join(tile(k) for k in self.TITLES if k not in self.done)
        landed = "".join(tile(k) for k in self.TITLES if k in self.done)
        return f"## To do\n\n## In flight\n\n- [ ] PLN-70 **Dark mode.**\n{self.master_lines}{flying}\n## Done\n\n{landed}"

    def snap(self):
        return reader.Snapshot(self.store, {self.store.build: self.board()})

    def tick(self):
        self.clock += 600
        text = self.board()
        pickup.tick(self.store, in_flight(self.store, text), sessions=self.fake, snap=self.snap())

    def look(self):
        return autopilot.look(self.store, self.snap(), sessions=self.fake)

    def job(self, key):
        return next(j for j in reversed(pickup.load(self.store)["jobs"]) if j["key"] == key)

    def started(self):
        pickup.tick(self.store, in_flight(self.store, "## In flight\n"), sessions=self.fake)  # the first look
        self.tick()

    def about(self, told):
        return re.search(r"replied about (PLN-\d+)", told).group(1)

    def test_its_sub_stories_are_jobs_on_autopilot_and_their_prompt_says_so(self):
        self.started()
        self.assertTrue(all(self.job(k).get("autopilot") for k in self.TITLES))
        text = pickup.prompt(self.store, self.job("PLN-90"), "b", Path("/x/wt"))
        self.assertIn("PLN-90 is on autopilot", text)
        self.assertIn("a merge anywhere but demo", text)
        self.assertIn("## Questions answered by Claude", text)

    def test_a_story_not_on_autopilot_is_told_nothing_of_it_and_left_alone(self):
        self.master_lines = "  Sessions: 3\n"
        self.started()
        self.assertFalse(self.job("PLN-90").get("autopilot"))
        self.assertNotIn("on autopilot", pickup.prompt(self.store, self.job("PLN-90"), "b", Path("/x/wt")))
        self.fake.idle.add(self.job("PLN-90")["id"])
        self.tick()
        self.assertEqual(self.look(), [])
        self.assertEqual(self.fake.told, [])

    def test_a_session_that_stopped_without_finishing_is_told_to_decide_and_carry_on_once(self):
        self.started()
        self.fake.idle.add(self.job("PLN-91")["id"])
        self.fake.asking[self.job("PLN-91")["id"]] = "question"
        self.tick()
        self.look()
        self.assertEqual(len(self.fake.told), 1)
        self.assertIn("PLN-91 is on autopilot: nobody is watching", self.fake.told[0])
        self.look()  # the same stop isn't nudged twice
        self.assertEqual(len(self.fake.told), 1)

    def test_an_idle_session_asking_nothing_is_nudged_only_after_the_grace(self):
        self.started()
        self.fake.idle.add(self.job("PLN-91")["id"])
        self.tick()
        self.look()
        self.assertEqual(self.fake.told, [])  # it may be waiting on a command of its own
        self.clock += autopilot.GRACE
        self.look()
        self.assertEqual(len(self.fake.told), 1)

    def test_what_autopilot_did_is_kept_in_the_ledger_so_a_restart_does_not_act_again(self):
        self.started()
        self.fake.idle.add(self.job("PLN-91")["id"])
        self.fake.asking[self.job("PLN-91")["id"]] = "question"
        self.tick()
        self.look()
        self.fake.live.discard(self.job("PLN-91")["id"])  # the resumed session went and came back idle, unchanged
        self.assertIn("PLN-91", pickup.load(self.store)["autopilot"]["acted"])

    def test_a_sub_story_merged_onto_the_base_and_done_no_longer_holds_it(self):
        self.started()
        self.done = {"PLN-90"}  # merged onto demo and closed: its tile is in Done
        self.tick()
        state = pickup.load(self.store)
        for j in state["jobs"]:
            if j["key"] == "PLN-90":
                j.update(state="ended", closing=True)  # the flag its merge left on the ended job
        pickup.save(self.store, state)
        self.ready = {"PLN-91"}
        self.fake.idle.add(self.job("PLN-91")["id"])
        self.tick()
        self.look()
        self.assertTrue(self.job("PLN-91").get("tidy"))  # sent its merge onto demo

    def test_a_merge_that_did_not_land_is_sent_back_to_be_fixed_and_given_up_on_after_the_limit(self):
        self.started()
        self.ready = {"PLN-90"}
        self.fake.idle.add(self.job("PLN-90")["id"])
        self.tick()
        self.look()  # the run sends PLN-90 its merge
        self.assertTrue(self.job("PLN-90").get("tidy"))
        self.fake.idle.add(self.job("PLN-90")["id"])  # it stopped, its tile still in flight: the merge didn't land
        self.tick()
        self.look()
        self.assertIn("its merge onto demo didn't land", self.fake.told[-1])

    def test_only_the_sub_stories_on_autopilot_are_merged_under_a_master_that_is_not(self):
        self.master_lines = "  Base: demo\n  Sessions: 3\n"
        self.TITLES = {"PLN-90": "One.**\n  Autopilot\n  **x", "PLN-91": "Two"}
        self.started()
        self.ready = {"PLN-90", "PLN-91"}
        for k in self.ready:
            self.fake.idle.add(self.job(k)["id"])
        self.tick()
        self.look()
        run = pickup.load(self.store)["merges"]["PLN-70"]
        self.assertEqual((run["current"], run["left"]), ("PLN-90", []))

    def test_a_handoff_line_rewritten_each_turn_does_not_start_the_count_again(self):
        self.started()
        for i in range(autopilot.LIMIT + 2):
            self.TITLES["PLN-90"] = f"One.**\n  Handoff: turn {i}.\n  **x"
            self.fake.idle.add(self.job("PLN-90")["id"])
            self.fake.asking[self.job("PLN-90")["id"]] = "question"
            self.tick()
            self.look()
        self.assertEqual(len([t for t in self.fake.told if "about PLN-90" in t]), autopilot.LIMIT)

    def test_what_a_look_did_is_kept_even_when_it_fails_part_way(self):
        self.started()
        self.fake.idle.add(self.job("PLN-91")["id"])
        self.fake.asking[self.job("PLN-91")["id"]] = "question"
        self.tick()
        real = pickup.reply
        def boom(*a, **k):
            raise RuntimeError("the agent went away")
        pickup.reply = boom
        try:
            with self.assertRaises(RuntimeError):
                self.look()
        finally:
            pickup.reply = real
        self.assertEqual(pickup.load(self.store)["autopilot"]["counts"].get("PLN-91"), 1)

    def test_a_story_that_asks_mid_merge_is_told_to_finish_it_and_one_that_stops_is_sent_back_to_fix_it(self):
        self.started()
        self.ready = {"PLN-90"}
        self.fake.idle.add(self.job("PLN-90")["id"])
        self.tick()
        self.look()  # the run sends PLN-90 its merge
        self.ready = set()  # it took its Ready line off, and stopped
        self.fake.idle.add(self.job("PLN-90")["id"])
        self.fake.asking[self.job("PLN-90")["id"]] = "question"
        self.tick()
        self.look()
        self.assertIn("stopped partway through landing it on demo", self.fake.told[-1])
        self.assertIn("fast-forward demo to it", self.fake.told[-1])  # the go-ahead to merge is given again, not taken back
        self.fake.asking.pop(self.job("PLN-90")["id"])
        self.fake.idle.add(self.job("PLN-90")["id"])  # it stopped again, the tile still in flight: the merge didn't land
        self.tick()
        self.look()
        self.assertIn("its merge onto demo didn't land", self.fake.told[-1])

    def test_a_merge_that_landed_with_work_outstanding_is_told_to_finish_not_to_fix(self):
        self.started()
        self.ready = {"PLN-90"}
        self.fake.idle.add(self.job("PLN-90")["id"])
        self.tick()
        self.look()  # the run sends PLN-90 its merge
        self.fake.idle.add(self.job("PLN-90")["id"])  # it merged, and stopped with its tile in flight: a sub-task is open
        self.tick()
        real = autopilot.landed
        autopilot.landed = lambda store, job: True
        try:
            self.look()
        finally:
            autopilot.landed = real
        self.assertIn("its merge onto demo landed", self.fake.told[-1])

    def test_a_merge_the_person_sent_to_a_story_cut_from_the_trunk_is_left_to_them(self):
        self.fake = Landing(trunk="main", now=lambda: self.clock)
        self.started()
        self.ready = {"PLN-90"}
        self.fake.idle.add(self.job("PLN-90")["id"])
        self.tick()
        self.assertIsNone(pickup.reply(self.store, "PLN-90", "", ["merge"], sessions=self.fake, snap=self.snap()))  # the person's Merge
        told = len(self.fake.told)
        self.fake.idle.add(self.job("PLN-90")["id"])
        self.fake.asking[self.job("PLN-90")["id"]] = "question"
        self.tick()
        self.look()
        self.assertEqual(len(self.fake.told), told)

    def test_a_gone_session_is_restarted(self):
        self.started()
        self.fake.live.discard(self.job("PLN-92")["id"])
        self.tick()
        self.assertEqual(self.job("PLN-92")["state"], "lost")
        self.look()
        self.assertEqual(self.fake.resumed, [self.job("PLN-92")["session"]])

    def test_sub_stories_ready_together_are_merged_one_at_a_time_onto_base_never_pushed(self):
        self.started()
        self.ready = {"PLN-90", "PLN-91"}
        for k in self.ready:
            self.fake.idle.add(self.job(k)["id"])
        self.tick()
        self.look()
        run = pickup.load(self.store)["merges"]["PLN-70"]
        self.assertEqual((run["current"], run["left"], run["steps"]), ("PLN-90", ["PLN-91"], []))
        self.assertEqual([self.about(t) for t in self.fake.told], ["PLN-90"])
        self.assertIn("fast-forward demo to it", self.fake.told[0])
        self.assertNotIn("push", self.fake.told[0].split("fast-forward demo")[1].split("\n\n")[0].lower())
        self.look()  # a run is going: no second one, and PLN-91 waits its turn
        self.assertEqual(len(self.fake.told), 1)
        self.done.add("PLN-90")
        self.tick()
        self.assertEqual([self.about(t) for t in self.fake.told], ["PLN-90", "PLN-91"])

    def test_sub_stories_cut_from_the_trunk_are_not_merged(self):
        self.fake = Landing(trunk="main", now=lambda: self.clock)
        self.started()
        self.ready = {"PLN-90"}
        self.fake.idle.add(self.job("PLN-90")["id"])
        self.tick()
        said = self.look()
        self.assertEqual(self.fake.told, [])
        self.assertTrue(any("wasn't cut from a Base of its own" in s for s in said))

    def test_the_master_waits_while_its_sub_stories_work(self):
        self.started()
        self.assertNotIn("PLN-70", {j["key"] for j in pickup.load(self.store)["jobs"]})
        self.look()
        self.assertEqual(self.fake.told, [])

    def test_the_master_writes_the_report_once_all_have_landed_and_updates_it_after_a_follow_up(self):
        self.started()
        self.done = set(self.TITLES)
        for k in self.TITLES:  # each session stopped once its merge landed
            self.fake.live.discard(self.job(k)["id"])
        self.tick()  # the last sub-story left In flight: the master is picked up for its report
        self.tick()
        master = self.job("PLN-70")
        self.assertTrue(master.get("autopilot"))
        self.assertIn("your work is the report", pickup.prompt(self.store, master, "b", Path("/x/wt")))
        self.fake.idle.add(master["id"])
        self.master_lines += "  **Ready for review:** report written.\n"
        self.tick()
        self.look()
        self.assertEqual(self.fake.told, [])  # its report covers what has landed: nothing to say
        self.TITLES = {**self.TITLES, "PLN-93": "Q3 changed"}  # the person changed an answer: a follow-up sub-story
        self.done.discard("PLN-93")
        self.tick()
        self.look()
        self.assertEqual(self.fake.told, [])  # it waits while the follow-up works
        self.done.add("PLN-93")
        self.tick()
        self.look()
        to_master = [t for t in self.fake.told if "replied about PLN-70" in t]
        self.assertEqual(len(to_master), 1)
        self.assertIn("Every sub-story of PLN-70 has landed on its Base again", to_master[0])

    def test_a_story_that_keeps_stopping_is_left_to_the_person_after_the_limit(self):
        self.started()
        for _ in range(autopilot.LIMIT + 2):
            self.fake.idle.add(self.job("PLN-90")["id"])
            self.fake.asking[self.job("PLN-90")["id"]] = "question"
            self.tick()
            self.look()
        self.assertEqual(len(self.fake.told), autopilot.LIMIT)


    def test_a_gone_session_that_is_ready_is_not_restarted_but_merged(self):
        self.started()
        self.ready = {"PLN-92"}
        self.fake.live.discard(self.job("PLN-92")["id"])
        self.tick()
        self.look()
        self.assertEqual(self.fake.resumed[:1], [self.job("PLN-92")["session"]])  # resumed by its merge, not a restart
        self.assertIn("fast-forward demo to it", self.fake.told[0])

    def test_a_story_with_no_base_is_told_landing_is_the_persons(self):
        job = {"key": "PLN-80", "title": "T", "text": "- [ ] PLN-80 **T.**\n  Autopilot", "autopilot": True}
        text = pickup.prompt(self.store, job, "b", Path("/x/wt"))
        self.assertIn("landing it is the person's", text)
        self.assertNotIn("the board lands the story on", text)


class Alone(unittest.TestCase):
    """A story on its own on autopilot: merged when ready, onto its Base only."""

    def setUp(self):
        self.store = stores.Store(tempfile.mkdtemp())
        self.clock = 1000
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def run_ready(self, trunk, lines="  Autopilot\n  Base: demo\n"):
        fake = Landing(trunk=trunk, now=lambda: self.clock)
        board = f"## In flight\n\n- [ ] PLN-80 **On its own.**\n{lines}"
        pickup.tick(self.store, in_flight(self.store, "## In flight\n"), sessions=fake)
        pickup.tick(self.store, in_flight(self.store, board), sessions=fake)
        sid = pickup.load(self.store)["jobs"][-1]["id"]
        fake.idle.add(sid)
        board += "  **Ready for review:** green.\n"
        self.clock += 600
        pickup.tick(self.store, in_flight(self.store, board), sessions=fake)
        said = autopilot.look(self.store, reader.Snapshot(self.store, {self.store.build: board}), sessions=fake)
        return fake, said

    def test_a_ready_story_cut_from_its_base_is_sent_its_merge(self):
        fake, _ = self.run_ready("demo")
        self.assertEqual(len(fake.told), 1)
        self.assertIn("fast-forward demo to it", fake.told[0])

    def test_a_ready_story_cut_from_the_trunk_is_left_for_the_person(self):
        fake, said = self.run_ready("main")
        self.assertEqual(fake.told, [])
        self.assertTrue(any("merging it is yours" in s for s in said))


class TrunkLanding(unittest.TestCase):
    """A story on autopilot whose Base the board made lands that Base on the trunk once it is wholly done,
    as the store's autopilotMerge, autopilotSquash and autopilotPush settings say. Whether a merge or a
    landing went through is read by git, in a throwaway repo."""

    TITLES = {"PLN-90": "One", "PLN-91": "Two"}
    # What dev (e5157bd) told a session with autopilotMerge off, by sha256: the autopilot paragraph for a
    # story on its own Base, a sub-story, a story on a Base a person wrote, one with no Base; the nudge; and
    # the merge reply in two repos and in one, full suite on.
    DEV = {"PLN-80": "89279c2067e644b24e6a76cc0884a002de96cff58bec0b213b4899ca2c5a6119",
           "PLN-81": "b4b51d6080c4d1ef3190972889b23e74bce8ae3a1ea32f11718e016a5810cc68",
           "PLN-82": "f1ee8af63d66afd328748113758789d9285180b9865cac6611f134f3932c74b7",
           "PLN-83": "c0b57d11ee11730bfdd63b26e07e43adc99987b7381c5b118a9569a9a13b554e",
           "nudge": "0858fe90a72077135e6742393b8964e1051bf2a47f51457cbcae5f371ed123ed",
           "reply 2": "b6f38c6fbd9bb07615a008a7aaf36eaa86da2ca38ee6fea318783b41ae955619",
           "reply 1": "2b88e998e4262e68233a380b6804b1f0b591e922d4af9e6583c6798a520ed29d"}

    def setUp(self):
        self.store = stores.Store(tempfile.mkdtemp())
        self.clock = 1000
        self.git = Git()
        self.fake = Landing(trunk=None, repo=self.git.path, now=lambda: self.clock)
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        self.done, self.master_lines = set(), "  Autopilot\n  Base: autopilot/pln-70\n  Sessions: 2\n"

    def about(self, told):
        return re.search(r"replied about (PLN-\d+)", told).group(1)

    def told_to(self, key):
        return [t for t in self.fake.told if f"about {key}" in t]

    def job(self, key):
        return next(j for j in reversed(pickup.load(self.store)["jobs"]) if j["key"] == key)

    def stops(self, key, asking=None):
        """Its session stops, its tile still in flight."""
        sid = self.job(key)["id"]
        self.fake.idle.add(sid)
        if asking:
            self.fake.asking[sid] = asking

    # A story on its own: PLN-80's branch has work, its Base autopilot/pln-80 is cut from main.
    def alone(self, lines, keys=("PLN-80",)):
        self.store.parallel = len(keys)
        for k in keys:
            self.git.move(f"autopilot/{k.lower()}", "main")
            self.git.work(k.lower())
        board = "## In flight\n\n" + "".join(f"- [ ] {k} **On its own.**\n{lines.replace('KEY', k.lower())}" for k in keys)
        pickup.tick(self.store, in_flight(self.store, "## In flight\n"), sessions=self.fake)
        pickup.tick(self.store, in_flight(self.store, board), sessions=self.fake)
        for j in pickup.load(self.store)["jobs"]:
            self.fake.idle.add(j["id"])
        self.alone_board = board.replace("**On its own.**\n", "**On its own.**\n  **Ready for review:** green.\n")
        return self.again()

    def again(self):
        """A tick and a look at the stories on their own."""
        self.clock += 600
        pickup.tick(self.store, in_flight(self.store, self.alone_board), sessions=self.fake)
        return autopilot.look(self.store, reader.Snapshot(self.store, {self.store.build: self.alone_board}), sessions=self.fake)

    def test_a_ready_story_on_its_own_base_is_sent_its_merge_then_the_landing_on_the_trunk(self):
        self.alone("  Autopilot\n  Base: autopilot/KEY\n")
        self.assertEqual(len(self.fake.told), 1)
        told = self.fake.told[0]
        self.assertLess(told.index("fast-forward autopilot/pln-80 to it"), told.index("Land autopilot/pln-80 on main"))
        self.assertIn("into one, its subject carrying PLN-80", told.split("Land autopilot/pln-80")[1])
        self.assertIn("`git merge --ff-only autopilot/pln-80`", told)
        self.assertIn("switch your worktree back to pln-80", told)
        self.assertNotIn("push main", told)
        self.assertTrue(self.job("PLN-80")["land"])

    def test_the_landing_squashes_and_pushes_as_the_settings_say(self):
        self.store.autopilot_squash, self.store.autopilot_push = False, True
        self.alone("  Autopilot\n  Base: autopilot/KEY\n")
        landing = self.fake.told[0].split("Land autopilot/pln-80 on main")[1]
        self.assertNotIn("Squash the commits", landing)
        self.assertIn("Then push main.", landing)

    def test_the_full_suite_runs_in_the_landing_not_after_the_merge_onto_base(self):
        self.store.full_suite_on_merge = True
        self.alone("  Autopilot\n  Base: autopilot/KEY\n")
        told = self.fake.told[0]
        self.assertNotIn("the merge left at", told)
        self.assertIn("Run the full suite on autopilot/pln-80, every test tier this repo has: it checks what lands on main", told)
        self.assertIn("`- [ ] **Full suite** on main`", told)
        self.assertLess(told.index("Run the full suite"), told.index("Fast-forward main to autopilot/pln-80"))

    def test_with_autopilot_merge_off_a_story_stops_on_its_base(self):
        self.store.autopilot_merge = False
        self.alone("  Autopilot\n  Base: autopilot/KEY\n")
        self.assertEqual(len(self.fake.told), 1)
        self.assertIn("fast-forward autopilot/pln-80 to it", self.fake.told[0])
        self.assertNotIn("on main", self.fake.told[0])
        self.assertNotIn("land", self.job("PLN-80"))

    def test_with_autopilot_merge_off_what_sessions_are_told_is_what_dev_told_them(self):
        self.store.autopilot_merge = False
        sha = lambda t: hashlib.sha256(t.encode("utf-8")).hexdigest()
        jobs = [{"key": "PLN-80", "autopilot": True, "base": "autopilot/pln-80"},
                {"key": "PLN-81", "autopilot": True, "base": "autopilot/pln-70", "master": "PLN-70"},
                {"key": "PLN-82", "autopilot": True, "base": "demo"},
                {"key": "PLN-83", "autopilot": True}]
        for j in jobs:
            self.assertEqual(sha(pickup.autopilot_paragraph(self.store, j)), self.DEV[j["key"]], j["key"])
        self.assertEqual(sha(autopilot.nudge(self.store, "PLN-80")), self.DEV["nudge"])
        self.store.full_suite_on_merge = True
        job = {"key": "PLN-80", "branch": "pln-80", "base": "autopilot/pln-80", "ready": True,
               "repos": [{"name": "app", "worktree": "/x/a", "trunk": "autopilot/pln-80"},
                         {"name": "lib", "worktree": "/x/l", "trunk": "autopilot/pln-80"}]}
        for n, j in (("reply 2", job), ("reply 1", {**job, "repos": job["repos"][:1]})):
            self.assertEqual(sha(pickup.reply_text(self.store, j, "Autopilot: the story is ready, so land it.", ["merge"])), self.DEV[n], n)

    def test_a_base_a_person_wrote_is_never_landed_on_the_trunk(self):
        self.alone("  Autopilot\n  Base: shared-work\n")
        self.assertEqual(len(self.fake.told), 1)
        self.assertIn("fast-forward shared-work to it", self.fake.told[0])
        self.assertNotIn("on main", self.fake.told[0])
        job = {"key": "PLN-80", "title": "T", "text": "", "autopilot": True, "base": "shared-work"}
        self.assertIn("landing shared-work on the trunk is the person's", pickup.prompt(self.store, job, "b", Path("/x/wt")))

    def test_one_landing_per_trunk_at_a_time_and_a_landing_stopped_partway_still_holds_the_trunk(self):
        self.alone("  Autopilot\n  Base: autopilot/KEY\n", keys=("PLN-80", "PLN-81"))
        self.assertEqual([self.about(t) for t in self.fake.told], ["PLN-80"])
        self.git.move("autopilot/pln-80", "pln-80")  # its merge onto Base went through, its landing didn't
        self.stops("PLN-80")
        self.again()
        self.assertEqual([self.about(t) for t in self.fake.told], ["PLN-80", "PLN-80"])  # sent back, PLN-81 still waits
        self.assertIn("autopilot/pln-80 didn't land on the trunk", self.fake.told[-1])

    def test_a_story_taken_off_autopilot_mid_landing_no_longer_holds_its_trunk_and_is_said_once(self):
        self.alone("  Autopilot\n  Base: autopilot/KEY\n", keys=("PLN-80", "PLN-81"))
        self.git.move("autopilot/pln-80", "pln-80")
        self.stops("PLN-80")
        self.alone_board = self.alone_board.replace("  Autopilot\n", "", 1)  # the person took PLN-80's Autopilot line off
        said = self.again()
        self.assertEqual([self.about(t) for t in self.fake.told], ["PLN-80", "PLN-81"])
        self.assertEqual(len([s for s in said if "PLN-80" in s and "no longer holds main" in s]), 1)
        self.assertEqual([s for s in self.again() if "no longer holds" in s], [])

    def test_a_story_given_up_mid_landing_no_longer_holds_its_trunk_nor_is_sent_it_again(self):
        for limit, part in ((autopilot.LIMIT, "counts"), (autopilot.TOTAL_LIMIT, "totals")):
            with self.subTest(part):
                self.setUp()
                self.alone("  Autopilot\n  Base: autopilot/KEY\n", keys=("PLN-80", "PLN-81"))
                self.git.move("autopilot/pln-80", "pln-80")
                with pickup.ledger.Ledger(self.store).change() as state:
                    state["autopilot"][part]["PLN-80"] = limit
                self.stops("PLN-80")
                said = self.again()
                self.assertEqual([self.about(t) for t in self.fake.told], ["PLN-80", "PLN-81"])
                self.assertTrue(any("no longer holds main" in s for s in said))

    def test_a_session_at_work_on_its_landing_holds_its_trunk_even_once_taken_off_autopilot(self):
        self.alone("  Autopilot\n  Base: autopilot/KEY\n", keys=("PLN-80", "PLN-81"))
        self.assertEqual([self.about(t) for t in self.fake.told], ["PLN-80"])
        self.assertEqual(self.job("PLN-80")["state"], "started")  # at work on its landing, maybe mid fast-forward
        self.alone_board = self.alone_board.replace("  Autopilot\n", "", 1)  # the person took PLN-80's Autopilot line off
        self.again()
        self.assertEqual([self.about(t) for t in self.fake.told], ["PLN-80"])  # PLN-81 waits for main

    def test_a_story_given_up_before_its_landing_is_said_to_be_the_persons_once(self):
        with pickup.ledger.Ledger(self.store).change() as state:
            state.setdefault("autopilot", {}).setdefault("totals", {})["PLN-80"] = autopilot.TOTAL_LIMIT
        said = self.alone("  Autopilot\n  Base: autopilot/KEY\n")
        self.assertEqual(self.fake.told, [])
        self.assertEqual(len([s for s in said if "PLN-80" in s and "landing it on the trunk is yours" in s]), 1)
        self.assertEqual([s for s in self.again() if "landing it on the trunk is yours" in s], [])

    def test_a_story_on_its_own_on_base_but_not_the_trunk_is_sent_back_to_land_it_again(self):
        self.alone("  Autopilot\n  Base: autopilot/KEY\n")
        self.git.move("autopilot/pln-80", "pln-80")
        self.stops("PLN-80")
        self.again()
        self.assertIn("autopilot/pln-80 didn't land on the trunk", self.fake.told[-1])
        self.assertIn("Land autopilot/pln-80 on main", self.fake.told[-1])
        self.assertNotIn("fast-forward autopilot/pln-80 to it", self.fake.told[-1])  # its merge onto Base is behind it
        self.assertEqual(pickup.load(self.store)["autopilot"]["merges"]["PLN-80"], 2)

    def test_a_base_still_at_the_trunk_because_the_merge_onto_it_failed_is_not_taken_for_landed(self):
        self.alone("  Autopilot\n  Base: autopilot/KEY\n")
        self.stops("PLN-80")  # Base is still main: trivially "in the trunk", but the story isn't on it
        self.again()
        self.assertIn("its merge onto autopilot/pln-80 didn't land", self.fake.told[-1])

    def test_a_landing_that_went_through_with_the_story_still_in_flight_is_told_to_finish(self):
        self.alone("  Autopilot\n  Base: autopilot/KEY\n")
        self.git.move("autopilot/pln-80", "pln-80")
        self.git.move("main", "autopilot/pln-80")
        self.stops("PLN-80")
        self.again()
        self.assertIn("it landed autopilot/pln-80 on the trunk", self.fake.told[-1])

    def test_a_landing_is_known_from_the_job_so_forgetting_autopilots_memory_does_not_close_it_on_base(self):
        self.alone("  Autopilot\n  Base: autopilot/KEY\n")
        self.git.move("autopilot/pln-80", "pln-80")
        with pickup.ledger.Ledger(self.store).change() as state:  # a crash, or a park and unpark, lost what autopilot kept
            state.pop("autopilot")
        self.stops("PLN-80")
        self.again()
        self.assertIn("autopilot/pln-80 didn't land on the trunk", self.fake.told[-1])
        self.assertNotIn("its merge onto autopilot/pln-80 landed", self.fake.told[-1])

    def test_a_story_that_asks_mid_landing_is_told_to_finish_but_not_while_another_lands_on_its_trunk(self):
        self.alone("  Autopilot\n  Base: autopilot/KEY\n", keys=("PLN-80", "PLN-81"))
        self.git.move("autopilot/pln-80", "pln-80")
        with pickup.ledger.Ledger(self.store).change() as state:  # PLN-81 is landing on main too, at work
            j = next(j for j in reversed(state["jobs"]) if j["key"] == "PLN-81")
            j.update(land=True, tidy=True, closing=True)
            self.fake.idle.discard(j["id"])
        self.stops("PLN-80", asking="question")
        self.again()
        self.assertEqual(len(self.told_to("PLN-80")), 1)  # only its first landing
        with pickup.ledger.Ledger(self.store).change() as state:  # PLN-81's landing is done with
            next(j for j in reversed(state["jobs"]) if j["key"] == "PLN-81")["land"] = False
        self.again()
        self.assertIn("you stopped partway through landing it", self.told_to("PLN-80")[-1])
        self.assertIn("Land autopilot/pln-80 on main", self.told_to("PLN-80")[-1])
        self.assertNotIn("fast-forward autopilot/pln-80 to it", self.told_to("PLN-80")[-1])

    def test_turning_autopilot_merge_off_mid_landing_leaves_the_rest_to_the_person(self):
        self.alone("  Autopilot\n  Base: autopilot/KEY\n")
        self.git.move("autopilot/pln-80", "pln-80")
        self.store.autopilot_merge = False
        self.stops("PLN-80")
        said = self.again()
        self.assertEqual(len(self.fake.told), 1)
        self.assertTrue(any("finishing it is yours" in s for s in said))

    def test_a_landing_in_several_repos_names_base_and_each_trunk(self):
        job = {"key": "PLN-80", "branch": "pln-80", "base": "autopilot/pln-80",
               "repos": [{"name": "app", "worktree": "/x/a", "trunk": "autopilot/pln-80"},
                         {"name": "lib", "worktree": "/x/l", "trunk": "autopilot/pln-80"}]}
        told = pickup.reply_text(self.store, job, "", ["merge"], land=True)
        self.assertIn("app (Base autopilot/pln-80, trunk main, worktree /x/a), lib (Base autopilot/pln-80, trunk main, worktree /x/l)", told)
        self.assertIn("fast-forward autopilot/pln-80 to it", told)
        self.assertIn("Land autopilot/pln-80 on its repo's trunk (in each repo its own: app main, lib main)", told)
        self.assertNotIn("(trunk autopilot/pln-80", told)

    def test_the_prompt_says_the_board_sends_the_landing(self):
        job = {"key": "PLN-80", "title": "T", "text": "", "autopilot": True, "base": "autopilot/pln-80"}
        on = pickup.prompt(self.store, job, "b", Path("/x/wt"))
        self.assertNotIn("Don't merge autopilot/pln-80 anywhere", on)
        self.assertIn("the board tells you to land autopilot/pln-80 on the trunk", on)
        self.assertIn("on the trunk", autopilot.nudge(self.store, "PLN-80"))
        sub = {**job, "key": "PLN-81", "base": "autopilot/pln-70", "master": "PLN-70"}
        self.assertIn("the board sends it to PLN-70's session, not yours", pickup.prompt(self.store, sub, "b", Path("/x/wt")))

    # A master: its sub-stories' work is on Base autopilot/pln-70, which is ahead of main.
    def board(self):
        def tile(k):
            return f"- [{'x' if k in self.done else ' '}] {k} **{self.TITLES[k]}.**\n  Part of PLN-70.\n"
        flying = "".join(tile(k) for k in self.TITLES if k not in self.done)
        landed = "".join(tile(k) for k in self.TITLES if k in self.done)
        return f"## In flight\n\n- [ ] PLN-70 **Dark mode.**\n{self.master_lines}{flying}\n## Done\n\n{landed}"

    def snap(self):
        return reader.Snapshot(self.store, {self.store.build: self.board()})

    def tick(self):
        self.clock += 600
        pickup.tick(self.store, in_flight(self.store, self.board()), sessions=self.fake, snap=self.snap())

    def look(self):
        return autopilot.look(self.store, self.snap(), sessions=self.fake)

    def master_ready(self, keep=()):
        """Every sub-story landed on Base (those in keep still at work, told to merge), and the master's report written."""
        self.store.parallel = 2  # the master's session starts beside one still finishing its merge
        self.git.work("autopilot/pln-70")  # the sub-stories' work, on Base
        self.git.move("pln-70", "autopilot/pln-70")  # the master's own branch, cut from Base, with nothing of its own
        pickup.tick(self.store, in_flight(self.store, "## In flight\n"), sessions=self.fake)
        self.tick()
        for k in keep:
            with pickup.ledger.Ledger(self.store).change() as state:
                next(j for j in state["jobs"] if j["key"] == k)["closing"] = True
        self.done = set(self.TITLES)
        for k in self.TITLES:
            if k not in keep:
                self.fake.live.discard(self.job(k)["id"])
        self.tick()
        self.tick()
        self.fake.idle.add(self.job("PLN-70")["id"])
        self.master_lines += "  **Ready for review:** report written.\n"
        self.tick()

    def to_master(self):
        return self.told_to("PLN-70")

    def test_a_ready_master_whose_sub_stories_have_all_landed_is_sent_the_landing(self):
        self.master_ready()
        self.look()
        self.assertEqual(len(self.to_master()), 1)
        told = self.to_master()[0]
        self.assertIn("Land autopilot/pln-70 on main", told)
        self.assertIn("PLN-90 and PLN-91", told)  # the squashed commit's body names its sub-stories
        self.assertNotIn("fast-forward autopilot/pln-70 to it", told)  # the master's own branch isn't merged
        self.assertTrue(self.job("PLN-70").get("land"))

    def test_with_autopilot_merge_off_a_ready_master_is_not_landed(self):
        self.store.autopilot_merge = False
        self.master_ready()
        self.look()
        self.assertEqual(self.to_master(), [])

    def test_no_landing_while_a_sub_story_is_still_merging_onto_base(self):
        self.master_ready(keep=("PLN-91",))
        self.look()
        self.assertEqual(self.to_master(), [])
        self.fake.live.discard(self.job("PLN-91")["id"])  # its merge finished
        self.tick()
        self.look()
        self.assertEqual(len(self.to_master()), 1)

    def test_a_master_landing_that_did_not_land_is_counted_and_sent_back_until_the_limit(self):
        self.master_ready()
        self.look()
        for _ in range(autopilot.MERGE_LIMIT):
            self.stops("PLN-70")  # it stopped, the master still in flight, Base still ahead of main
            self.tick()
            self.look()
        sent_back = [t for t in self.to_master() if "didn't land on the trunk" in t]
        self.assertEqual(len(sent_back), autopilot.MERGE_LIMIT - 1)
        self.assertIn("Land autopilot/pln-70 on main", sent_back[0])
        self.assertEqual(pickup.load(self.store)["autopilot"]["merges"]["PLN-70"], autopilot.MERGE_LIMIT)

    def test_a_master_landing_that_went_through_with_the_master_still_in_flight_is_told_to_finish(self):
        self.master_ready()
        self.look()
        self.git.move("main", "autopilot/pln-70")
        self.stops("PLN-70")
        self.tick()
        self.look()
        self.assertIn("landed autopilot/pln-70 on the trunk", self.to_master()[-1])

    def test_a_master_whose_base_someone_deleted_mid_landing_is_not_taken_for_landed(self):
        self.master_ready()
        self.look()
        self.git("branch", "-D", "autopilot/pln-70")  # its sub-stories' work never reached main
        self.stops("PLN-70")
        self.tick()
        said = self.look()
        self.assertEqual(len(self.to_master()), 1)  # neither told it landed nor sent to land a Base that is gone
        self.assertTrue(any("autopilot/pln-70 is gone, and the board didn't delete it" in s for s in said))

    def test_a_base_the_tidy_deleted_after_its_landing_counts_as_on_the_trunk(self):
        self.git.work("autopilot/pln-70")
        tip = self.git("rev-parse", "autopilot/pln-70").stdout.strip()
        self.git.move("main", "autopilot/pln-70")
        self.git("branch", "-D", "autopilot/pln-70")
        job = {"key": "PLN-70", "base": "autopilot/pln-70", "branch": "pln-70",
               "repos": [{"name": "app", "worktree": str(self.git.path), "trunk": "autopilot/pln-70"}]}
        self.assertFalse(autopilot.on_trunk(self.store, job))  # gone, and nothing says the board deleted it
        self.assertTrue(autopilot.on_trunk(self.store, {**job, "base_gone": {"app": tip}}))

    def test_a_merge_the_person_sent_to_a_master_is_not_taken_for_a_landing(self):
        self.store.autopilot_merge = False
        self.master_ready()
        self.assertIsNone(pickup.reply(self.store, "PLN-70", "", ["merge"], sessions=self.fake, snap=self.snap()))
        self.git.work("pln-70", on="autopilot/pln-70")  # the master's own work, not merged onto Base
        self.stops("PLN-70")
        self.tick()
        self.look()
        self.assertIn("its merge onto autopilot/pln-70 didn't land", self.to_master()[-1])

    def test_a_ready_master_whose_session_is_gone_is_resumed_by_its_landing(self):
        self.master_ready()
        self.fake.live.discard(self.job("PLN-70")["id"])
        self.tick()
        self.assertEqual(self.job("PLN-70")["state"], "lost")
        self.look()
        self.assertEqual(len(self.to_master()), 1)
        self.assertIn("Land autopilot/pln-70 on main", self.to_master()[0])

    def test_a_ready_master_whose_session_failed_is_restarted(self):
        self.master_ready()
        with pickup.ledger.Ledger(self.store).change() as state:
            next(j for j in reversed(state["jobs"]) if j["key"] == "PLN-70")["state"] = "failed"
        started = len(self.fake.started) + len(self.fake.resumed)
        self.look()
        self.assertGreater(len(self.fake.started) + len(self.fake.resumed), started)


class TrunkLine(unittest.TestCase):
    """A "Trunk: X" line: an autopilot story cut from, and landed on, X instead of the store's trunk."""

    setUp, about, told_to, job, stops, again = (TrunkLanding.setUp, TrunkLanding.about, TrunkLanding.told_to, TrunkLanding.job,
                                                TrunkLanding.stops, TrunkLanding.again)
    LINES = "  Autopilot\n  Base: autopilot/KEY\n  Trunk: release\n"

    def alone(self, lines=LINES, keys=("PLN-80",)):
        """Ready stories on their own, release ahead of main; lines: each tile's lines, or {key: lines}."""
        self.git.move("release", "main")
        self.git.work("release")
        self.store.parallel = len(keys)
        each = lines if isinstance(lines, dict) else {k: lines for k in keys}
        for k in keys:
            self.git.move(f"autopilot/{k.lower()}", "release" if "Trunk: release" in each[k] else "main")
            self.git.work(k.lower(), on=f"autopilot/{k.lower()}")
        board = "## In flight\n\n" + "".join(f"- [ ] {k} **On its own.**\n{each[k].replace('KEY', k.lower())}" for k in keys)
        pickup.tick(self.store, in_flight(self.store, "## In flight\n"), sessions=self.fake)
        pickup.tick(self.store, in_flight(self.store, board), sessions=self.fake)
        for j in pickup.load(self.store)["jobs"]:
            self.fake.idle.add(j["id"])
        self.alone_board = board.replace("**On its own.**\n", "**On its own.**\n  **Ready for review:** green.\n")
        return self.again()

    def test_the_trunk_line_is_read_and_a_sub_story_takes_its_masters(self):
        tiles = in_flight(self.store, "## In flight\n\n- [ ] PLN-70 **M.**\n  Autopilot\n  Base: autopilot/pln-70\n  Trunk: release\n"
                                      "- [ ] PLN-71 **S.**\n  Part of PLN-70.\n- [ ] PLN-80 **Alone.**\n  Autopilot\n  Base: autopilot/pln-80\n")
        jobs = {j["key"]: j for j in pickup.entered(set(), tiles)}
        self.assertEqual(jobs["PLN-71"]["trunk"], "release")
        self.assertNotIn("trunk", jobs["PLN-80"])

    def test_the_base_is_cut_from_the_trunk_line_and_from_the_repos_trunk_when_it_has_no_such_branch(self):
        self.git.work("release")
        app = stores.Repo("app", self.git.path, "main", True)
        job = {"key": "PLN-80", "autopilot": True, "base": "autopilot/pln-80", "trunk": "release"}
        said = pickup.autopilot_base(self.store, job, [app])
        self.assertEqual(self.git("rev-parse", "autopilot/pln-80").stdout, self.git("rev-parse", "release").stdout)
        self.assertEqual(said, ["PLN-80 is on autopilot: cut autopilot/pln-80 from release in app"])
        said = pickup.autopilot_base(self.store, {**job, "key": "PLN-81", "base": "autopilot/pln-81", "trunk": "nowhere"}, [app])
        self.assertEqual(self.git("rev-parse", "autopilot/pln-81").stdout, self.git("rev-parse", "main").stdout)
        self.assertIn("its Trunk line names nowhere, which isn't a branch in app", said[0])

    def test_the_landing_names_the_trunk_line(self):
        self.store.autopilot_push = True
        self.alone()
        told = self.fake.told[0]
        self.assertIn("Land autopilot/pln-80 on release", told)
        self.assertIn("Fast-forward release to autopilot/pln-80", told)
        self.assertIn("Then push release.", told)
        self.assertNotIn("main", told)

    def test_the_prompt_names_the_trunk_line(self):
        job = {"key": "PLN-80", "title": "T", "text": "", "autopilot": True, "base": "autopilot/pln-80", "trunk": "release"}
        self.assertIn("the board tells you to land autopilot/pln-80 on release", pickup.prompt(self.store, job, "b", Path("/x/wt")))

    def test_one_landing_per_branch_keyed_on_the_trunk_line(self):
        self.alone(keys=("PLN-80", "PLN-81"))
        self.assertEqual([self.about(t) for t in self.fake.told], ["PLN-80"])  # both land on release

    def test_landings_on_different_branches_go_at_once(self):
        self.alone(lines={"PLN-80": self.LINES, "PLN-81": "  Autopilot\n  Base: autopilot/KEY\n"}, keys=("PLN-80", "PLN-81"))
        self.assertEqual(sorted(self.about(t) for t in self.fake.told), ["PLN-80", "PLN-81"])  # release and main
        self.assertIn("Land autopilot/pln-81 on main", self.told_to("PLN-81")[0])

    def test_on_base_and_in_main_but_not_in_the_trunk_line_is_a_landing_that_did_not_land(self):
        self.alone()
        self.git.move("autopilot/pln-80", "pln-80")
        self.git.move("main", "pln-80")  # on main, which isn't where it lands
        self.stops("PLN-80")
        self.again()
        self.assertIn("autopilot/pln-80 didn't land on the trunk", self.fake.told[-1])
        self.git.move("release", "pln-80")
        self.stops("PLN-80")
        self.again()
        self.assertIn("it landed autopilot/pln-80 on the trunk", self.fake.told[-1])

    def test_a_trunk_line_written_after_the_cut_is_not_landed_on_and_is_said_once(self):
        self.git.move("release", "main")
        self.git.work("release")
        self.git.move("autopilot/pln-80", "main")  # cut from main: the tile had no Trunk line then
        self.git.work("pln-80", on="autopilot/pln-80")
        board = "## In flight\n\n- [ ] PLN-80 **On its own.**\n  Autopilot\n  Base: autopilot/pln-80\n"
        pickup.tick(self.store, in_flight(self.store, "## In flight\n"), sessions=self.fake)
        pickup.tick(self.store, in_flight(self.store, board), sessions=self.fake)
        self.fake.idle.add(self.job("PLN-80")["id"])
        self.alone_board = board.replace("**On its own.**\n", "**On its own.**\n  **Ready for review:** green.\n") + "  Trunk: release\n"
        said = self.again() + self.again()
        self.assertEqual(len(self.fake.told), 1)
        self.assertIn("fast-forward autopilot/pln-80 to it", self.fake.told[0])  # its merge onto Base goes on
        self.assertNotIn("Land ", self.fake.told[0])
        self.assertEqual(len([s for s in said if "Trunk line changed to release after it was cut from main" in s]), 1)

    def test_a_story_whose_autopilot_base_is_gone_has_its_trunk_line_for_its_trunk(self):
        self.git.work("release")
        app = stores.Repo("app", self.git.path, "main", True)
        cut = {"key": "PLN-80", "base": "autopilot/pln-80", "trunk": "release",
               "repos": [{"name": "app", "worktree": str(self.git.path), "trunk": "autopilot/pln-80"}]}
        self.assertEqual(pickup.story_trunk(self.store, app, cut), "release")  # the Base the tidy deleted
        self.assertEqual(pickup.story_trunk(self.store, app, {k: v for k, v in cut.items() if k != "repos"}), "release")  # no cut yet
        self.assertEqual(pickup.story_trunk(self.store, app, {**cut, "trunk": "nowhere"}), "main")

    def ticked_late(self, cut_from, lines):
        """PLN-80 enters In flight with a Base: release line and no Autopilot, and is cut from cut_from;
        then its tile's lines become lines, as ticking the Autopilot box writes them. What the ticks said."""
        self.git.move("release", "main")
        self.git.work("release")
        self.git.work("pln-80", on=cut_from)
        self.fake.trunk = cut_from
        before = "## In flight\n\n- [ ] PLN-80 **On its own.**\n  Base: release\n"
        pickup.tick(self.store, in_flight(self.store, "## In flight\n"), sessions=self.fake)
        pickup.tick(self.store, in_flight(self.store, before), sessions=self.fake)
        self.assertNotIn("autopilot", self.job("PLN-80"))
        self.alone_board = "## In flight\n\n- [ ] PLN-80 **On its own.**\n" + lines
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for _ in range(2):
                self.clock += 600
                pickup.tick(self.store, in_flight(self.store, self.alone_board), sessions=self.fake)
        return out.getvalue()

    def test_a_story_ticked_onto_autopilot_after_its_cut_is_brought_onto_its_base(self):
        said = self.ticked_late("release", self.LINES.replace("KEY", "pln-80"))
        job = self.job("PLN-80")
        self.assertEqual((job["base"], job["trunk"], job["autopilot"]), ("autopilot/pln-80", "release", True))
        self.assertEqual([c["trunk"] for c in job["repos"]], ["autopilot/pln-80"])
        self.assertEqual(self.git("rev-parse", "autopilot/pln-80").stdout, self.git("rev-parse", "release").stdout)
        self.assertEqual(said.count("PLN-80 is on autopilot now: cut autopilot/pln-80 from release in app"), 1)
        self.fake.idle.add(job["id"])
        self.alone_board = self.alone_board.replace("**On its own.**\n", "**On its own.**\n  **Ready for review:** green.\n")
        self.again()
        self.assertEqual(len(self.fake.told), 1)
        told = self.fake.told[0]
        self.assertIn("fast-forward autopilot/pln-80 to it", told)  # merged onto its Base, not straight onto release
        self.assertIn("Land autopilot/pln-80 on release", told)

    def test_a_story_ticked_onto_autopilot_with_no_trunk_line_is_brought_onto_its_base_from_the_trunk(self):
        self.ticked_late("main", "  Autopilot\n  Base: autopilot/pln-80\n")
        job = self.job("PLN-80")
        self.assertEqual((job["base"], job["autopilot"]), ("autopilot/pln-80", True))
        self.assertNotIn("trunk", job)
        self.assertEqual(self.git("rev-parse", "autopilot/pln-80").stdout, self.git("rev-parse", "main").stdout)

    def test_a_story_ticked_onto_autopilot_whose_trunk_line_is_not_where_it_was_cut_from_keeps_its_cut_and_is_said_once(self):
        said = self.ticked_late("main", self.LINES.replace("KEY", "pln-80"))
        job = self.job("PLN-80")
        self.assertEqual(job["base"], "release")
        self.assertEqual([c["trunk"] for c in job["repos"]], ["main"])
        self.assertFalse(self.git.has("autopilot/pln-80"))
        self.assertEqual(said.count("PLN-80 is on autopilot now, but it was cut from main, not release"), 1)

    def test_a_queued_story_ticked_onto_autopilot_takes_its_tiles_base_and_trunk_line(self):
        tiles = in_flight(self.store, "## In flight\n\n- [ ] PLN-80 **On its own.**\n" + self.LINES.replace("KEY", "pln-80"))
        job = {"key": "PLN-80", "state": "waiting", "base": "release"}
        said = pickup.onto_autopilot(self.store, job, {t["key"]: t for t in tiles})
        self.assertEqual((job["base"], job["trunk"], job["autopilot"]), ("autopilot/pln-80", "release", True))
        self.assertIn("PLN-80 is on autopilot now", said)
        self.assertIsNone(pickup.onto_autopilot(self.store, job, {t["key"]: t for t in tiles}))  # nothing more to bring

    def test_a_paused_story_ticked_onto_autopilot_out_of_flight_is_brought_onto_its_base_when_it_comes_back(self):
        # requeue takes the tile's Base, Trunk and Autopilot lines but keeps the cuts it had (on release)
        self.git.work("release")
        tiles = in_flight(self.store, "## In flight\n\n- [ ] PLN-80 **On its own.**\n" + self.LINES.replace("KEY", "pln-80"))
        job = {"key": "PLN-80", "state": "waiting", "again": "paused", "base": "autopilot/pln-80", "trunk": "release", "autopilot": True,
               "repos": [{"name": "app", "worktree": str(self.git.path), "trunk": "release"}]}
        said = pickup.onto_autopilot(self.store, job, {t["key"]: t for t in tiles})
        self.assertEqual([c["trunk"] for c in job["repos"]], ["autopilot/pln-80"])
        self.assertEqual(self.git("rev-parse", "autopilot/pln-80").stdout, self.git("rev-parse", "release").stdout)
        self.assertIn("cut autopilot/pln-80 from release in app", said)

    def test_a_base_cut_in_one_repo_is_taken_back_when_another_repo_can_not_cut_it(self):
        self.git.work("release")
        other = Git()
        other("branch", "release")
        other("branch", "autopilot/pln-80/x")  # a branch under the Base's name: git can't make autopilot/pln-80 there
        tiles = in_flight(self.store, "## In flight\n\n- [ ] PLN-80 **On its own.**\n" + self.LINES.replace("KEY", "pln-80"))
        job = {"key": "PLN-80", "state": "started", "base": "release",
               "repos": [{"name": "app", "worktree": str(self.git.path), "trunk": "release"},
                         {"name": "api", "worktree": str(other.path), "trunk": "release"}]}
        said = pickup.onto_autopilot(self.store, job, {t["key"]: t for t in tiles})
        self.assertIn("could not be cut from release in api", said)
        self.assertFalse(self.git.has("autopilot/pln-80"))
        self.assertEqual(job["base"], "release")

    def test_a_trunk_line_no_repo_has_is_not_landed_on_and_is_said_once(self):
        said = self.alone(lines="  Autopilot\n  Base: autopilot/KEY\n  Trunk: nowhere\n")
        self.assertEqual(len(self.fake.told), 1)
        self.assertIn("fast-forward autopilot/pln-80 to it", self.fake.told[0])  # merged onto its Base, as a person-written Base is
        self.assertNotIn("Land ", self.fake.told[0])
        self.assertEqual(len([s for s in said + self.again() if "Trunk line names nowhere" in s]), 1)


class TidyBase(unittest.TestCase):
    """Once an autopilot story that landed is in Done, the tidy deletes its own Base (autopilot/<key>),
    here and on the remote, when git shows it in the trunk; never a Base a person wrote."""

    def setUp(self, tidy=True, base="autopilot/pln-07"):
        self.top = top = Path(tempfile.mkdtemp()).resolve()
        self.app, plans, self.origin = top / "app", top / "plans", top / "origin.git"
        (self.app / "docs").mkdir(parents=True)
        plans.mkdir()
        (plans / "board.json").write_text(json.dumps({"app": "../app", "trunk": "dev", "tidy": tidy}))
        (self.app / "docs" / "plans").symlink_to("../../plans")
        (self.app / "README").write_text("app\n")
        git(self.app, "init", "-q", "-b", "dev")
        self.commit(self.app, "init")
        git(top, "init", "-q", "--bare", str(self.origin))  # the remote is always a bare repo in a temp dir
        git(self.app, "remote", "add", "origin", str(self.origin))
        self.base = base
        git(self.app, "branch", base, "dev")
        self.store = stores.Store(plans)
        self.path, self.branch = pickup.prepare(self.store, {"key": "PLN-07", "title": "Small thing", "base": base})
        (self.path / "feature").write_text("done\n")
        self.commit(self.path, "the work")
        git(self.app, "branch", "-f", base, self.branch)  # its merge onto Base
        self.tile = ("- [x] PLN-07 **Small thing.**\n  Claude session `ab12cd34`: `claude attach ab12cd34`. "
                     f"Branch `{self.branch}`, worktree `{pickup.worktree_label(self.store, self.path)}`. Model `opus`. Started {DAY}.")
        job = {"key": "PLN-07", "title": "Small thing", "id": "ab12cd34", "state": "ended", "tidy": True, "land": True,
               "branch": self.branch, "base": base, "worktree": str(self.path),
               "repos": [{"name": self.store.main_repo.name, "worktree": str(self.path), "trunk": base}]}
        pickup.save(self.store, {"inflight": [], "jobs": [job]})
        self.said = []
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def commit(self, repo, message):
        git(repo, "add", "-A")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)

    def has(self, branch, where=None):
        where = where or self.app
        return subprocess.run(["git", "-C", str(where), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
                              capture_output=True).returncode == 0

    def land(self):
        git(self.app, "merge", "-q", "--ff-only", self.base)  # the landing: dev fast-forwarded to Base

    def run_it(self):
        snap = reader.Snapshot(self.store, {self.store.build: f"## In flight\n\n## Done\n\n{self.tile}\n"})
        return pickup.tidy_merged(self.store, snap, sessions=pickup.Sessions(sessions=lambda: {}, retire=lambda sid: True),
                                  now=5000, log=self.said.append)

    def test_a_landed_base_is_deleted_here_and_on_the_remote(self):
        self.land()
        git(self.app, "push", "-q", "origin", "dev", self.base)  # only ever to the bare repo in the temp dir
        said = self.run_it()
        self.assertFalse(self.has(self.base) or self.has(self.branch))
        self.assertTrue(any(l.startswith(f"deleted Base {self.base}") for l in said))
        self.assertFalse(self.has(self.base, self.origin))
        self.assertTrue(any(l == f"deleted branch {self.base} on origin" for l in said))
        self.assertNotIn("land", pickup.load(self.store)["jobs"][-1])
        self.assertIn(self.store.main_repo.name, pickup.load(self.store)["jobs"][-1]["base_gone"])  # the board's own delete, kept

    def test_a_base_not_in_the_trunk_is_kept(self):
        said = self.run_it()  # dev was never fast-forwarded: the story is in Done on its Base
        self.assertTrue(self.has(self.base))
        self.assertFalse(self.has(self.branch))  # its own branch, in Base, still goes
        self.assertIn(f"kept Base {self.base}: it isn't in dev", said)

    def test_a_base_a_person_wrote_is_kept(self):
        self.setUp(base="shared-work")
        self.land()
        self.run_it()
        self.assertTrue(self.has("shared-work"))

    def test_a_base_whose_story_was_never_told_to_land_is_kept(self):
        with pickup.ledger.Ledger(self.store).change() as state:
            state["jobs"][-1].pop("land")  # a merge the person sent: the story never landed Base on the trunk
        self.land()
        self.run_it()
        self.assertTrue(self.has(self.base))

    def test_a_base_a_live_story_still_works_on_is_kept(self):
        self.land()
        with pickup.ledger.Ledger(self.store).change() as state:
            state["jobs"].append({"key": "PLN-08", "title": "Sub", "id": "s9", "state": "idle", "branch": "pln-08", "base": self.base,
                                  "repos": [{"name": self.store.main_repo.name, "worktree": "/x/w", "trunk": self.base}]})
        said = self.run_it()
        self.assertTrue(self.has(self.base))
        self.assertIn(f"kept Base {self.base}: PLN-08 still works on it", said)
        self.assertFalse(self.has(self.branch))  # its own branch still goes

    def test_a_base_kept_for_a_live_story_is_deleted_once_that_story_is_done(self):
        self.land()
        with pickup.ledger.Ledger(self.store).change() as state:
            state["jobs"].append({"key": "PLN-08", "title": "Sub", "id": "s9", "state": "idle", "branch": "pln-08", "base": self.base,
                                  "repos": [{"name": self.store.main_repo.name, "worktree": "/x/w", "trunk": self.base}]})
        self.run_it()
        self.assertTrue(self.has(self.base))
        self.assertTrue(pickup.load(self.store)["jobs"][0].get("land"))  # still owed its Base's delete
        with pickup.ledger.Ledger(self.store).change() as state:
            state["jobs"][-1]["state"] = "ended"  # PLN-08 is done with it
        said = self.run_it()
        self.assertFalse(self.has(self.base))
        self.assertTrue(any(l.startswith(f"deleted Base {self.base}") for l in said))
        self.assertNotIn("land", pickup.load(self.store)["jobs"][0])
        self.assertIn(self.store.main_repo.name, pickup.load(self.store)["jobs"][0]["base_gone"])

    def test_a_story_back_at_work_is_no_longer_owed_its_held_bases_delete(self):
        self.land()
        with pickup.ledger.Ledger(self.store).change() as state:
            state["jobs"].append({"key": "PLN-08", "title": "Sub", "id": "s9", "state": "idle", "branch": "pln-08", "base": self.base,
                                  "repos": [{"name": self.store.main_repo.name, "worktree": "/x/w", "trunk": self.base}]})
        self.run_it()
        self.assertTrue(pickup.load(self.store)["jobs"][0].get("base_held"))
        snap = reader.Snapshot(self.store, {self.store.build: f"## In flight\n\n{self.tile.replace('- [x]', '- [ ]')}\n\n## Done\n"})
        pickup.tidy_merged(self.store, snap, sessions=pickup.Sessions(sessions=lambda: {}, retire=lambda sid: True),
                           now=5000, log=self.said.append)  # the person moved PLN-07 back to In flight
        job = pickup.load(self.store)["jobs"][0]
        self.assertNotIn("base_held", job)
        self.assertNotIn("land", job)  # a new landing sets it again, and that one holds its trunk
        self.assertTrue(self.has(self.base))

    def test_a_base_with_a_trunk_line_is_deleted_only_once_it_is_in_that_branch(self):
        git(self.app, "branch", "release", "dev")
        with pickup.ledger.Ledger(self.store).change() as state:
            state["jobs"][-1]["trunk"] = "release"
        self.land()  # in dev, but it lands on release
        said = self.run_it()
        self.assertTrue(self.has(self.base))
        self.assertIn(f"kept Base {self.base}: it isn't in release", said)
        self.setUp()
        git(self.app, "branch", "release", self.base)
        with pickup.ledger.Ledger(self.store).change() as state:
            state["jobs"][-1]["trunk"] = "release"
        self.run_it()
        self.assertFalse(self.has(self.base))

    def test_nothing_is_deleted_with_tidy_off(self):
        self.setUp(tidy=False)
        self.land()
        self.assertEqual(self.run_it(), [])
        self.assertTrue(self.has(self.base) and self.has(self.branch))

    def test_a_story_whose_base_is_gone_has_the_trunk_for_its_trunk(self):
        self.land()
        git(self.app, "branch", "-D", self.base)
        repo = self.store.main_repo
        self.assertEqual(pickup.story_trunk(self.store, repo, pickup.load(self.store)["jobs"][-1]), "dev")
        self.run_it()
        self.assertFalse(self.has(self.branch))  # its branch is checked against dev, where the landing is


class Landed(unittest.TestCase):
    """Whether a story's branch is already in its Base, read by git in its worktree."""

    def test_a_branch_merged_into_its_base_has_landed_and_one_not_merged_has_not(self):
        repo = Path(tempfile.mkdtemp())
        g = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=a", *a], check=True, capture_output=True)
        g("init", "-q", "-b", "main")
        g("commit", "-q", "--allow-empty", "-m", "x")
        g("branch", "demo")
        g("checkout", "-q", "-b", "story")
        (repo / "f.txt").write_text("work\n")
        g("add", "f.txt")
        g("commit", "-q", "-m", "work")
        store = stores.Store(tempfile.mkdtemp())
        job = {"key": "PLN-80", "base": "demo", "branch": "story", "repos": [{"name": "app", "worktree": str(repo), "trunk": "demo"}]}
        self.assertFalse(autopilot.landed(store, job))
        g("branch", "-f", "demo", "story")
        self.assertTrue(autopilot.landed(store, job))


class BaseBranch(unittest.TestCase):
    """An autopilot story's Base is cut from the trunk when its repo hasn't it, so nothing lands on the trunk."""

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        for args in (["init", "-q", "-b", "main"], ["-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "x"]):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        self.store = stores.Store(tempfile.mkdtemp())
        self.app = stores.Repo("app", self.repo, "main", True)

    def test_a_missing_base_is_cut_from_the_trunk(self):
        said = pickup.autopilot_base(self.store, {"key": "PLN-80", "autopilot": True, "base": "autopilot/pln-80"}, [self.app])
        self.assertTrue(stores.has_branch(self.repo, "autopilot/pln-80"))
        self.assertEqual(said, ["PLN-80 is on autopilot: cut autopilot/pln-80 from main in app"])

    def test_nothing_is_cut_for_a_story_not_on_autopilot_or_with_its_base_there(self):
        self.assertEqual(pickup.autopilot_base(self.store, {"key": "PLN-80", "base": "x"}, [self.app]), [])
        self.assertFalse(stores.has_branch(self.repo, "x"))
        self.assertEqual(pickup.autopilot_base(self.store, {"key": "PLN-80", "autopilot": True, "base": "main"}, [self.app]), [])


if __name__ == "__main__":
    unittest.main()
