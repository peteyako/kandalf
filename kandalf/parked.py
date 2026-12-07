"""A parked story's branch, rebased onto its trunk with plain git, or left exactly as it was.

A parked story is one whose work is done and waits for its merge; its branch lives on in its own
worktree while the trunk moves on. rebase_cut runs one rebase there and never leaves the worktree
mid-rebase: any failure or timeout of its own rebase is aborted. This is the only module that runs
`git rebase`; it never fetches, pulls or pushes and never runs an agent CLI.

look goes over every parked story and rebases the ones behind their trunk, remembering in the
ledger what it found so a branch that hasn't moved is not looked at again. It claims each rebase
in the ledger ("rebasing") in the same transaction that checks no session is at work there, and
nothing starts a session in the story's worktrees while the claim stands.
"""
import os
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import jobs as ledger
from . import pickup

REBASE_TIMEOUT = 120  # seconds one rebase may take

_GRACE = 1.5  # seconds git gets to stop, and its output to be read, after it is told to

# Steps that could wait on a person (an editor, a prompt) answer at once instead.
_ENV = {"GIT_EDITOR": "true", "GIT_SEQUENCE_EDITOR": "true", "GIT_TERMINAL_PROMPT": "0"}


def _signal(proc, sig):
    """Send sig to git's whole process group (to git alone where there are none)."""
    try:
        if os.name == "posix":
            os.killpg(proc.pid, sig)
        else:
            proc.terminate() if sig == signal.SIGTERM else proc.kill()
    except OSError:
        pass


def _end(proc):
    """Stop a git that is not to be waited for any longer (it took too long, or the wait was
    interrupted), in a bounded time: SIGTERM first so git removes its lock files, SIGKILL for
    whatever is left after a moment, and the pipes given up on if something that left the process
    group still holds them."""
    term = getattr(signal, "SIGTERM")
    _signal(proc, term)
    try:
        proc.wait(timeout=_GRACE)
    except subprocess.TimeoutExpired:
        pass
    _signal(proc, getattr(signal, "SIGKILL", term))
    try:
        proc.communicate(timeout=_GRACE)
    except subprocess.TimeoutExpired:
        for pipe in (proc.stdout, proc.stderr):
            pipe.close()
    try:
        proc.wait(timeout=_GRACE)
    except subprocess.TimeoutExpired:
        pass


