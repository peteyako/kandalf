"""parked.rebase_cut against real temp git repos: a branch is rebased onto its trunk, or left as it was."""
import contextlib
import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from unittest import mock

from kandalf import jobs as ledger
from kandalf import parked
from kandalf import pickup
from kandalf import serve
from kandalf import store as stores
from kandalf import tiles as reader


def git(path, *args, check=True):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=check)


def commit(path, name, text, message=None):
    Path(path, name).write_text(text, encoding="utf-8")
    git(path, "add", name)
    git(path, "commit", "-q", "-m", message or f"edit {name}")
    return git(path, "rev-parse", "HEAD").stdout.strip()


class ParkedCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.repo = root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.com")
        git(self.repo, "config", "commit.gpgsign", "false")
        commit(self.repo, "a.txt", "one\n", "first")
        self.wt = root / "wt"
        git(self.repo, "worktree", "add", "-q", "-b", "pln-01-x", str(self.wt), "main")

    def tip(self, path=None):
        return git(path or self.wt, "rev-parse", "HEAD").stdout.strip()

    def in_progress(self):
        return any(
            (self.wt / git(self.wt, "rev-parse", "--git-path", n).stdout.strip()).exists()
            for n in ("rebase-merge", "rebase-apply")
        )

    def hook(self, name, text):
        hooks = Path(git(self.wt, "rev-parse", "--git-common-dir").stdout.strip())
        hooks = (hooks if hooks.is_absolute() else self.wt / hooks) / "hooks"
        hooks.mkdir(exist_ok=True)
        (hooks / name).write_text(text, encoding="utf-8")
        (hooks / name).chmod(0o755)

    def cut(self, **kw):
        return parked.rebase_cut(self.wt, "pln-01-x", "main", **kw)

    def clean(self):
        self.assertEqual(git(self.wt, "status", "--porcelain").stdout, "")
        self.assertFalse(self.in_progress())


