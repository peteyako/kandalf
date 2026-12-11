import contextlib
import io
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from kandalf import autopilot
from kandalf import pickup
from kandalf import store as stores
from kandalf import tiles as reader
from test_pickup import Fake, in_flight


class Landing(Fake):
    """Fake sessions whose starts record the branch each story was cut from, as a real start does."""

    def __init__(self, trunk="demo", **effects):
        self.trunk = trunk
        super().__init__(**effects)

    def start(self, store, job, again=False, told=None):
        got = super().start(store, job, again, told)
        self.prompts = getattr(self, "prompts", []) + [job]
        return {**got, "repos": [{"name": "app", "worktree": f"/x/{job['key']}", "trunk": self.trunk}]}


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