def _git(path: Path, *args, timeout=None, env=None) -> subprocess.CompletedProcess:
    """git run in path with no editor, no prompt and no stdin; timeout seconds at most (None: no
    limit). Output is read as UTF-8, bytes that are not replaced. Git runs in its own process group
    (where there are any), so a timeout ends the hooks it started too (in at most a few seconds,
    _end), then raises subprocess.TimeoutExpired."""
    proc = subprocess.Popen(
        ["git", "-C", str(path), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
        encoding="utf-8", errors="replace", env={**os.environ, **_ENV, **(env or {})},
        start_new_session=os.name == "posix",
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except BaseException:
        _end(proc)
        raise
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def _out(path, *args, timeout=30):
    """The stripped output of a git command that succeeded, else None."""
    try:
        done = _git(path, *args, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def _under_way(worktree: Path) -> bool:
    """Whether a rebase, merge or cherry-pick has been left in progress in the worktree."""
    for name in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD"):
        found = _out(worktree, "rev-parse", "--git-path", name)
        if found and (Path(worktree) / found).exists():
            return True
    return False


def abort(worktree: Path) -> bool:
    """`git rebase --abort` in the worktree. True when no rebase is in progress afterwards."""
    try:
        _git(worktree, "rebase", "--abort", timeout=30)
    except (subprocess.TimeoutExpired, OSError):
        pass
    for name in ("rebase-merge", "rebase-apply"):
        found = _out(worktree, "rev-parse", "--git-path", name)
        if found is None or (Path(worktree) / found).exists():
            return False
    return True


def _last_line(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def _ours(worktree: Path, ref: str, tip: str) -> bool:
    """Whether the rebase under way in the worktree is of ref from tip, by its head-name and
    orig-head: the one rebase_cut started, and not one someone began beside it."""
    under = _rebase_of(worktree)
    return under is not None and under[:2] == (ref, tip)


def _own_checkout(worktree: Path) -> bool:
    """Whether the worktree is its repo's own checkout rather than a worktree added beside it: its
    git dir is the repo's common one."""
    git_dir, common = _out(worktree, "rev-parse", "--absolute-git-dir"), _out(worktree, "rev-parse", "--git-common-dir")
    return bool(git_dir and common) and Path(git_dir).resolve() == (Path(worktree) / common).resolve()


def rebase_cut(worktree: Path, branch: str, trunk: str, *, busy: bool = False, started=None, link: str = None,
               timeout: float = REBASE_TIMEOUT) -> dict:
    """Rebase the branch, checked out in the worktree, onto the trunk, or leave it as it was.
    Returns {"result": "current" | "rebased" | "conflicts" | "failed" | "skipped", "why", "files",
    "behind", "trunk", "tip", "stuck"}: stuck is True when a rebase could not be aborted and is
    left under way; trunk and tip are the trunk's and the branch's commits afterwards, behind the
    trunk commits the branch lacks afterwards. started, when given, is called with the branch's
    tip just before the rebase runs; a reason it returns (anything but None) skips the rebase
    with that reason instead. A rebase that fails or takes too long is aborted only when it is
    this one (_ours): one someone else began there is left as it is. link: the store's link in the
    worktree (docs/<link>), which, untracked, is not an uncommitted change. The repo's own checkout
    is never rebased, only a worktree beside it."""
    worktree = Path(worktree)
    out = {"result": "skipped", "why": None, "files": [], "behind": 0, "trunk": None, "tip": None, "stuck": False}

    ref = f"refs/heads/{branch}"

    def finish(result, why=None, files=()):
        out["result"], out["why"], out["files"] = result, why, list(files)
        if worktree.is_dir():
            out["trunk"] = _out(worktree, "rev-parse", "--verify", "--quiet", f"refs/heads/{trunk}")
            out["tip"] = _out(worktree, "rev-parse", "--verify", "--quiet", ref)
            count = _out(worktree, "rev-list", "--count", f"{ref}..refs/heads/{trunk}") if out["trunk"] and out["tip"] else None
            out["behind"] = int(count) if count else 0
        return out

    if busy:
        return finish("skipped", "its session is at work")
    if not worktree.is_dir():
        return finish("skipped", "its worktree isn't there")
    if _own_checkout(worktree):
        return finish("skipped", "that is the repo's own checkout")
    if _under_way(worktree):
        return finish("skipped", "a rebase or merge is already under way there")
    if _out(worktree, "symbolic-ref", "--short", "-q", "HEAD") != branch:
        return finish("skipped", "its worktree is on another branch")
    changes = _out(worktree, "status", "--porcelain", "--untracked-files=all")
    if changes is None or [line for line in changes.splitlines() if line != f"?? {link}"]:
        return finish("skipped", "uncommitted changes")
    if not _out(worktree, "rev-parse", "--verify", "--quiet", f"refs/heads/{trunk}"):
        return finish("skipped", f"the repo has no {trunk} branch")
    try:
        if _git(worktree, "merge-base", "--is-ancestor", f"refs/heads/{trunk}", ref, timeout=30).returncode == 0:
            return finish("current")
    except subprocess.TimeoutExpired:
        return finish("failed", "it took too long")

    before = _out(worktree, "rev-parse", "--verify", "--quiet", ref)
    if not before:
        return finish("failed", "the branch's commit couldn't be read")
    refused = started(before) if started else None
    if refused is not None:
        return finish("skipped", refused)
    try:
        done = _git(
            worktree, "-c", "rebase.autoSquash=false", "-c", "rebase.updateRefs=false", "rebase", f"refs/heads/{trunk}",
            timeout=timeout,
        )
        failure = None if done.returncode == 0 else _last_line(done.stderr) or _last_line(done.stdout) or "git rebase failed"
    except subprocess.TimeoutExpired:
        failure = "it took too long"
    except Exception as exc:
        failure = str(exc) or type(exc).__name__
    except BaseException:
        if _ours(worktree, ref, before):
            abort(worktree)
        raise
    if failure is None:
        return finish("rebased")

    ours = _ours(worktree, ref, before)
    try:
        unmerged = (_out(worktree, "diff", "--name-only", "--diff-filter=U") or "") if ours else ""
    finally:
        stopped = abort(worktree) if ours else True
    files = [f for f in unmerged.splitlines() if f]
    after = _out(worktree, "rev-parse", "--verify", "--quiet", ref)
    why = failure
    if not stopped:
        why = f"{failure}; the rebase could not be aborted"
        out["stuck"] = True
    if after != before:
        why += f"; the branch moved from {before} to {after}"
    return finish("conflicts" if files else "failed", why, files)


# ---------- the look ----------
_lock = threading.Lock()  # one look or recovery at a time, so one never aborts a rebase another is running

_REMEMBERED = ("current", "rebased", "conflicts", "failed")  # results that stand until a branch moves


def stories(store, snap) -> list:
    """The parked stories whose session line names their worktrees:
    [{"key", "title", "cuts": [{"name", "worktree", "branch", "trunk"}], "busy"}]. A cut whose repo
    board.json no longer has is left out, and so is a story left with none. busy: the story's latest
    job is a session at work or being told to stop."""
    led = ledger.Ledger(store)
    out = []
    for tile in snap.parked():
        found = pickup.tile_cuts(store, tile["text"])
        if not found or not found[0]:
            continue
        branch, named = found
        job = led.latest(tile["key"])
        cuts = [{"name": name, "worktree": worktree, "branch": branch,
                 "trunk": pickup.story_trunk(store, repo, job, tile["text"])}
                for name, repo, worktree in named if repo is not None]
        if cuts:
            busy = bool(job) and (job["state"] == "started" or bool(job.get("pausing")))
            out.append({"key": tile["key"], "title": tile["title"], "cuts": cuts, "busy": busy})
    return out


def due(store, last: float, now: float) -> bool:
    """Whether the store's parkedRebase minutes have passed since last (never when it is 0)."""
    return store.parked_rebase > 0 and now - last >= store.parked_rebase * 60


_SLACK = 5  # seconds of clock slack when telling whether a rebase began while one of ours ran


def _rebase_of(worktree: Path):
    """(head-name, orig-head, when it began) of the rebase under way in the worktree, as git recorded
    them (when: the modification time of its head-name file), or None when none is under way."""
    for name in ("rebase-merge", "rebase-apply"):
        found = _out(worktree, "rev-parse", "--git-path", name)
        folder = Path(worktree) / found if found else None
        if folder and folder.is_dir():
            def read(file):
                try:
                    return (folder / file).read_text(encoding="utf-8").strip()
                except OSError:
                    return None
            try:
                began = (folder / "head-name").stat().st_mtime
            except OSError:
                began = None
            return read("head-name"), read("orig-head"), began
    return None


def _is_ours(under, entry) -> bool:
    """Whether the rebase under way (from _rebase_of) is the one the entry records: the same branch
    and commit, begun within the time a rebase of ours could have run."""
    head, orig, began = under
    at = entry.get("at")
    return (head == f"refs/heads/{entry.get('branch')}" and orig == entry.get("tip") and at is not None
            and began is not None and at - _SLACK <= began <= at + REBASE_TIMEOUT + _SLACK)


def _settle(store, log) -> list:
    """End each rebase the ledger says this server left running, and forget it. Only a rebase that
    is ours is aborted: one of the recorded branch from the recorded commit that began while ours
    could have been running (from the entry's "at" to REBASE_TIMEOUT after it); an entry whose worktree
    has none under way, or another's, is dropped and the worktree left alone. One git could not abort
    stays for the next try (said once). Returns what it said."""
    led = ledger.Ledger(store)
    said = []
    for name, entry in dict(led.read()["rebasing"]).items():
        worktree = Path(entry["worktree"])
        under = _rebase_of(worktree) if worktree.is_dir() else None
        line = None
        if under is None:
            pass
        elif not _is_ours(under, entry):
            line = f"{name} has a rebase of someone else's: left alone"
        elif abort(worktree):
            line = f"{name} had a rebase left half way: aborted"
        else:
            if not entry.get("said"):
                with led.change() as state:
                    state["rebasing"][name]["said"] = True
                line = f"{name} has a rebase that could not be aborted"
            if line:
                said.append(line)
                log(line)
            continue
        with led.change() as state:
            state["rebasing"].pop(name, None)
        if line:
            said.append(line)
            log(line)
    return said


def recover(store, log=pickup.log) -> list:
    """At the server's start, and on a parked turn with no look while the ledger still claims a
    rebase: abort each rebase the server left in the middle (ours, _settle) and clear its claim.
    Returns what it said. Takes the one lock look takes, so the two never run together."""
    with _lock:
        return _settle(store, log)


def _commit(worktree, ref):
    return _out(worktree, "rev-parse", "--verify", "--quiet", f"refs/heads/{ref}")


PUSH_TIMEOUT = 120  # seconds one push may take, a pre-push hook of the repo's included


def _remote_for(worktree: Path, branch: str):
    """The remote a parked branch is pushed to: the one its upstream names, else origin; None when
    the repo has neither."""
    has = (_out(worktree, "remote") or "").split()
    named = _out(worktree, "config", "--get", f"branch.{branch}.remote")
    return next((r for r in (named, "origin") if r and r != "." and r in has), None)


def _is_trunk(store, cut) -> bool:
    """Whether a cut's branch is one the board never pushes: its own trunk, the store's, any
    repo's, a name trunks go by (main, master, HEAD), or a name that is no plain branch name."""
    branch = cut["branch"]
    trunks = {cut["trunk"], store.trunk, *(r.trunk for r in store.repos), "main", "master", "HEAD"}
    return (not branch or branch in trunks or branch.startswith(("-", "heads/", "tags/", "remotes/", "refs/"))
            or any(c in branch for c in ":^~ *?[\\"))


def _refused(got) -> bool:
    """Whether git itself refused a push because the remote's branch is not what was expected: its
    own "! [rejected]" line, which a line a remote hook printed ("remote: ...") never is."""
    return any(l.strip().startswith("! [rejected]") for l in (got.stderr or "").splitlines())


def _why_unpushed(remote: str, got) -> str:
    """Why a push was refused, from what git said: that the remote's branch has commits of its own,
    else the remote's own refusal, else git's last line."""
    lines = [l.strip() for l in (got.stderr or got.stdout or "").splitlines() if l.strip()]
    if _refused(got):
        return f"its branch on {remote} has commits the board did not push there"
    return next((l for l in lines if "[remote rejected]" in l), lines[-1] if lines else f"git push ended with {got.returncode}")


def push_cut(worktree: Path, branch: str, tip: str, *, sent: str = "", tried: str = "", timeout: float = None) -> "dict | None":
    """Push the commit tip as the branch to its remote, so a parked story's work is kept off this
    machine too. sent: the commit the board itself last pushed there, if any; tried: one it tried
    to push since and may have (a push that landed as it timed out). Returns {"remote", "pushed":
    the commit the board last pushed (tip when this push went through, else sent as it was),
    "unpushed": why not, or None, "timed_out"}; None for a repo with no remote. Nothing runs when
    sent is tip already.

    The push is a plain one first, which the remote takes only as a fast-forward. When git
    refuses it, and the board pushed this branch before, it is forced on one condition the remote
    itself checks: that its branch is still exactly a commit the board pushed
    (--force-with-lease=<branch>:<sent>, then <tried>). So a branch the board rebased replaces its
    own earlier push, and commits anyone else put on the remote's branch are never replaced,
    whatever this repo has fetched: the remote-tracking ref is not asked. A branch that is behind
    what the board pushed (reset here by hand) is not forced either, as the remote may hold the
    only copy of what it lost. Never fetches, and never asks for a password (no stdin, no prompt,
    ssh in batch mode unless the person set their own ssh command)."""
    worktree = Path(worktree)
    remote = _remote_for(worktree, branch)
    if not remote or not tip:
        return None

    def out(pushed, why, timed_out=False):
        return {"remote": remote, "pushed": pushed or None, "unpushed": why, "timed_out": timed_out}

    if sent == tip:
        return out(tip, None)
    limit = PUSH_TIMEOUT if timeout is None else timeout
    env = {"LC_ALL": "C"}  # git's own words, which _refused reads
    if not (os.environ.get("GIT_SSH_COMMAND") or os.environ.get("GIT_SSH") or _out(worktree, "config", "--get", "core.sshCommand")):
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
    to = f"{tip}:refs/heads/{branch}"
    try:
        got = _git(worktree, "push", remote, to, timeout=limit, env=env)
        if got.returncode != 0 and _refused(got):
            for was in dict.fromkeys(c for c in (sent, tried) if c and c != tip):
                if _out(worktree, "merge-base", "--is-ancestor", tip, was) is not None:
                    return out(sent, f"its branch here is behind what the board pushed to {remote}")
                got = _git(worktree, "push", f"--force-with-lease=refs/heads/{branch}:{was}", remote, to, timeout=limit, env=env)
                if got.returncode == 0:
                    break
    except subprocess.TimeoutExpired:
        return out(sent, f"the push to {remote} took longer than {int(limit)} seconds", True)
    except OSError as exc:
        return out(sent, str(exc) or type(exc).__name__)
    if got.returncode == 0:
        return out(tip, None)
    return out(sent, _why_unpushed(remote, got))


_slow = set()  # repos whose remote did not answer in this look: not tried again until the next one


def _push(store, led, story, cut, entry, log):
    """Push a cut's branch as the look left it, and remember the outcome: on its entry, for the
    card, and in the ledger's "pushed", which outlives the story's time in the Parked column, so a
    story parked again still knows which commit on the remote is the board's own. The branch goes
    where it is now, rebased or not, of a story whose session is at rest. Never a trunk. What was
    pushed is said each time, why it could not be only when the reason changes. A repo that has no
    remote now loses what was remembered of one."""
    if not store.parked_push or story["busy"] or entry["result"] not in _REMEMBERED or not entry.get("tip") or _is_trunk(store, cut):
        return
    key, name, tip = story["key"], cut["name"], entry["tip"]
    slot = f"{name}/{cut['branch']}"
    known = led.read()["pushed"].get(slot) or {}
    sent = known.get("sha") or entry.get("pushed") or ""
    if sent == tip and entry.get("pushed") == tip and not entry.get("unpushed"):
        return
    if name in _slow:
        return
    if sent != tip:
        with led.change() as state:  # before git runs: a push that lands as the server stops is still known to be the board's
            state["pushed"].setdefault(slot, {})["tried"] = tip
    found = push_cut(cut["worktree"], cut["branch"], tip, sent=sent, tried=known.get("tried") or "")
    if found and found.pop("timed_out"):
        _slow.add(name)
    with led.change() as state:
        mine = state["parked"].get(key, {}).get(name)
        if mine is not None and mine.get("tip") == tip:
            for field in ("remote", "pushed", "unpushed"):
                mine.pop(field, None)
            mine.update(found or {})
        if found is None:
            state["pushed"].pop(slot, None)
        elif found["pushed"] == tip:
            state["pushed"][slot] = {"remote": found["remote"], "sha": tip}
    if found is None:
        return
    if found["pushed"] == tip:
        if sent != tip:
            log(f"{key} pushed to {found['remote']}")
    elif found["unpushed"] != entry.get("unpushed"):
        log(f"{key} not pushed to {found['remote']}: {found['unpushed']}")


def _forget_pushed(store, led):
    """Drop what is remembered of pushes of branches that are gone: a merged story's branch is
    deleted by the tidy, and a branch of that name cut later is another story's."""
    for slot in list(led.read()["pushed"]):
        name, _, branch = slot.partition("/")
        repo = store.repo(name)
        if repo is None or _git(repo.path, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", timeout=30).returncode != 0:
            with led.change() as state:
                state["pushed"].pop(slot, None)


def _held(job) -> bool:
    """Whether a story's latest job keeps a rebase out of its worktrees: one marked to be tidied
    after its merge, or a live one (ledger.KEPT) that is no longer parked or whose session is at
    work, writing its handoff, or told to merge. A story with no job, or only one done with
    (ended, failed), is not held: the board runs no session there."""
    if job is None:
        return False
    if job.get("tidy"):
        return True
    if job["state"] not in ledger.KEPT:
        return False
    return not job.get("parked") or job["state"] == "started" or bool(job.get("pausing") or job.get("closing"))


def _cut(store, led, story, cut, remembered, force, log):
    """Look at one cut: rebase it unless nothing moved since the last look, and remember the outcome."""
    key, name = story["key"], cut["name"]
    worktree = cut["worktree"]
    trunk_tip, tip = _commit(worktree, cut["trunk"]), _commit(worktree, cut["branch"])
    if (not force and remembered and remembered["result"] in _REMEMBERED and trunk_tip and tip
            and (remembered["trunk"], remembered["tip"]) == (trunk_tip, tip)):
        _push(store, led, story, cut, remembered, log)  # nothing moved, but a push that failed is tried again
        return

    began = []

    def started(before):
        """The story is looked at again just before git runs, and the rebase claimed, in one
        transaction: a session started since the look began (_held) skips it."""
        with led.change() as state:
            if _held(next((j for j in reversed(state["jobs"]) if j["key"] == key), None)):
                return "its session is at work"
            began.append(True)
            state["rebasing"][f"{key}/{name}"] = {"worktree": str(worktree), "branch": cut["branch"], "tip": before, "at": time.time()}
        return None

    try:
        found = rebase_cut(worktree, cut["branch"], cut["trunk"], busy=story["busy"], started=started, link=f"docs/{store.link}")
    except Exception as exc:
        why = str(exc) or type(exc).__name__
        found = {"result": "failed", "why": why, "files": [], "behind": 0, "trunk": trunk_tip, "tip": tip,
                 "stuck": bool(began)}  # a rebase that may be under way keeps its entry for the next look to settle
    now = time.time()
    before = remembered or {}
    entry = {**{k: v for k, v in found.items() if k != "stuck"}, "at": now, "rebased": now if found["result"] == "rebased" else before.get("rebased")}
    if before.get("remote") and store.parked_push:  # what the board last pushed, and why not since, stand until the next push
        entry.update({k: before.get(k) for k in ("remote", "pushed", "unpushed")})
    with led.change() as state:
        if not found.get("stuck"):
            state["rebasing"].pop(f"{key}/{name}", None)
        state["parked"].setdefault(key, {})[name] = entry
        if found["result"] == "rebased":  # the mark outlives the Parked column: the story's gates are older than this rebase
            job = next((j for j in reversed(state["jobs"]) if j["key"] == key), None)
            if job is not None:
                job["rebased"] = now
    if found["result"] == "rebased":
        log(f"{key} rebased onto {cut['trunk']}")
    elif found["result"] != "current" and (found["result"], found["why"], found["files"]) != (
            before.get("result"), before.get("why"), before.get("files")):
        if found["result"] == "conflicts":
            log(f"{key} conflicts with {cut['trunk']}: {', '.join(found['files'])}")
        else:
            log(f"{key} not rebased: {found['why']}")
    if not found.get("stuck"):
        _push(store, led, story, cut, entry, log)


def look(store, snap, *, force=(), log=pickup.log) -> dict:
    """Go over every parked story and rebase the branches behind their trunk. Returns the ledger's
    "parked" as saved: {KEY: {REPO: {"result", "why", "files", "behind", "trunk", "tip", "at",
    "rebased"}}}, with "remote", "pushed" (the commit the board last pushed there) and "unpushed" (why the
    branch as it is now could not be) for a repo that has a remote. Each branch is pushed there as the look leaves it
    (push_cut), unless the store's parkedPush is off. A cut whose trunk and branch are where the last look left them is not run again
    (a skipped one always is). force: story keys to try whatever is remembered, or True for every one.
    Git runs outside the ledger's lock, one cut at a time, and what one cut does never stops the next.
    A module lock keeps one look (or recover) at a time, so none aborts a rebase another is running."""
    if isinstance(force, str):
        force = {force}
    with _lock:
        return _look(store, snap, force, log)


def _look(store, snap, force, log) -> dict:
    led = ledger.Ledger(store)
    _slow.clear()
    _settle(store, log)
    try:
        _forget_pushed(store, led)
    except (OSError, subprocess.SubprocessError):
        pass
    with led.change() as state:
        keys = {t["key"] for t in snap.parked()}
        for key in [k for k in state["parked"] if k not in keys]:
            del state["parked"][key]
        remembered = {k: dict(v) for k, v in state["parked"].items()}
    for story in stories(store, snap):
        forced = force is True or story["key"] in force
        for cut in story["cuts"]:
            try:
                _cut(store, led, story, cut, remembered.get(story["key"], {}).get(cut["name"]), forced, log)
            except Exception as exc:
                log(f"{story['key']} not rebased: {exc}")
    return led.read()["parked"]