class RebaseCutTest(ParkedCase):
    def test_a_branch_on_the_trunks_tip_is_current(self):
        commit(self.wt, "b.txt", "story\n")
        out = self.cut()
        self.assertEqual(out["result"], "current")
        self.assertEqual(out["behind"], 0)
        self.assertEqual(out["tip"], self.tip())

    def test_a_branch_behind_the_trunk_is_rebased_onto_it(self):
        story = commit(self.wt, "b.txt", "story\n", "the story")
        commit(self.repo, "c.txt", "trunk\n")
        out = self.cut()
        self.assertEqual(out["result"], "rebased")
        self.assertEqual(out["behind"], 0)
        self.assertEqual(out["tip"], self.tip())
        self.assertNotEqual(out["tip"], story)
        self.assertEqual(out["trunk"], git(self.repo, "rev-parse", "main").stdout.strip())
        self.assertIn("the story", git(self.wt, "log", "--format=%s", "main..HEAD").stdout)
        self.assertEqual(git(self.wt, "merge-base", "--is-ancestor", "main", "HEAD", check=False).returncode, 0)
        self.clean()

    def test_a_conflict_is_aborted_and_the_branch_is_as_it_was(self):
        story = commit(self.wt, "a.txt", "story\n")
        commit(self.repo, "a.txt", "trunk\n")
        out = self.cut()
        self.assertEqual(out["result"], "conflicts")
        self.assertEqual(out["files"], ["a.txt"])
        self.assertEqual(out["tip"], story)
        self.assertEqual(self.tip(), story)
        self.assertEqual(out["behind"], 1)
        self.clean()

    def test_a_worktree_with_an_edited_file_is_not_rebased(self):
        commit(self.repo, "c.txt", "trunk\n")
        Path(self.wt, "a.txt").write_text("edited\n", encoding="utf-8")
        out = self.cut()
        self.assertEqual((out["result"], out["why"], out["behind"]), ("skipped", "uncommitted changes", 1))
        self.assertEqual(Path(self.wt, "a.txt").read_text(encoding="utf-8"), "edited\n")

    def test_a_worktree_with_an_untracked_file_is_not_rebased(self):
        commit(self.repo, "c.txt", "trunk\n")
        Path(self.wt, "new.txt").write_text("x\n", encoding="utf-8")
        out = self.cut()
        self.assertEqual((out["result"], out["why"], out["behind"]), ("skipped", "uncommitted changes", 1))

    def test_the_store_linked_into_the_worktree_is_not_a_change(self):
        commit(self.wt, "b.txt", "story\n")
        commit(self.repo, "c.txt", "trunk\n")
        (self.wt / "docs").mkdir()
        (self.wt / "docs" / "plans").symlink_to(self.repo)
        self.assertEqual(self.cut(link="docs/plans")["result"], "rebased")
        (self.wt / "docs" / "other.txt").write_text("x\n", encoding="utf-8")
        commit(self.repo, "d.txt", "trunk again\n")
        self.assertEqual((self.cut(link="docs/plans")["result"], self.cut(link="docs/plans")["why"]), ("skipped", "uncommitted changes"))

    def test_the_repos_own_checkout_is_never_rebased(self):
        commit(self.repo, "c.txt", "trunk\n")
        git(self.repo, "checkout", "-q", "-b", "pln-02-y", "HEAD~1")
        story = commit(self.repo, "b.txt", "story\n")
        out = parked.rebase_cut(self.repo, "pln-02-y", "main")
        self.assertEqual((out["result"], out["why"]), ("skipped", "that is the repo's own checkout"))
        self.assertEqual(self.tip(self.repo), story)

    def test_a_worktree_on_another_branch_is_not_rebased(self):
        story = commit(self.wt, "b.txt", "story\n")
        git(self.wt, "checkout", "-q", "-b", "other")
        commit(self.wt, "o.txt", "other\n")
        commit(self.repo, "c.txt", "trunk\n")
        out = self.cut()
        self.assertEqual((out["result"], out["why"]), ("skipped", "its worktree is on another branch"))
        self.assertEqual(out["tip"], story)
        self.assertEqual(out["behind"], 1)

    def test_a_worktree_that_is_gone_is_not_rebased(self):
        self.wt = self.wt.parent / "nowhere"
        out = self.cut()
        self.assertEqual((out["result"], out["why"]), ("skipped", "its worktree isn't there"))
        self.assertIsNone(out["tip"])

    def test_a_repo_without_the_trunk_branch_is_not_rebased(self):
        out = parked.rebase_cut(self.wt, "pln-01-x", "dev")
        self.assertEqual((out["result"], out["why"]), ("skipped", "the repo has no dev branch"))

    def test_a_story_whose_session_is_at_work_is_not_rebased(self):
        commit(self.repo, "c.txt", "trunk\n")
        before = self.tip()
        out = self.cut(busy=True)
        self.assertEqual((out["result"], out["why"], out["behind"]), ("skipped", "its session is at work", 1))
        self.assertEqual(self.tip(), before)

    def test_a_rebase_someone_else_left_half_way_is_not_touched(self):
        commit(self.wt, "a.txt", "story\n")
        commit(self.repo, "a.txt", "trunk\n")
        git(self.wt, "rebase", "main", check=False)
        self.assertTrue(self.in_progress())
        out = self.cut()
        self.assertEqual(out["result"], "skipped")
        self.assertEqual(out["why"], "a rebase or merge is already under way there")
        self.assertTrue(self.in_progress())

    def test_a_rebase_a_hook_refuses_leaves_the_branch_as_it_was(self):
        story = commit(self.wt, "b.txt", "story\n")
        commit(self.repo, "c.txt", "trunk\n")
        self.hook("pre-rebase", "#!/bin/sh\nexit 1\n")
        out = self.cut()
        self.assertEqual(out["result"], "failed")
        self.assertTrue(out["why"])
        self.assertEqual(self.tip(), story)
        self.clean()

    def test_a_commit_already_in_the_trunk_is_dropped_by_the_rebase(self):
        story = commit(self.wt, "b.txt", "story\n")
        git(self.repo, "cherry-pick", story)
        commit(self.repo, "c.txt", "trunk\n")
        out = self.cut()
        self.assertEqual(out["result"], "rebased")
        self.assertEqual(git(self.wt, "rev-list", "--count", "main..HEAD").stdout.strip(), "0")
        self.clean()

    def test_started_is_told_the_tip_before_the_rebase_runs(self):
        story = commit(self.wt, "b.txt", "story\n")
        commit(self.repo, "c.txt", "trunk\n")
        told = []
        self.cut(started=lambda tip: told.append((tip, self.tip())))
        self.assertEqual(told, [(story, story)])

    def patch_git(self, wrap):
        real = parked._git
        parked._git = lambda path, *a, **kw: wrap(real, path, *a, **kw)
        self.addCleanup(setattr, parked, "_git", real)

    def test_a_reason_from_started_skips_the_rebase(self):
        story = commit(self.wt, "b.txt", "story\n")
        commit(self.repo, "c.txt", "trunk\n")
        out = self.cut(started=lambda tip: "its session is at work")
        self.assertEqual((out["result"], out["why"], out["behind"]), ("skipped", "its session is at work", 1))
        self.assertEqual(self.tip(), story)

    def test_a_rebase_someone_started_on_another_branch_after_the_check_is_not_aborted(self):
        commit(self.wt, "b.txt", "story\n")
        commit(self.repo, "a.txt", "trunk\n")

        def theirs(tip):
            git(self.wt, "checkout", "-q", "-b", "mine")
            commit(self.wt, "a.txt", "mine\n")
            git(self.wt, "rebase", "main", check=False)  # it conflicts, and is left under way
            return None

        out = self.cut(started=theirs)
        self.addCleanup(lambda: git(self.wt, "rebase", "--abort", check=False))
        self.assertEqual(out["result"], "failed")
        self.assertFalse(out["stuck"])
        self.assertTrue(self.in_progress())
        head = Path(self.wt, git(self.wt, "rev-parse", "--git-path", "rebase-merge").stdout.strip(), "head-name")
        self.assertEqual(head.read_text(encoding="utf-8").strip(), "refs/heads/mine")

    def test_a_rebase_that_takes_too_long_is_aborted(self):
        story = commit(self.wt, "a.txt", "story\n")
        commit(self.repo, "a.txt", "trunk\n")

        def wrap(real, path, *args, **kw):
            done = real(path, *args, **{**kw, "timeout": None})
            if "rebase" in args and "--abort" not in args:
                raise subprocess.TimeoutExpired(["git", *args], 0.01)
            return done

        self.patch_git(wrap)
        out = self.cut(timeout=0.01)
        self.assertEqual((out["result"], out["why"]), ("conflicts", "it took too long"))
        self.assertEqual(self.tip(), story)
        self.clean()

    def test_output_that_is_not_utf8_does_not_leave_a_rebase_under_way(self):
        story = commit(self.wt, "a.txt", "story\n")
        commit(self.repo, "a.txt", "trunk\n")
        self.hook("post-checkout", "#!/bin/sh\nprintf '\\377\\n' >&2\n")
        out = self.cut()
        self.assertEqual(out["result"], "conflicts")
        self.assertEqual(self.tip(), story)
        self.clean()

    def test_an_error_out_of_the_rebase_still_aborts_it(self):
        story = commit(self.wt, "a.txt", "story\n")
        commit(self.repo, "a.txt", "trunk\n")

        def wrap(real, path, *args, **kw):
            done = real(path, *args, **kw)
            if "rebase" in args and "--abort" not in args:
                raise KeyboardInterrupt
            return done

        self.patch_git(wrap)
        with self.assertRaises(KeyboardInterrupt):
            self.cut()
        self.assertEqual(self.tip(), story)
        self.clean()

    def test_a_rebase_that_cannot_be_aborted_says_so(self):
        commit(self.wt, "a.txt", "story\n")
        commit(self.repo, "a.txt", "trunk\n")

        def wrap(real, path, *args, **kw):
            if args[:2] == ("rebase", "--abort"):
                return subprocess.CompletedProcess(args, 1, "", "no")
            return real(path, *args, **kw)

        self.patch_git(wrap)
        out = self.cut()
        self.assertIn("the rebase could not be aborted", out["why"])
        self.addCleanup(lambda: subprocess.run(["git", "-C", str(self.wt), "rebase", "--abort"], capture_output=True))

    def test_a_branch_that_moved_is_named_with_both_commits(self):
        story = commit(self.wt, "a.txt", "story\n")
        trunk = commit(self.repo, "a.txt", "trunk\n")

        def wrap(real, path, *args, **kw):
            done = real(path, *args, **kw)
            if args[:2] == ("rebase", "--abort"):
                git(self.wt, "update-ref", "refs/heads/pln-01-x", trunk)
            return done

        self.patch_git(wrap)
        out = self.cut()
        self.assertIn(f"moved from {story} to {trunk}", out["why"])

    def test_a_branch_stacked_on_the_story_is_not_moved_whatever_the_persons_config(self):
        git(self.repo, "config", "rebase.updateRefs", "true")
        first = commit(self.wt, "b.txt", "story\n", "the story")
        git(self.wt, "branch", "stacked")
        commit(self.wt, "d.txt", "more\n", "more story")
        commit(self.repo, "c.txt", "trunk\n")
        self.assertEqual(self.cut()["result"], "rebased")
        self.assertEqual(git(self.wt, "rev-parse", "stacked").stdout.strip(), first)

    def test_a_tag_named_like_the_trunk_is_not_a_trunk_branch(self):
        git(self.repo, "tag", "release")
        out = parked.rebase_cut(self.wt, "pln-01-x", "release")
        self.assertEqual((out["result"], out["why"]), ("skipped", "the repo has no release branch"))

    def test_a_tag_and_a_branch_named_like_the_trunk_rebase_onto_the_branch(self):
        git(self.repo, "tag", "main")
        trunk = commit(self.repo, "c.txt", "trunk\n")
        commit(self.wt, "b.txt", "story\n")
        self.assertEqual(self.cut()["result"], "rebased")
        self.assertEqual(git(self.wt, "rev-parse", "HEAD~1").stdout.strip(), trunk)

    def test_a_git_that_does_not_answer_is_a_timeout(self):
        commit(self.repo, "c.txt", "trunk\n")

        def wrap(real, path, *args, **kw):
            if args[:1] == ("merge-base",):
                raise subprocess.TimeoutExpired(["git", *args], 0.01)
            return real(path, *args, **kw)

        self.patch_git(wrap)
        out = self.cut()
        self.assertEqual((out["result"], out["why"]), ("failed", "it took too long"))

    def test_a_branch_whose_commit_cannot_be_read_is_not_rebased(self):
        commit(self.repo, "c.txt", "trunk\n")

        def wrap(real, path, *args, **kw):
            if args[:1] == ("rev-parse",) and any("refs/heads/pln-01-x" in a for a in args):
                return subprocess.CompletedProcess(args, 1, "", "")
            return real(path, *args, **kw)

        self.patch_git(wrap)
        out = self.cut()
        self.assertEqual((out["result"], out["why"]), ("failed", "the branch's commit couldn't be read"))

    def spawn_hook(self, name, seconds, detached):
        """A hook that starts a child (in its own session when detached) holding stderr, notes its pid, and waits.
        One in git's process group is a shell script, quick to start whatever the runner."""
        pidfile = self.wt.parent / "child-pid"
        if detached:
            self.hook(name, "#!/usr/bin/env python3\nimport subprocess, time\n"
                      f"c = subprocess.Popen(['sleep', '{seconds}'], start_new_session=True)\n"
                      f"open({str(pidfile)!r}, 'w').write(str(c.pid))\ntime.sleep(30)\n")
        else:
            self.hook(name, f"#!/bin/sh\nsleep {seconds} &\necho $! > '{pidfile}'\nsleep 30\n")
        return pidfile

    def child_pid(self, pidfile):
        """The pid the hook noted, or the test is skipped when the hook was stopped before it noted one."""
        text = pidfile.read_text().strip() if pidfile.exists() else ""
        if not text.isdigit():
            self.skipTest("the hook was stopped before it started its child: this runner is too slow for the timeout")
        return int(text)

    def gone(self, pid):
        for _ in range(40):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.05)
        return False

    def test_a_timeout_kills_what_the_rebase_started(self):
        commit(self.wt, "a.txt", "story\n")
        commit(self.repo, "a.txt", "trunk\n")
        pidfile = self.spawn_hook("pre-rebase", 20, False)
        out = self.cut(timeout=1)
        self.assertEqual((out["result"], out["why"]), ("failed", "it took too long"))
        pid = self.child_pid(pidfile)
        self.addCleanup(lambda: self.gone(pid) or os.kill(pid, 9))
        self.assertTrue(self.gone(pid))

    def test_a_timeout_does_not_wait_for_a_child_that_left_the_process_group(self):
        commit(self.wt, "a.txt", "story\n")
        commit(self.repo, "a.txt", "trunk\n")
        pidfile = self.spawn_hook("pre-rebase", 6, True)
        self.addCleanup(lambda: pidfile.exists() and subprocess.run(["kill", "-9", pidfile.read_text()], capture_output=True))
        began = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            parked._git(self.wt, "rebase", "main", timeout=1)
        self.assertLess(time.monotonic() - began, 4)
        git(self.wt, "rebase", "--abort", check=False)

    def test_a_timeout_leaves_no_rebase_under_way(self):
        story = commit(self.wt, "b.txt", "story\n")
        commit(self.repo, "c.txt", "trunk\n")
        self.hook("post-checkout", "#!/bin/sh\nsleep 20\n")
        out = self.cut(timeout=1)
        self.assertEqual(out["why"], "it took too long")
        self.assertEqual(self.tip(), story)
        self.clean()

    def test_a_git_stopped_for_taking_too_long_leaves_no_lock_behind(self):
        # git commit -a holds the index's lock while its pre-commit hook runs: told to stop first, git lets it go
        Path(self.wt, "a.txt").write_text("edited\n", encoding="utf-8")
        self.hook("pre-commit", "#!/bin/sh\nsleep 20\n")
        with self.assertRaises(subprocess.TimeoutExpired):
            parked._git(self.wt, "commit", "-q", "-a", "-m", "edit", timeout=1)
        gitdir = Path(git(self.wt, "rev-parse", "--absolute-git-dir").stdout.strip())
        self.assertFalse((gitdir / "index.lock").exists())


class AbortTest(ParkedCase):
    def test_abort_with_no_rebase_under_way_is_true(self):
        self.assertTrue(parked.abort(self.wt))

    def test_abort_ends_a_rebase_under_way(self):
        commit(self.wt, "a.txt", "story\n")
        commit(self.repo, "a.txt", "trunk\n")
        git(self.wt, "rebase", "main", check=False)
        self.assertTrue(parked.abort(self.wt))
        self.assertFalse(self.in_progress())


SESSION = "  Claude session `ab12cd34`: `claude attach ab12cd34`. Branch `{branch}`, {where}.\n"


class LookCase(unittest.TestCase):
    """parked.look over a temp store whose Parked column holds stories with worktrees in real repos."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name).resolve()
        self.app = self.repo("app")
        self.plans = self.top / "plans"
        self.plans.mkdir()
        self.config = {"app": "../app", "trunk": "main"}
        self.said = []
        self.fixed = 0

    def repo(self, name):
        path = self.top / name
        path.mkdir()
        git(path, "init", "-q", "-b", "main")
        git(path, "config", "user.name", "Test")
        git(path, "config", "user.email", "test@example.com")
        git(path, "config", "commit.gpgsign", "false")
        commit(path, "a.txt", "one\n", "first")
        return path

    def cut(self, repo, folder, branch, base=None):
        """A worktree of repo beside it on a new branch cut from base (main)."""
        git(repo, "worktree", "add", "-q", "-b", branch, str(self.top / folder), base or "main")
        return self.top / folder

    def store(self):
        (self.plans / "board.json").write_text(json.dumps(self.config), encoding="utf-8")
        return stores.Store(self.plans)

    def snap(self, store, *tiles):
        text = "## Parked\n\n" + "".join(tiles) + "\n## Done\n\n"
        return reader.Snapshot(store, {store.build: text})

    def tile(self, key, session, extra=""):
        return f"- [ ] {key} **Story {key}.**\n{extra}{session}"

    def look(self, store, snap, **kw):
        return parked.look(store, snap, log=self.said.append, **kw)

    def state(self, store):
        return ledger.Ledger(store).read()


def parked_one(case, trunk_moves=True):
    """A store with one parked story (PLN-01, branch pln-01-x, worktree wt) one commit ahead of main, main moved on."""
    wt = case.cut(case.app, "wt", "pln-01-x")
    commit(wt, "b.txt", "story\n", "the story")
    if trunk_moves:
        commit(case.app, "c.txt", "trunk\n")
    store = case.store()
    snap = case.snap(store, case.tile("PLN-01", SESSION.format(branch="pln-01-x", where="worktree `wt`")))
    return wt, store, snap


class LookTest(LookCase):
    def test_a_look_rebases_a_parked_story_behind_its_trunk(self):
        wt, store, snap = parked_one(self)
        out = self.look(store, snap)
        got = out["PLN-01"]["app"]
        self.assertEqual((got["result"], got["behind"]), ("rebased", 0))
        self.assertIsNotNone(got["rebased"])
        self.assertEqual(got["tip"], git(wt, "rev-parse", "HEAD").stdout.strip())
        self.assertEqual(self.state(store)["parked"], out)
        self.assertEqual(self.state(store)["rebasing"], {})
        self.assertEqual(self.said, ["PLN-01 rebased onto main"])

    def test_a_look_that_rebases_marks_the_storys_job_and_one_that_does_not_leaves_it(self):
        wt, store, snap = parked_one(self)
        with ledger.Ledger(store).change() as state:
            state["jobs"].append({"key": "PLN-01", "state": "paused", "parked": True})
        self.look(store, snap)
        mark = self.state(store)["jobs"][0]["rebased"]
        self.assertEqual(mark, self.state(store)["parked"]["PLN-01"]["app"]["rebased"])
        self.look(store, snap, force=True)  # current now: nothing rebased
        self.assertEqual(self.state(store)["jobs"][0]["rebased"], mark)

    def test_a_look_does_nothing_when_neither_branch_moved(self):
        wt, store, snap = parked_one(self)
        self.look(store, snap)
        with mock.patch.object(parked, "rebase_cut", wraps=parked.rebase_cut) as spy:
            self.look(store, snap)
        self.assertEqual(spy.call_count, 0)

    def test_a_conflict_is_not_tried_again_until_the_trunk_or_the_branch_moves(self):
        wt = self.cut(self.app, "wt", "pln-01-x")
        commit(wt, "a.txt", "story\n")
        commit(self.app, "a.txt", "trunk\n")
        store = self.store()
        snap = self.snap(store, self.tile("PLN-01", SESSION.format(branch="pln-01-x", where="worktree `wt`")))
        out = self.look(store, snap)
        self.assertEqual((out["PLN-01"]["app"]["result"], out["PLN-01"]["app"]["files"]), ("conflicts", ["a.txt"]))
        self.assertEqual(self.said, ["PLN-01 conflicts with main: a.txt"])
        with mock.patch.object(parked, "rebase_cut", wraps=parked.rebase_cut) as spy:
            self.look(store, snap)
            self.assertEqual(spy.call_count, 0)
            commit(self.app, "d.txt", "more\n")
            self.look(store, snap)
            self.assertEqual(spy.call_count, 1)
        self.assertEqual(self.said, ["PLN-01 conflicts with main: a.txt"])  # said once

    def test_a_forced_look_tries_a_remembered_conflict_again(self):
        wt = self.cut(self.app, "wt", "pln-01-x")
        commit(wt, "a.txt", "story\n")
        commit(self.app, "a.txt", "trunk\n")
        store = self.store()
        snap = self.snap(store, self.tile("PLN-01", SESSION.format(branch="pln-01-x", where="worktree `wt`")))
        self.look(store, snap)
        with mock.patch.object(parked, "rebase_cut", wraps=parked.rebase_cut) as spy:
            self.look(store, snap, force=["PLN-02"])
            self.assertEqual(spy.call_count, 0)
            self.look(store, snap, force=["PLN-01"])
            self.assertEqual(spy.call_count, 1)
            self.look(store, snap, force=True)
            self.assertEqual(spy.call_count, 2)

    def test_a_skipped_story_is_tried_again_at_the_next_look(self):
        wt, store, snap = parked_one(self)
        Path(wt, "dirty.txt").write_text("x", encoding="utf-8")
        out = self.look(store, snap)
        self.assertEqual((out["PLN-01"]["app"]["result"], out["PLN-01"]["app"]["why"]), ("skipped", "uncommitted changes"))
        self.assertEqual(self.said, ["PLN-01 not rebased: uncommitted changes"])
        self.look(store, snap)
        self.assertEqual(len(self.said), 1)  # said once while it stays the same
        Path(wt, "dirty.txt").unlink()
        self.assertEqual(self.look(store, snap)["PLN-01"]["app"]["result"], "rebased")

    def test_one_storys_conflict_does_not_stop_the_next_storys_rebase(self):
        one = self.cut(self.app, "wt1", "pln-01-x")
        commit(one, "a.txt", "story\n")
        two = self.cut(self.app, "wt2", "pln-02-x")
        commit(two, "b.txt", "story\n")
        commit(self.app, "a.txt", "trunk\n")
        store = self.store()
        snap = self.snap(
            store,
            self.tile("PLN-01", SESSION.format(branch="pln-01-x", where="worktree `wt1`")),
            self.tile("PLN-02", SESSION.format(branch="pln-02-x", where="worktree `wt2`")),
        )
        out = self.look(store, snap)
        self.assertEqual((out["PLN-01"]["app"]["result"], out["PLN-02"]["app"]["result"]), ("conflicts", "rebased"))

    def test_an_exception_from_one_cut_is_recorded_as_failed_and_the_next_story_goes_on(self):
        wt1 = self.cut(self.app, "wt1", "pln-01-x")
        commit(wt1, "b.txt", "story\n")
        wt2 = self.cut(self.app, "wt2", "pln-02-x")
        commit(wt2, "c.txt", "story\n")
        commit(self.app, "d.txt", "trunk\n")
        store = self.store()
        snap = self.snap(
            store,
            self.tile("PLN-01", SESSION.format(branch="pln-01-x", where="worktree `wt1`")),
            self.tile("PLN-02", SESSION.format(branch="pln-02-x", where="worktree `wt2`")),
        )
        real = parked.rebase_cut

        def flaky(worktree, *a, **kw):
            if Path(worktree).name == "wt1":
                raise RuntimeError("boom")
            return real(worktree, *a, **kw)

        with mock.patch.object(parked, "rebase_cut", flaky):
            out = self.look(store, snap)
        self.assertEqual((out["PLN-01"]["app"]["result"], out["PLN-01"]["app"]["why"]), ("failed", "boom"))
        self.assertEqual(out["PLN-02"]["app"]["result"], "rebased")
        self.assertEqual(self.said, ["PLN-01 not rebased: boom", "PLN-02 rebased onto main"])

    def test_a_story_in_two_repos_is_rebased_in_each(self):
        api = self.repo("api")
        self.config["repos"] = {"api": "../api"}
        a = self.cut(self.app, "wt-app", "pln-01-x")
        commit(a, "a.txt", "story\n")
        commit(self.app, "a.txt", "trunk\n")
        b = self.cut(api, "wt-api", "pln-01-x")
        commit(b, "b.txt", "story\n")
        commit(api, "c.txt", "trunk\n")
        store = self.store()
        snap = self.snap(store, self.tile("PLN-01", SESSION.format(branch="pln-01-x", where="worktrees app `wt-app`, api `wt-api`")))
        got = self.look(store, snap)["PLN-01"]
        self.assertEqual((got["app"]["result"], got["api"]["result"]), ("conflicts", "rebased"))

    def test_a_story_with_a_base_line_is_rebased_onto_that_branch(self):
        git(self.app, "branch", "dev")
        wt = self.cut(self.app, "wt", "pln-01-x", base="dev")
        commit(wt, "b.txt", "story\n")
        commit(self.app, "c.txt", "main moves\n")
        git(self.app, "checkout", "-q", "dev")
        commit(self.app, "d.txt", "dev moves\n")
        git(self.app, "checkout", "-q", "main")
        store = self.store()
        snap = self.snap(store, self.tile("PLN-01", SESSION.format(branch="pln-01-x", where="worktree `wt`"), "  Base: dev\n"))
        got = self.look(store, snap)["PLN-01"]["app"]
        self.assertEqual(got["result"], "rebased")
        self.assertEqual(got["trunk"], git(self.app, "rev-parse", "dev").stdout.strip())
        self.assertEqual(git(wt, "merge-base", "--is-ancestor", "dev", "HEAD", check=False).returncode, 0)
        self.assertEqual(self.said, ["PLN-01 rebased onto dev"])

    def test_a_look_does_not_count_the_store_linked_into_the_worktree_as_a_change(self):
        wt, store, snap = parked_one(self)
        (wt / "docs").mkdir()
        (wt / "docs" / store.link).symlink_to(self.plans)
        self.assertEqual(self.look(store, snap)["PLN-01"]["app"]["result"], "rebased")

    def test_a_story_no_longer_parked_is_forgotten(self):
        wt, store, snap = parked_one(self)
        self.look(store, snap)
        self.assertIn("PLN-01", self.state(store)["parked"])
        self.assertEqual(self.look(store, self.snap(store)), {})
        self.assertEqual(self.state(store)["parked"], {})

    def test_a_parked_tile_with_no_session_line_is_left_alone(self):
        wt, store, snap = parked_one(self)
        bare = self.snap(store, "- [ ] PLN-01 **Story.**\n")
        self.assertEqual(parked.stories(store, bare), [])
        before = git(wt, "rev-parse", "HEAD").stdout
        self.assertEqual(self.look(store, bare), {})
        self.assertEqual(git(wt, "rev-parse", "HEAD").stdout, before)

    def test_a_cut_whose_repo_board_json_no_longer_has_is_left_out(self):
        wt, store, snap = parked_one(self)
        gone = self.snap(store, self.tile("PLN-01", SESSION.format(branch="pln-01-x", where="worktrees app `wt`, old `wt-old`")))
        cuts = parked.stories(store, gone)[0]["cuts"]
        self.assertEqual([c["name"] for c in cuts], ["app"])
        self.assertEqual((cuts[0]["branch"], cuts[0]["trunk"], cuts[0]["worktree"]), ("pln-01-x", "main", self.top / "wt"))

    def test_a_story_is_busy_while_its_session_is_at_work(self):
        wt, store, snap = parked_one(self)
        with ledger.Ledger(store).change() as st:
            st["jobs"].append({"key": "PLN-01", "state": "started"})
        self.assertTrue(parked.stories(store, snap)[0]["busy"])
        out = self.look(store, snap)
        self.assertEqual((out["PLN-01"]["app"]["result"], out["PLN-01"]["app"]["why"]), ("skipped", "its session is at work"))
        with ledger.Ledger(store).change() as st:
            st["jobs"][0]["state"] = "idle"
        self.assertFalse(parked.stories(store, snap)[0]["busy"])

    def test_rebased_is_kept_once_the_branch_is_current_again(self):
        wt, store, snap = parked_one(self)
        first = self.look(store, snap)["PLN-01"]["app"]["rebased"]
        git(self.app, "merge", "-q", "--ff-only", "pln-01-x")  # the story lands: its branch is the trunk
        again = self.look(store, snap)["PLN-01"]["app"]
        self.assertEqual((again["result"], again["rebased"]), ("current", first))

    def test_a_rebase_the_server_left_half_way_is_aborted_at_the_start(self):
        wt = self.cut(self.app, "wt", "pln-01-x")
        before = commit(wt, "a.txt", "story\n")
        commit(self.app, "a.txt", "trunk\n")
        git(wt, "rebase", "main", check=False)
        self.assertTrue(any((wt / git(wt, "rev-parse", "--git-path", n).stdout.strip()).exists() for n in ("rebase-merge", "rebase-apply")))
        store = self.store()
        with ledger.Ledger(store).change() as st:
            st["rebasing"]["PLN-01/app"] = {"worktree": str(wt), "branch": "pln-01-x", "tip": before, "at": time.time()}
        said = parked.recover(store, log=self.said.append)
        self.assertEqual(len(said), 1)
        self.assertEqual(git(wt, "rev-parse", "HEAD").stdout.strip(), before)
        self.assertEqual(git(wt, "status", "--porcelain").stdout, "")
        self.assertFalse(any((wt / git(wt, "rev-parse", "--git-path", n).stdout.strip()).exists() for n in ("rebase-merge", "rebase-apply")))
        self.assertEqual(self.state(store)["rebasing"], {})

    def half_way(self):
        """A worktree with a conflicting rebase of its branch left under way, as the server would leave it."""
        wt = self.cut(self.app, "wt", "pln-01-x")
        before = commit(wt, "a.txt", "story\n")
        commit(self.app, "a.txt", "trunk\n")
        git(wt, "rebase", "main", check=False)
        return wt, before

    def under_way(self, wt):
        return any((wt / git(wt, "rev-parse", "--git-path", n).stdout.strip()).exists() for n in ("rebase-merge", "rebase-apply"))

    def remember(self, store, wt, tip, branch="pln-01-x", at=None):
        with ledger.Ledger(store).change() as st:
            st["rebasing"]["PLN-01/app"] = {"worktree": str(wt), "branch": branch, "tip": tip, "at": time.time() if at is None else at}

    def test_the_same_rebase_started_again_by_hand_long_after_the_record_is_left_alone(self):
        wt, before = self.half_way()
        git(wt, "rebase", "--abort")
        git(wt, "rebase", "main", check=False)  # a person's own, from the same branch and tip
        self.assertTrue(self.under_way(wt))
        store = self.store()
        self.remember(store, wt, before, at=time.time() - 1000)
        parked.recover(store, log=self.said.append)
        self.assertTrue(self.under_way(wt))
        self.assertEqual(self.state(store)["rebasing"], {})

    def test_an_exception_after_the_rebase_started_keeps_its_entry(self):
        wt, store, snap = parked_one(self)

        def raises(worktree, branch, trunk, *, started=None, **kw):
            started("0" * 40)
            raise RuntimeError("boom")

        with mock.patch.object(parked, "rebase_cut", raises):
            self.look(store, snap)
        self.assertIn("PLN-01/app", self.state(store)["rebasing"])

    def test_a_rebase_that_could_not_be_aborted_is_aborted_at_the_next_look(self):
        wt, before = self.half_way()
        store = self.store()
        snap = self.snap(store)
        self.remember(store, wt, before)
        with mock.patch.object(parked, "abort", return_value=False):
            self.look(store, snap)
            self.look(store, snap)
        self.assertIn("PLN-01/app", self.state(store)["rebasing"])
        self.assertTrue(self.under_way(wt))
        self.assertEqual(self.said, ["PLN-01/app has a rebase that could not be aborted"])  # said once
        self.look(store, snap)
        self.assertEqual(self.state(store)["rebasing"], {})
        self.assertFalse(self.under_way(wt))
        self.assertEqual(git(wt, "rev-parse", "HEAD").stdout.strip(), before)

    def test_a_rebase_flagged_stuck_keeps_its_entry_until_it_is_aborted(self):
        wt, store, snap = parked_one(self)
        stuck = {"result": "failed", "why": "x", "files": [], "behind": 1, "trunk": "t", "tip": "u", "stuck": True}

        def stuck_cut(worktree, branch, trunk, *, started=None, **kw):
            started("0" * 40)
            return stuck

        with mock.patch.object(parked, "rebase_cut", stuck_cut):
            self.look(store, snap)
        self.assertEqual(self.state(store)["rebasing"]["PLN-01/app"]["branch"], "pln-01-x")

    def test_a_rebase_a_person_started_is_not_aborted_by_a_stale_entry(self):
        wt, before = self.half_way()
        store = self.store()
        self.remember(store, wt, "0" * 40)  # the entry is for another rebase than the one under way
        with mock.patch.object(parked, "abort") as ab:
            parked.recover(store, log=self.said.append)
            self.assertEqual(ab.call_count, 0)
        self.assertTrue(self.under_way(wt))
        self.assertEqual(self.state(store)["rebasing"], {})

    def test_an_entry_with_no_rebase_under_way_is_dropped_without_an_abort(self):
        wt = self.cut(self.app, "wt", "pln-01-x")
        store = self.store()
        self.remember(store, wt, "0" * 40)
        with mock.patch.object(parked, "abort") as ab:
            self.assertEqual(parked.recover(store, log=self.said.append), [])
            self.assertEqual(ab.call_count, 0)
        self.assertEqual(self.state(store)["rebasing"], {})

    def test_an_exception_before_the_rebase_starts_leaves_a_rebase_under_way_alone(self):
        wt, before = self.half_way()
        store = self.store()
        snap = self.snap(store, self.tile("PLN-01", SESSION.format(branch="pln-01-x", where="worktree `wt`")))
        with mock.patch.object(parked, "rebase_cut", side_effect=RuntimeError("boom")):
            out = self.look(store, snap)
        self.assertEqual(out["PLN-01"]["app"]["result"], "failed")
        self.assertTrue(self.under_way(wt))

    def test_a_second_look_waits_for_the_first(self):
        wt, store, snap = parked_one(self)
        inside, release, order = threading.Event(), threading.Event(), []
        real = parked.rebase_cut

        def slow(*a, **kw):
            order.append("first in")
            inside.set()
            release.wait(5)
            order.append("first out")
            return real(*a, **kw)

        def second():
            self.look(store, snap)
            order.append("second done")

        with mock.patch.object(parked, "rebase_cut", slow):
            first = threading.Thread(target=self.look, args=(store, snap))
            first.start()
            self.assertTrue(inside.wait(5))
            other = threading.Thread(target=second)
            other.start()
            other.join(0.3)
            self.assertTrue(other.is_alive())  # it waits
            release.set()
            first.join(10)
            other.join(10)
        self.assertEqual(order, ["first in", "first out", "second done"])

    def test_force_given_as_one_key_does_not_match_part_of_another(self):
        wt = self.cut(self.app, "wt", "pln-01-x")
        commit(wt, "a.txt", "story\n")
        commit(self.app, "a.txt", "trunk\n")
        store = self.store()
        snap = self.snap(store, self.tile("PLN-01", SESSION.format(branch="pln-01-x", where="worktree `wt`")))
        self.look(store, snap)
        with mock.patch.object(parked, "rebase_cut", wraps=parked.rebase_cut) as spy:
            self.look(store, snap, force="PLN-0")
            self.assertEqual(spy.call_count, 0)
            self.look(store, snap, force="PLN-01")
            self.assertEqual(spy.call_count, 1)

    def parked_job(self, store, **extra):
        with ledger.Ledger(store).change() as st:
            st["jobs"][:] = [{"key": "PLN-01", "title": "Story PLN-01", "state": "paused", "parked": True, "id": "s1",
                              "session": "s1-full", "branch": "pln-01-x", "worktree": str(self.top / "wt"), **extra}]

    def test_a_story_whose_session_started_after_the_look_began_is_not_rebased(self):
        wt, store, snap = parked_one(self)
        before = git(wt, "rev-parse", "HEAD").stdout.strip()
        real = parked.stories
        changes = [{"state": "started"}, {"state": "idle", "pausing": True}, {"state": "idle", "closing": True},
                   {"tidy": True}, {"parked": False}, {"state": "waiting", "parked": False}]
        for change in changes:
            with self.subTest(change=change):
                self.parked_job(store)

                def then_a_session_starts(store_, snap_):
                    found = real(store_, snap_)  # the look has read the story as not at work
                    with ledger.Ledger(store_).change() as st:
                        st["jobs"][0].update(change)
                    return found

                with mock.patch.object(parked, "stories", then_a_session_starts):
                    out = self.look(store, snap, force=True)
                got = out["PLN-01"]["app"]
                self.assertEqual((got["result"], got["why"]), ("skipped", "its session is at work"))
                self.assertEqual(git(wt, "rev-parse", "HEAD").stdout.strip(), before)
                self.assertEqual(self.state(store)["rebasing"], {})
        self.parked_job(store)
        self.assertEqual(self.look(store, snap, force=True)["PLN-01"]["app"]["result"], "rebased")

    def test_a_reply_while_the_branch_is_being_rebased_is_refused_and_goes_through_after(self):
        from test_pickup import Fake
        wt, store, snap = parked_one(self)
        self.parked_job(store)
        inside, release = threading.Event(), threading.Event()
        real = parked._git

        def held(path, *args, **kw):
            if "rebase" in args and "--abort" not in args:  # the entry is written: the rebase is about to run
                inside.set()
                release.wait(10)
            return real(path, *args, **kw)

        fake = Fake()
        with mock.patch.object(parked, "_git", held), contextlib.redirect_stdout(io.StringIO()):
            look = threading.Thread(target=self.look, args=(store, snap))
            look.start()
            try:
                self.assertTrue(inside.wait(10))
                self.assertIn("PLN-01/app", self.state(store)["rebasing"])
                self.assertEqual(pickup.reply(store, "PLN-01", "merge it", sessions=fake),
                                 "PLN-01's branch is being rebased: try again in a moment")
                self.assertEqual(fake.started, [])
            finally:
                release.set()
                look.join(10)
            self.assertEqual(self.state(store)["parked"]["PLN-01"]["app"]["result"], "rebased")
            self.assertIsNone(pickup.reply(store, "PLN-01", "merge it", sessions=fake))
        self.assertEqual(fake.started, ["PLN-01*"])

    def test_a_rebase_left_by_a_stopped_server_holds_replies_until_recover_clears_it(self):
        from test_pickup import Fake
        wt, store, snap = parked_one(self)
        self.parked_job(store)
        self.remember(store, wt, git(wt, "rev-parse", "HEAD").stdout.strip())
        fake = Fake()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pickup.reply(store, "PLN-01", "carry on", sessions=fake), "PLN-01's branch is being rebased: try again in a moment")
            parked.recover(store, log=self.said.append)
            self.assertEqual(self.state(store)["rebasing"], {})
            self.assertIsNone(pickup.reply(store, "PLN-01", "carry on", sessions=fake))
        self.assertEqual(fake.started, ["PLN-01*"])

    def test_a_claim_left_by_a_rebase_that_could_not_be_aborted_is_settled_with_nothing_parked(self):
        from test_pickup import Fake
        wt, store, snap = parked_one(self)
        self.remember(store, wt, git(wt, "rev-parse", "HEAD").stdout.strip())  # the claim of a rebase git could not abort
        with ledger.Ledger(store).change() as st:
            st["jobs"][:] = [{"key": "PLN-01", "title": "Story PLN-01", "state": "waiting", "id": "s1", "session": "s1-full",
                              "branch": "pln-01-x", "worktree": str(wt), "at": 0}]
        # the person ended that rebase by hand, and dragged the tile back to In flight
        (self.plans / store.build).write_text("## In flight\n\n- [ ] PLN-01 **Story PLN-01.**\n\n## Done\n\n", encoding="utf-8")
        fake, ctx = Fake(), {"p_recovered": True, "p_last": time.time()}  # a server running for a while, its look not due
        flying = lambda: reader.Snapshot.read(store).in_flight()
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(pickup, "why_off", return_value=None):
            pickup.tick(store, flying(), sessions=fake)
            self.assertEqual(fake.started, [])
            serve.watch_parked_turn(store, ctx)
            self.assertEqual((self.state(store)["rebasing"], ctx.get("p_thread")), ({}, None))
            pickup.tick(store, flying(), sessions=fake)
        self.assertEqual(fake.started, ["PLN-01"])

    def test_a_look_writes_nothing_to_the_store(self):
        wt, store, snap = parked_one(self)
        (self.plans / "build.md").write_text("## Parked\n\n- [ ] PLN-01 **Story.**\n", encoding="utf-8")
        git(self.plans, "init", "-q", "-b", "main")
        git(self.plans, "config", "user.name", "Test")
        git(self.plans, "config", "user.email", "test@example.com")
        git(self.plans, "add", "-A")
        git(self.plans, "commit", "-q", "-m", "board")
        build = (self.plans / "build.md").read_bytes()
        store = stores.Store(self.plans)
        self.look(store, self.snap(store, self.tile("PLN-01", SESSION.format(branch="pln-01-x", where="worktree `wt`"))))
        self.assertEqual((self.plans / "build.md").read_bytes(), build)
        self.assertEqual(git(self.plans, "status", "--porcelain").stdout, "")


class TurnTest(LookCase):
    """serve.watch_parked_turn, with parked.look and parked.recover patched out."""

    def setUp(self):
        super().setUp()
        serve.PARKED_ASKED.clear()
        serve.take_parked_force()
        self.addCleanup(serve.PARKED_ASKED.clear)
        self.addCleanup(serve.take_parked_force)
        self.ctx = {}
        self.store_ = self.store()
        (self.plans / self.store_.build).write_text("## In flight\n\n## Parked\n\n- [ ] PLN-01 **One.**\n\n## Done\n\n", encoding="utf-8")
        self.looks = []
        self.recovers = []

    def turn(self, now=1000.0, why=None):
        with mock.patch.object(pickup, "why_off", return_value=why), \
                mock.patch.object(parked, "recover", side_effect=lambda st, **kw: self.recovers.append(st)), \
                mock.patch.object(parked, "look", side_effect=lambda st, snap, **kw: self.looks.append(kw.get("force"))), \
                mock.patch.object(serve.time, "time", return_value=now):
            serve.watch_parked_turn(self.store_, self.ctx)
            thread = self.ctx.get("p_thread")
            if thread:
                thread.join()

    def test_the_parked_turn_does_nothing_with_pickup_off(self):
        serve.ask_parked(True)
        self.turn(10**9, why="Pickup is off")
        self.assertEqual((self.looks, self.recovers), ([], []))
        self.assertTrue(serve.PARKED_ASKED.is_set())

    def test_the_parked_turn_looks_when_asked_and_only_at_the_forced_stories(self):
        self.turn(1000)  # the timer is due on the first turn
        self.looks.clear()
        serve.ask_parked(["PLN-01"])
        self.turn(1001)
        self.assertEqual(self.looks, [{"PLN-01"}])
        self.assertFalse(serve.PARKED_ASKED.is_set())
        serve.ask_parked(True)
        self.turn(1002)
        self.assertEqual(self.looks[-1], True)
        self.turn(1003)
        self.assertEqual(len(self.looks), 2)

    def test_the_parked_turn_looks_when_the_timer_is_due_and_not_before(self):
        self.turn(10_000)
        self.assertEqual(self.looks, [set()])
        self.turn(10_000 + 599)
        self.assertEqual(len(self.looks), 1)
        self.turn(10_000 + 600)
        self.assertEqual(len(self.looks), 2)

    def test_a_board_with_nothing_parked_has_no_look_and_no_thread(self):
        (self.plans / self.store_.build).write_text("## In flight\n\n- [ ] PLN-01 **One.**\n\n## Done\n\n", encoding="utf-8")
        serve.ask_parked(True)
        self.turn(10_000)
        self.assertEqual((self.looks, self.ctx.get("p_thread")), ([], None))
        self.assertFalse(serve.PARKED_ASKED.is_set())
        self.assertEqual(self.recovers, [self.store_])  # a rebase a stopped server left is still ended
        for now in (10_001, 20_000):  # with no claim in the ledger, a later turn does no git work at all
            self.turn(now)
        self.assertEqual((self.looks, self.recovers, self.ctx.get("p_thread")), ([], [self.store_], None))

    def test_a_claim_still_in_the_ledger_is_settled_on_a_turn_with_no_look_at_most_once_a_minute(self):
        (self.plans / self.store_.build).write_text("## In flight\n\n- [ ] PLN-01 **One.**\n\n## Done\n\n", encoding="utf-8")
        self.turn(1000)  # the recovery at the start
        with ledger.Ledger(self.store_).change() as st:
            st["rebasing"]["PLN-01/app"] = {"worktree": str(self.top / "wt"), "branch": "pln-01-x", "tip": "0" * 40, "at": 0}
        for now in (1001, 1002, 1060, 1062):
            self.turn(now)
        self.assertEqual((len(self.recovers), self.looks, self.ctx.get("p_thread")), (3, [], None))

    def test_the_parked_turn_recovers_once_at_the_start(self):
        self.turn(1000)
        self.turn(1001)
        self.turn(5000)
        self.assertEqual(len(self.recovers), 1)

    def test_a_look_still_running_keeps_what_was_asked_for_the_next_turn(self):
        gate = threading.Event()
        with mock.patch.object(pickup, "why_off", return_value=None), \
                mock.patch.object(parked, "recover"), \
                mock.patch.object(parked, "look", side_effect=lambda st, snap, **kw: gate.wait(5)), \
                mock.patch.object(serve.time, "time", return_value=1000.0):
            serve.watch_parked_turn(self.store_, self.ctx)
            first = self.ctx["p_thread"]
            serve.ask_parked(["PLN-01"])
            serve.watch_parked_turn(self.store_, self.ctx)
            self.assertIs(self.ctx["p_thread"], first)
            self.assertTrue(serve.PARKED_ASKED.is_set())
            gate.set()
            first.join()
        self.turn(1001)
        self.assertEqual(self.looks, [{"PLN-01"}])

    def test_a_failed_read_of_the_board_leaves_what_was_asked_for_the_next_turn(self):
        self.turn(1000)
        self.looks.clear()
        serve.ask_parked(["PLN-01"])
        with mock.patch.object(reader.Snapshot, "read", side_effect=OSError("busy")), mock.patch.object(pickup, "log"):
            self.turn(1001)
        self.assertEqual(self.looks, [])
        self.assertTrue(serve.PARKED_ASKED.is_set())
        self.turn(1002)
        self.assertEqual(self.looks, [{"PLN-01"}])

    def test_a_look_that_keeps_failing_says_so_once(self):
        said = []
        with mock.patch.object(pickup, "why_off", return_value=None), mock.patch.object(parked, "recover"), \
                mock.patch.object(parked, "look", side_effect=RuntimeError("boom")), mock.patch.object(pickup, "log", said.append):
            for n in range(3):
                serve.ask_parked(True)
                with mock.patch.object(serve.time, "time", return_value=1000.0 + n):
                    serve.watch_parked_turn(self.store_, self.ctx)
                    self.ctx["p_thread"].join()
        self.assertEqual(len(said), 1)


class RouteTest(LookCase):
    """The /api/pickup bodies behind Rebase, Rebase all and Resolve, over a real handler."""

    def setUp(self):
        super().setUp()
        serve.PARKED_ASKED.clear()
        serve.take_parked_force()
        self.addCleanup(serve.PARKED_ASKED.clear)
        self.addCleanup(serve.take_parked_force)
        wt, self.store_, snap = parked_one(self)
        text = "## Parked\n\n" + self.tile("PLN-01", SESSION.format(branch="pln-01-x", where="worktree `wt`")) + "\n## Done\n\n"
        (self.plans / self.store_.build).write_text(text, encoding="utf-8")

    def post(self, body, why=None):
        import http.client
        srv = serve.ThreadingHTTPServer(("127.0.0.1", 0), type("Handler", (serve.Handler,), {"store": self.store_}))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with mock.patch.object(pickup, "why_off", return_value=why):
                c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
                c.request("POST", "/api/pickup", body=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
                r = c.getresponse()
                out = (r.status, json.loads(r.read()))
                c.close()
                return out
        finally:
            srv.shutdown()
            srv.server_close()

    def test_rebase_asks_for_a_look_at_a_parked_story(self):
        status, reply = self.post({"key": "PLN-01", "rebase": True})
        self.assertEqual((status, reply["rebasing"]), (200, ["PLN-01"]))
        self.assertTrue(serve.PARKED_ASKED.is_set())
        self.assertEqual(serve.take_parked_force(), {"PLN-01"})

    def test_rebase_of_a_story_that_isnt_parked_is_refused(self):
        status, reply = self.post({"key": "PLN-09", "rebase": True})
        self.assertEqual((status, reply["error"]), (409, "PLN-09 isn't parked"))
        self.assertIn("jobs", reply)
        self.assertFalse(serve.PARKED_ASKED.is_set())

    def test_rebase_of_a_story_whose_session_is_at_work_is_refused(self):
        with ledger.Ledger(self.store_).change() as st:
            st["jobs"].append({"key": "PLN-01", "title": "Story PLN-01", "state": "started", "parked": True, "id": "s1"})
        status, reply = self.post({"key": "PLN-01", "rebase": True})
        self.assertEqual((status, reply["error"]), (409, "PLN-01's session is at work: wait for it to stop"))
        self.assertFalse(serve.PARKED_ASKED.is_set())

    def test_rebase_all_asks_for_every_story_the_look_would_go_over(self):
        status, reply = self.post({"rebaseAll": True})
        self.assertEqual((status, reply["rebasing"]), (200, ["PLN-01"]))
        self.assertIs(serve.take_parked_force(), True)

    def test_resolve_of_a_story_that_isnt_parked_says_why(self):
        status, reply = self.post({"key": "PLN-01", "resolve": True})
        self.assertEqual((status, reply["error"]), (409, "PLN-01 isn't parked"))

    def test_a_reply_while_the_branch_is_being_rebased_is_a_409_with_the_reason(self):
        with ledger.Ledger(self.store_).change() as st:
            st["jobs"].append({"key": "PLN-01", "title": "Story PLN-01", "state": "paused", "parked": True, "id": "s1", "session": "s1-full"})
            st["rebasing"]["PLN-01/app"] = {"worktree": str(self.top / "wt"), "branch": "pln-01-x", "tip": "0" * 40, "at": time.time()}
        from test_pickup import Fake
        for body in ({"key": "PLN-01", "reply": "merge it", "steps": ["merge"]}, {"key": "PLN-01", "resolve": True}):
            with mock.patch.object(serve, "SESSIONS", Fake()):  # never the real agent, whatever the route does
                status, reply = self.post(body)
            self.assertEqual((status, reply["error"]), (409, "PLN-01's branch is being rebased: try again in a moment"))
            self.assertIn("jobs", reply)

    def test_continue_and_start_now_while_the_branch_is_being_rebased_are_a_409_with_the_reason(self):
        with ledger.Ledger(self.store_).change() as st:
            st["jobs"] += [{"key": "PLN-01", "title": "Story PLN-01", "state": "idle", "id": "s1", "session": "s1-full"},
                           {"key": "PLN-02", "title": "Story PLN-02", "state": "waiting", "at": 0}]
            for key in ("PLN-01", "PLN-02"):
                st["rebasing"][f"{key}/app"] = {"worktree": str(self.top / "wt"), "branch": "pln-01-x", "tip": "0" * 40, "at": time.time()}
        from test_pickup import Fake
        for body in ({"key": "PLN-01", "continue": True}, {"key": "PLN-02"}):
            with mock.patch.object(serve, "SESSIONS", Fake()):  # never the real agent, whatever the route does
                status, reply = self.post(body)
            self.assertEqual((status, reply["error"]), (409, f"{body['key']}'s branch is being rebased: try again in a moment"))

    def test_every_body_is_refused_with_the_reason_when_pickup_is_off(self):
        for body in ({"key": "PLN-01", "rebase": True}, {"rebaseAll": True}, {"key": "PLN-01", "resolve": True}):
            status, reply = self.post(body, why="Pickup is off")
            self.assertEqual((status, reply["error"]), (409, "Pickup is off"))
        self.assertFalse(serve.PARKED_ASKED.is_set())


class PushTest(LookCase):
    """A look pushes each parked branch to its remote: a bare repo in the temp folder stands in for it."""

    def origin(self):
        bare = self.top / "origin.git"
        git(self.top, "init", "-q", "--bare", str(bare))
        git(self.app, "remote", "add", "origin", str(bare))
        return bare

    def there(self, bare, branch="pln-01-x"):
        got = subprocess.run(["git", "-C", str(bare), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], capture_output=True, text=True)
        return got.stdout.strip()  # "" for a branch the remote doesn't have

    def head(self, wt):
        return git(wt, "rev-parse", "HEAD").stdout.strip()

    def test_a_look_pushes_the_branch_it_rebased_to_its_remote(self):
        bare = self.origin()
        wt, store, snap = parked_one(self)
        got = self.look(store, snap)["PLN-01"]["app"]
        self.assertEqual((got["result"], got["remote"], got["pushed"], got["unpushed"]), ("rebased", "origin", self.head(wt), None))
        self.assertEqual(self.there(bare), self.head(wt))
        self.assertEqual(self.said, ["PLN-01 rebased onto main", "PLN-01 pushed to origin"])

    def test_a_branch_already_on_its_trunk_is_pushed_too_and_only_once(self):
        bare = self.origin()
        wt, store, snap = parked_one(self, trunk_moves=False)
        self.look(store, snap)
        self.look(store, snap)
        self.assertEqual(self.there(bare), self.head(wt))
        self.assertEqual(self.said, ["PLN-01 pushed to origin"])

    def test_a_branch_rebased_after_it_was_pushed_replaces_what_the_remote_has(self):
        bare = self.origin()
        wt, store, snap = parked_one(self)
        self.look(store, snap)
        first = self.head(wt)
        commit(self.app, "d.txt", "more trunk\n")
        self.look(store, snap)
        self.assertNotEqual(self.head(wt), first)
        self.assertEqual(self.there(bare), self.head(wt))

    def test_a_remote_branch_someone_else_moved_is_left_as_it_is_and_the_card_says_why(self):
        bare = self.origin()
        wt, store, snap = parked_one(self)
        self.look(store, snap)
        ours = self.head(wt)
        theirs = self.someone_pushes(bare, ours)
        commit(self.app, "d.txt", "more trunk\n")
        got = self.look(store, snap)["PLN-01"]["app"]
        self.assertEqual((got["result"], got["pushed"]), ("rebased", ours))  # what the board last pushed, not the branch as it is now
        self.assertEqual(got["unpushed"], "its branch on origin has commits the board did not push there")
        self.assertEqual(self.there(bare), theirs)
        said = len(self.said)
        self.look(store, snap)
        self.assertEqual((self.there(bare), len(self.said)), (theirs, said))  # tried again, said once

    def someone_pushes(self, bare, onto):
        """Another clone pushes a commit of its own onto the remote's branch; this repo's remote-tracking ref stays behind."""
        other = self.cut(self.app, "other", "elsewhere", onto)
        commit(other, "e.txt", "theirs\n", "someone else's commit")
        git(other, "push", "-q", str(bare), "HEAD:refs/heads/pln-01-x")
        return self.there(bare)

    def test_a_fetch_of_someone_elses_commits_does_not_let_a_rebased_branch_replace_them(self):
        bare = self.origin()
        wt, store, snap = parked_one(self)
        self.look(store, snap)
        theirs = self.someone_pushes(bare, self.head(wt))
        git(self.app, "fetch", "-q", "origin")  # the remote-tracking ref now names their commit
        self.assertEqual(git(self.app, "rev-parse", "refs/remotes/origin/pln-01-x").stdout.strip(), theirs)
        commit(self.app, "d.txt", "more trunk\n")
        got = self.look(store, snap)["PLN-01"]["app"]
        self.assertEqual((got["result"], self.there(bare)), ("rebased", theirs))
        self.assertTrue(got["unpushed"])

    def test_a_branch_behind_what_the_remote_has_is_not_pushed_over_it_when_first_parked(self):
        bare = self.origin()
        wt, store, snap = parked_one(self, trunk_moves=False)
        git(wt, "push", "-q", "origin", "pln-01-x")  # the story's own session pushed it before it was parked
        theirs = self.someone_pushes(bare, self.head(wt))
        git(self.app, "fetch", "-q", "origin")
        commit(self.app, "c.txt", "trunk\n")
        got = self.look(store, snap)["PLN-01"]["app"]
        self.assertEqual((got["result"], got["pushed"], self.there(bare)), ("rebased", None, theirs))
        self.assertTrue(got["unpushed"])

    def test_a_branch_ahead_of_what_the_remote_has_is_pushed_though_the_board_never_pushed_it(self):
        bare = self.origin()
        wt, store, snap = parked_one(self, trunk_moves=False)
        git(wt, "push", "-q", "origin", "pln-01-x")
        commit(wt, "f.txt", "more story\n", "more of the story")
        got = self.look(store, snap)["PLN-01"]["app"]
        self.assertEqual((got["pushed"], self.there(bare)), (self.head(wt), self.head(wt)))

    def test_a_story_parked_again_after_a_rebase_replaces_the_boards_own_earlier_push(self):
        bare = self.origin()
        wt, store, snap = parked_one(self)
        self.look(store, snap)
        first = self.head(wt)
        self.look(store, self.snap(store))  # back in flight: the Parked column has no tile, and its entry goes
        self.assertEqual(self.state(store)["parked"], {})
        commit(self.app, "d.txt", "more trunk\n")
        got = self.look(store, snap)["PLN-01"]["app"]
        self.assertNotEqual(self.head(wt), first)
        self.assertEqual((got["pushed"], got["unpushed"], self.there(bare)), (self.head(wt), None, self.head(wt)))

    def test_a_branch_reset_behind_what_the_board_pushed_is_not_forced_over_it(self):
        bare = self.origin()
        wt, store, snap = parked_one(self, trunk_moves=False)
        self.look(store, snap)
        pushed = self.head(wt)
        git(wt, "reset", "-q", "--hard", "HEAD~1")
        got = self.look(store, snap)["PLN-01"]["app"]
        self.assertEqual((self.there(bare), got["pushed"]), (pushed, pushed))
        self.assertEqual(got["unpushed"], "its branch here is behind what the board pushed to origin")

    def test_a_push_that_landed_without_being_recorded_is_still_known_to_be_the_boards(self):
        bare = self.origin()
        wt, store, snap = parked_one(self)
        self.look(store, snap)
        landed = self.head(wt)
        with ledger.Ledger(store).change() as state:  # as if the server stopped after git pushed and before it wrote
            state["pushed"]["app/pln-01-x"] = {"remote": "origin", "sha": "1" * 40, "tried": landed}
            state["parked"]["PLN-01"]["app"]["pushed"] = "1" * 40
        commit(self.app, "d.txt", "more trunk\n")
        got = self.look(store, snap)["PLN-01"]["app"]
        self.assertEqual((got["pushed"], self.there(bare)), (self.head(wt), self.head(wt)))
        self.assertEqual(self.state(store)["pushed"], {"app/pln-01-x": {"remote": "origin", "sha": self.head(wt)}})

    def test_what_a_remote_hook_prints_is_not_taken_for_gits_own_refusal(self):
        hook = subprocess.CompletedProcess([], 1, "", "remote: [rejected] by policy\n ! [remote rejected] abc -> x (pre-receive hook declined)\nerror: failed to push some refs\n")
        mine = subprocess.CompletedProcess([], 1, "", " ! [rejected]        abc -> x (non-fast-forward)\nerror: failed to push some refs\n")
        self.assertEqual((parked._refused(hook), parked._refused(mine)), (False, True))
        self.assertIn("[remote rejected]", parked._why_unpushed("origin", hook))
        self.assertEqual(parked._why_unpushed("origin", mine), "its branch on origin has commits the board did not push there")

    def test_a_push_is_forgotten_once_its_branch_is_gone(self):
        self.origin()
        wt, store, snap = parked_one(self)
        self.look(store, snap)
        self.assertIn("app/pln-01-x", self.state(store)["pushed"])
        git(self.app, "worktree", "remove", "--force", str(wt))
        git(self.app, "branch", "-q", "-D", "pln-01-x")
        self.look(store, self.snap(store))
        self.assertEqual(self.state(store)["pushed"], {})

    def test_a_trunk_is_never_pushed(self):
        bare = self.origin()
        wt, store, snap = parked_one(self, trunk_moves=False)
        tip = self.head(wt)
        entry = {"result": "current", "tip": tip}
        story = {"key": "PLN-01", "busy": False}
        for cut in ({"name": "app", "worktree": wt, "branch": "pln-01-x", "trunk": "pln-01-x"},
                    {"name": "app", "worktree": self.app, "branch": "main", "trunk": "dev"},
                    {"name": "app", "worktree": wt, "branch": "refs/heads/pln-01-x", "trunk": "main"}):
            parked._push(store, ledger.Ledger(store), story, cut, entry, self.said.append)
        self.assertEqual((self.there(bare), self.there(bare, "main"), self.said), ("", "", []))

    def test_a_repo_whose_remote_is_gone_forgets_what_was_pushed(self):
        self.origin()
        wt, store, snap = parked_one(self)
        self.assertEqual(self.look(store, snap)["PLN-01"]["app"]["remote"], "origin")
        git(self.app, "remote", "remove", "origin")
        commit(self.app, "d.txt", "more trunk\n")
        self.assertNotIn("remote", self.look(store, snap)["PLN-01"]["app"])

    def test_a_push_that_failed_is_tried_again_at_the_next_look_though_nothing_moved(self):
        bare = self.origin()
        wt, store, snap = parked_one(self)
        bare.rename(self.top / "away.git")
        got = self.look(store, snap)["PLN-01"]["app"]
        self.assertEqual((got["result"], got["pushed"]), ("rebased", None))
        self.assertTrue(got["unpushed"])
        (self.top / "away.git").rename(bare)
        got = self.look(store, snap)["PLN-01"]["app"]
        self.assertEqual((got["result"], got["pushed"], got["unpushed"]), ("rebased", self.head(wt), None))
        self.assertEqual(self.there(bare), self.head(wt))
        self.assertEqual(self.said.count("PLN-01 rebased onto main"), 1)  # the rebase was not run again

    def test_a_branch_that_conflicts_is_pushed_as_it_is(self):
        bare = self.origin()
        wt = self.cut(self.app, "wt", "pln-01-x")
        commit(wt, "a.txt", "story\n", "the story")
        commit(self.app, "a.txt", "trunk\n")
        store = self.store()
        snap = self.snap(store, self.tile("PLN-01", SESSION.format(branch="pln-01-x", where="worktree `wt`")))
        got = self.look(store, snap)["PLN-01"]["app"]
        self.assertEqual((got["result"], got["pushed"]), ("conflicts", self.head(wt)))
        self.assertEqual(self.there(bare), self.head(wt))

    def test_a_story_whose_session_is_at_work_is_not_pushed(self):
        bare = self.origin()
        wt, store, snap = parked_one(self)
        with ledger.Ledger(store).change() as state:
            state["jobs"].append({"key": "PLN-01", "state": "started", "parked": True, "id": "s1"})
        got = self.look(store, snap)["PLN-01"]["app"]
        self.assertEqual((got["result"], self.there(bare)), ("skipped", ""))
        self.assertFalse(got.get("pushed"))

    def test_a_store_with_parked_push_off_pushes_nothing(self):
        bare = self.origin()
        self.config["parkedPush"] = False
        wt, store, snap = parked_one(self)
        got = self.look(store, snap)["PLN-01"]["app"]
        self.assertEqual((got["result"], self.there(bare)), ("rebased", ""))
        self.assertNotIn("remote", got)

    def test_a_repo_with_no_remote_is_looked_at_as_before(self):
        wt, store, snap = parked_one(self)
        got = self.look(store, snap)["PLN-01"]["app"]
        self.assertEqual(got["result"], "rebased")
        self.assertNotIn("remote", got)
        self.assertEqual(self.said, ["PLN-01 rebased onto main"])


class DueTest(LookCase):
    def test_the_timer_is_due_after_the_stores_minutes_and_never_at_zero(self):
        store = self.store()
        self.assertEqual(store.parked_rebase, 10)
        self.assertFalse(parked.due(store, 1000, 1000 + 599))
        self.assertTrue(parked.due(store, 1000, 1000 + 600))
        self.config["parkedRebase"] = 0
        store = self.store()
        self.assertFalse(parked.due(store, 0, 10**9))


if __name__ == "__main__":
    unittest.main()
