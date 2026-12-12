"""The job ledger: board-pickup.json, the board's record of each pickup job, kept in the store's
.git beside the commit queue. Every change to it is one transaction (Ledger.change), locked in
this process and, where fcntl is there, across processes, so `kandalf agent` and a running
server never lose each other's writes. Reads (Ledger.read and the queries) take no lock: a save
replaces the file whole.

The state file:
{"inflight": [keys] or None before the first look,
 "umbrellas": [the in-flight masters with sub-stories in flight, as last seen],
 "jobs": [{"key", "title", "with": [sub-story keys], "text": the tiles' markdown, "at",
           "state": "waiting" | "started" (at work) | "idle" | "lost" | "paused" | "ended" | "failed",
           "behind": the key it waits for, "model", "id", "session": the full session id,
           "branch", "worktree", "started", "error",
           "closing": told to merge, so it may move its own tile to Done,
           "tidy": a merge was asked of the session: tidy_merged tidies the story once its tile is in Done (and clears it);
           a new session for the job (begin) clears it, and so does its tile leaving Done after it was there ("tidy_in_done"),
           "land": autopilot told the session to land its Base on the trunk (pickup.reply's land); begin and the tidy clear it with "tidy",
           "base_gone": {repo name: commit}: its own autopilot Base, deleted by the tidy once it had landed (pickup._tidy_base),
           "base_held": it landed, and its Base is kept for a live story that works on it: tidy_merged deletes it once none does
           (pickup._tidy_held_base), and clears this and "land",
           "tidy_said": what was last said on the console about what tidy kept,
           "remote": {repo name: {"remote", "branch", "trunk", "tip", "trunk_at"}}: where the branch was pushed, to delete there (drop_remote);
           a landed autopilot Base's entry is keyed "<repo> <base>" and names its "repo" (pickup._tidy_base),
           "remote_tried": when that was last tried, "remote_said": what was last said about what stays,
           "parked": the story sits in the Parked column, paused with its session removed ("retired": it has been),
           "adopted": its session is one the board didn't start (built from its tile's session line): parking never
           stops or removes it (a resume of it keeps the mark; begin clears it for a session of a new id),
           "earlier": the ids of the board's own sessions this one replaced (a resume the CLI gave a new id, or a new session
           taking over), still on the agent's list: removed with it when the story is parked, tidied or discarded, "unremoved": why its session could not be removed yet (said once; begin clears it),
           "stuck": its session could not be stopped to park it (said once; unpark clears it),
           "master", "limit": a master's sub-story, and how many of them work at once}],
 "parked": {what the Parked column keeps, by story key},
 "rebasing": {"KEY/REPO": the rebase running now, so a stopped server can end it; while a story has one,
              nothing starts, resumes or tidies a session in its worktrees (rebasing)},
 "pushed": {"REPO/BRANCH": {"remote", "sha": the commit the board last pushed as that branch, "tried": the one it
            last tried to}: kept while the branch exists, whether or not its story is parked (parked.push_cut)},
 "merges": {master key: a run merging its finished sub-stories one at a time:
            {"state": "merging" | "finished", "current": the key being merged now (None once finished), "left": [keys still to],
             "merged": [keys done], "skipped": [{"key", "why"}] left out, "steps": the steps beside the merge,
             "sent": whether the current one was sent its merge, "waiting": why it isn't yet}}}

A job changes state only through the transitions below (queue, requeue, unqueue, begin, saw,
pausing, paused, lose, end, close, mark_ready, park, unpark, revive, and merges_start, merges_sent,
merges_wait, merges_landed, merges_skip and merges_drop for a master's merge run). Each holds its rule, raising ValueError on a job
it isn't for, and returns the line to say on the console, or None when there is nothing to say.
"""

import copy
import json
import os
import threading
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows: the ledger is locked in this process only
    fcntl = None

from . import agent
from . import gitlog

STATE = "board-pickup.json"
KEEP = 30  # jobs remembered once they are done with

TRACKED = ("started", "idle", "lost")  # a session was started and its tile is still in flight
STOPPED = ("idle", "lost", "failed")  # a job Restart can get going again
KEPT = ("waiting", "paused", *TRACKED)  # a tile with one of these keeps it: it isn't picked up again

# Seconds a session just started counts as at work, before it has shown itself busy.
SETTLE = int(os.environ.get("BOARD_PICKUP_SETTLE", "90"))
WAITING = {"interrupted": "it was interrupted", "question": "it asked a question", "error": "it ended on an error"}

# One lock for the whole process, whichever module built the Ledger. Reentrant: a change made
# while the lock is held (the settings route switching the agent) joins what holds it.
_lock = threading.RLock()
_flocks = {}  # lock file path: [depth, open file], while this process holds it
_open = {}  # state file path: the state of the outermost change in progress on it


def state_path(store) -> Path:
    """In the store's .git, beside the commit queue; a store that isn't a repo keeps it as a dotfile."""
    if store.root:
        return gitlog.git_dir(store.root) / STATE
    return store.dir / ("." + STATE)


def _loaded(path: Path) -> dict:
    """The state in the file at path, as any kandalf wrote it: a file from before "inflight"
    was kept reads as not yet looked at, and a merge run that stopped where it couldn't merge
    reads as one that carries on (merges_start)."""
    state = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    state.setdefault("inflight", None)
    state.setdefault("jobs", [])
    state.setdefault("parked", {})
    state.setdefault("rebasing", {})
    state.setdefault("pushed", {})
    for run in state.get("merges", {}).values():  # a run from before runs carried on: its current was sent, and a stopped one is finished
        run.setdefault("skipped", [])
        if run["state"] == "merging":
            run.setdefault("sent", True)
        elif run["state"] == "stopped":
            run["skipped"].append({"key": run["current"], "why": run.pop("why", "")})
            run.update(state="finished", current=None, sent=False)
    return state


def _saved(path: Path, state: dict):
    """Write the state, remembering the last KEEP jobs that are done with, and every job a tile
    still holds (KEPT: queued, paused or with a session), however old."""
    jobs = state["jobs"]
    done = [i for i, j in enumerate(jobs) if j["state"] not in KEPT]
    forgot = set(done[:-KEEP]) if len(done) > KEEP else set()
    state["jobs"] = [j for i, j in enumerate(jobs) if i not in forgot]
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def load(store) -> dict:
    """The store's state, unlocked: for tests that look at it. Code reads through a Ledger."""
    return _loaded(state_path(store))


def save(store, state: dict):
    """Write the store's state, unlocked: for tests that set one up. Code changes it through
    Ledger.change."""
    _saved(state_path(store), state)


class Ledger:
    """A store's board-pickup.json: one locked transaction to change it, and the queries made of it."""

    def __init__(self, store):
        self.store = store
        self.path = state_path(store)

    @contextmanager
    def locked(self):
        """Hold the ledger's lock without changing anything: a look, or a change in another
        process, waits until it is let go. Only the outermost hold in this process takes the
        file lock (board-pickup.lock, beside the state file)."""
        with _lock:
            where = str(self.path.with_suffix(".lock").resolve())
            held = _flocks.get(where)
            if held is None:
                f = None
                if fcntl is not None:
                    try:
                        f = open(where, "a")
                    except OSError:  # nowhere to put it: nor can the state be saved there
                        f = None
                    if f is not None:
                        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
                held = _flocks[where] = [0, f]
            held[0] += 1
            try:
                yield
            finally:
                held[0] -= 1
                if held[0] == 0:
                    del _flocks[where]
                    if held[1] is not None:
                        fcntl.flock(held[1].fileno(), fcntl.LOCK_UN)
                        held[1].close()

    @contextmanager
    def change(self):
        """The one transaction: `with ledger.change() as state:` locks the ledger, loads the
        state, and saves it when the block ends, if it changed (pruned to KEEP jobs done with).
        A block that raises saves nothing. A change inside a change on the same store is part
        of it: it is given the same state, and the outermost saves."""
        with self.locked():
            where = str(self.path.resolve())
            if where in _open:
                yield _open[where]
                return
            state = _loaded(self.path)
            before = copy.deepcopy(state)
            _open[where] = state
            try:
                yield state
            finally:
                del _open[where]
            if state != before:
                _saved(self.path, state)

    def read(self) -> dict:
        """The state as it is on disk now, without the lock."""
        return _loaded(self.path)

    def _jobs(self) -> list:
        return self.read()["jobs"]

    def latest(self, key: str, *fields):
        """The last job on a tile, or the last one that has each of fields (say "id": the last
        one a session was started for). None when there is none."""
        return next((j for j in reversed(self._jobs()) if j["key"] == key and all(j.get(f) for f in fields)), None)

    def live(self) -> list:
        """The jobs a tile still holds (KEPT): queued, paused or with a session."""
        return [j for j in self._jobs() if j["state"] in KEPT]

    def busy(self) -> bool:
        """True while a job waits its turn or has a session on a tile in flight (TRACKED)."""
        return any(j["state"] == "waiting" or j["state"] in TRACKED for j in self._jobs())

    def with_branch(self) -> list:
        """The jobs that cut a feature branch, oldest first."""
        return [j for j in self._jobs() if j.get("branch")]


def rebasing(state: dict, key: str) -> bool:
    """Whether one of the story's branches is being rebased now (an entry "KEY/REPO" in the state's
    "rebasing"). Read inside the transaction that would start, resume or tidy its session."""
    return any(name.startswith(f"{key}/") for name in state.get("rebasing", {}))


# ---------- the transitions ----------
def _not_for(job, what: str):
    raise ValueError(f"{job['key']} is {job['state']}: {what}")


def _drop(state: dict, job: dict):
    state["jobs"][:] = [j for j in state["jobs"] if j is not job]


def queue(state: dict, fields: dict, now: float):
    """Put a tile that arrived in In flight at the back of the queue, waiting its turn. One tile,
    one session: a tile that already has a live job (KEPT: queued, paused or with a session)
    isn't queued again, however it came to look newly arrived, and the line says so."""
    key = fields["key"]
    if any(j["key"] == key and j["state"] in KEPT for j in state["jobs"]):
        return f"{key} is in flight again and keeps the session it has"
    state["jobs"].append({**fields, "state": "waiting", "at": int(now)})
    return None


def requeue(state: dict, job: dict, now: float, tile: dict = None) -> str:
    """Put a paused job at the back of the queue, to be taken over from its handoff by a new
    session in turn (the Queue button). tile: the job as its tile stands now (entered), when it
    came back to In flight: a sub-story or not, as it is now."""
    if job["state"] != "paused":
        _not_for(job, "only a paused job is queued again")
    if tile is not None:
        for k in ("master", "limit", "of", "context", "base", "trunk", "decisions", "autopilot"):
            job.pop(k, None)
        job.update(tile)
    job.update(state="waiting", again="paused", at=int(now))
    _drop(state, job)
    state["jobs"].append(job)
    if tile is not None:
        return f"{job['key']} is in flight again: a new session takes it over from its handoff in turn"
    return f"{job['key']} is queued again: a new session takes it over from its handoff in turn"


def unqueue(state: dict, job: dict) -> str:
    """A waiting job whose tile left In flight before its turn: one that was paused before it
    was queued (again) is paused again; any other is dropped from the queue."""
    if job["state"] != "waiting":
        _not_for(job, "only a waiting job leaves the queue")
    if job.pop("again", None):
        job["state"] = "paused"
        return f"{job['key']} left In flight before its turn: paused again"
    _drop(state, job)
    return f"{job['key']} left In flight before its turn: dropped from the queue"


def begin(job: dict, launched: dict, now: float, how: str = "picked up") -> str:
    """A session was launched for the job: launched is what start or resume gave (started, with
    the session id, or failed, with the error), set on the job, stamped with when. how: what was
    done, for the console. An ended job is done with, and never begun again."""
    if job["state"] == "ended":
        _not_for(job, "an ended job is done with")
    before, own = job.get("id"), not job.get("adopted") and not job.get("retired")  # own and still listed: one retired is off the list already
    job.update(launched)
    job.pop("behind", None)
    # Of the session before: this one is not told to merge (reply marks it again when it is), and one
    # with a new id is the board's own; a resume of an adopted session leaves it the person's.
    for gone in ("retired", "unremoved", "tidy", "land", "base_held", "tidy_in_done", "tidy_said"):
        job.pop(gone, None)
    if job.get("id") != before:
        job.pop("adopted", None)
        if before and own and before not in job.get("earlier", ()):  # the board's own, left on the agent's list: removed with this one
            job["earlier"] = [*job.get("earlier", ()), before]
    job["started"] = int(now)
    name = f"{job['key']} \"{job['title']}\""
    if job["state"] != "started":
        return f"{name} could not be started: {job.get('error')}"
    where = f", branch {job['branch']} in {job['worktree']}" if job.get("worktree") else ""
    return f"{name} {how}: session {job['id']} ({agent.attach(job['id'])}){where}"


def pauses_on_leaving(job: dict, seen, in_flight: bool, now: float) -> bool:
    """True when a session at work whose tile left In flight is to be paused, as the Pause button
    does: one that is busy, or just started (SETTLE). Not one already pausing, nor one told to
    merge (closing): that one may move its own tile to Done, and is left to finish."""
    gone = not in_flight and job["state"] == "started" and not job.get("pausing") and not job.get("closing")
    return gone and (seen == "busy" or now - job.get("started", 0) < SETTLE)


def parks_with_handoff(job: dict, seen, now: float) -> bool:
    """True when a job whose tile was just parked has a session to ask for its handoff: one at work
    or idle that is still there (or just started, SETTLE), and not told to merge (closing) nor
    already writing a handoff (pausing)."""
    if job["state"] not in ("started", "idle") or job.get("closing") or job.get("pausing"):
        return False
    return seen is not None or (job["state"] == "started" and now - job.get("started", 0) < SETTLE)


def saw(job: dict, seen, in_flight: bool, now: float, why):
    """Set a tracked job's state from what its session is doing now: seen is "busy", "idle",
    "waiting" (blocked mid-turn on your input: idle, waiting on a question), or None when the
    session isn't there any more. An idle one is asked (why, by id) whether it waits for
    input: job["waiting"] is then "interrupted" or "question". A pausing one that stops is
    paused, in or out of In flight."""
    if now - job.get("started", 0) < SETTLE:  # just launched: it may not show as busy yet
        return None
    was, waited = job["state"], job.get("waiting")
    if job.get("pausing"):  # writing its handoff; once it stops it is paused, in or out of In flight
        if seen == "busy":
            job["state"] = "started"
            return None
        return paused(job, ": Continue on its tile, or moving it back to In flight, has a new session take over from its handoff")
    if seen == "busy":
        job["state"] = "started"
    elif not in_flight:  # its tile moved on, and so has the session
        job["state"] = "ended"
    else:
        job["state"] = "idle" if seen in ("idle", "waiting") else "lost"
        job.pop("closing", None)  # it stopped with its tile still in flight: the merge is behind it
    waiting = why(job.get("id")) if job["state"] == "idle" else None
    if seen == "waiting" and job["state"] == "idle" and not waiting:
        waiting = "question"  # the CLI says it is blocked on input, whatever its screen shows
    if waiting:
        job["waiting"] = waiting
    else:
        job.pop("waiting", None)
    name = f"{job['key']} session {job.get('id')}"
    if waiting and waiting != waited:
        return f"{name} is waiting for your input ({WAITING[waiting]})"
    if job["state"] != was:
        said = {"started": "is at work again", "ended": "is finished with: its tile left In flight",
                "idle": "is idle: it finished its turn",
                "lost": "is gone (stopped, closed or removed): Continue is on its tile"}[job["state"]]
        return f"{name} {said}"
    return None


def pausing(job: dict):
    """A session at work, resumed told to write its handoff and stop: it is pausing until it
    stops (saw). Only a session at work is paused this way."""
    if job["state"] != "started":
        _not_for(job, "only a session at work writes a handoff to pause")
    job["pausing"] = True


def paused(job: dict, said: str) -> str:
    """Put a story aside: its tile gives up its place until Continue, or the Queue button, has
    a new session take over from its handoff. For a session at work, or one writing its handoff
    (pausing). A parked job, whose session is idle or gone, is paused too: parking puts a story
    aside whatever its session was doing. said: what follows "is paused" on the console."""
    resting = job.get("parked") and job["state"] in ("idle", "lost")
    if job["state"] != "started" and not job.get("pausing") and not resting:
        _not_for(job, "only a session at work, or one writing its handoff, is paused")
    job.pop("pausing", None)
    job.pop("waiting", None)
    job["state"] = "paused"
    return f"{job['key']} session {job.get('id')} is paused{said}"


def park(job: dict) -> str | None:
    """A story moved to the Parked column: its job is marked parked. Open to a job with a session,
    at work, idle, gone or paused (tick then has it write its handoff and pauses it, and removes its
    session). Says so on the console the first time, None when it was parked already."""
    if job["state"] not in ("started", "idle", "lost", "paused"):
        _not_for(job, "only a job with a session is parked")
    if job.get("parked"):
        return None
    job["parked"] = True
    return f"{job['key']} is parked"


def unpark(job: dict):
    """A story moved out of the Parked column: its job loses the mark, and the note that its session
    could not be stopped to park it. None, as there is nothing to say."""
    job.pop("parked", None)
    job.pop("stuck", None)


def revive(job: dict) -> str | None:
    """A job that ended, whose story came back as parked: it has its session still, so it is
    gone (lost) and parked, and a reply to it resumes that session. Only an ended job with a
    session id."""
    if job["state"] != "ended" or not job.get("id"):
        _not_for(job, "only an ended job with a session is revived")
    job["state"] = "lost"
    job["parked"] = True
    for stale in ("pausing", "waiting", "closing"):  # what it was doing when it ended
        job.pop(stale, None)
    return None


def lose(job: dict):
    """A session that was started is gone: Continue on its tile resumes it."""
    if job["state"] not in TRACKED:
        _not_for(job, "only a session that was started is lost")
    job["state"] = "lost"
    job.pop("waiting", None)


def end(job: dict):
    """A job is done with: its story was archived or deleted. Open to a job in any state, and
    final (begin refuses it)."""
    job["state"] = "ended"


def close(job: dict, closing: bool = True):
    """A session at work told to merge (closing): it may move its own tile to Done, and its tile
    leaving In flight doesn't pause it (pauses_on_leaving). closing False: told something else,
    and the mark goes."""
    if job["state"] != "started":
        _not_for(job, "only a session at work is told to merge")
    if closing:
        job["closing"] = True
    else:
        job.pop("closing", None)


def mark_ready(job: dict, note):
    """Keep job["ready"] in step with its tile's "Ready for review" line (note: what follows it,
    None when the tile has none), and say when it appears."""
    if note is None:
        job.pop("ready", None)
    elif not job.get("ready"):
        job["ready"] = True
        return f"{job['key']} is ready for review" + (f": {note}" if note else "")
    return None


# ---------- a master's merge run ----------
def _run(state: dict, master: str, what: str) -> dict:
    run = state.get("merges", {}).get(master)
    if not run or run["state"] != "merging":
        raise ValueError(f"{master} has no merge run going: {what}")
    return run


def merges_start(state: dict, master: str, keys: list, steps: list) -> str:
    """Start merging a master's finished sub-stories (keys, in the order they are merged), each
    with the steps beside its merge. The first is current, not yet sent its merge; the rest wait
    their turn. A finished run is replaced; one still merging, or no keys, is refused."""
    if not keys:
        raise ValueError(f"{master} has no sub-stories to merge")
    if state.get("merges", {}).get(master, {}).get("state") == "merging":
        raise ValueError(f"{master} is already merging {state['merges'][master]['current']}")
    state.setdefault("merges", {})[master] = {"state": "merging", "current": keys[0], "sent": False, "left": list(keys[1:]),
                                              "merged": [], "skipped": [], "steps": list(steps)}
    return f"{master}: merging {', '.join(keys)} in turn"


def merges_sent(state: dict, master: str):
    """The current sub-story was sent its merge: the run waits for it to land."""
    run = _run(state, master, "nothing to send")
    run["sent"] = True
    run.pop("waiting", None)


def merges_wait(state: dict, master: str, why):
    """The run waits on its current sub-story (why): to send it its merge while it is "at work",
    or, once sent, while its session waits for you. None: it waits no longer. The line to say on
    the console when that is news, else None."""
    run = _run(state, master, "nothing to wait for")
    if run.get("waiting") == why:
        return None
    if why is None:
        run.pop("waiting", None)
        return None
    run["waiting"] = why
    return f"{master}: waiting for {run['current']} ({why}) before merging it"


def _move_on(state: dict, master: str, run: dict):
    """The next sub-story becomes current, not yet sent, and is returned. When there is none, a run
    that left nothing out is gone, and one that did is finished, keeping its note; None."""
    run["sent"] = False
    run.pop("waiting", None)
    if run["left"]:
        run["current"] = run["left"].pop(0)
        return run["current"]
    if run["skipped"]:
        run["state"], run["current"] = "finished", None
    else:
        del state["merges"][master]
    return None


def merges_landed(state: dict, master: str):
    """The current sub-story is merged (or was already in Done): the run moves on (_move_on)."""
    run = _run(state, master, "nothing to land")
    run["merged"].append(run["current"])
    return _move_on(state, master, run)


def merges_skip(state: dict, master: str, why: str):
    """The current sub-story can't be merged in this run (why): it is left out, and the run moves
    on (_move_on)."""
    run = _run(state, master, "nothing to leave out")
    run["skipped"].append({"key": run["current"], "why": why})
    return _move_on(state, master, run)


def merges_drop(state: dict, master: str):
    """A finished run whose note has nothing more to say (every sub-story it left out is done
    with): it is gone."""
    run = state.get("merges", {}).get(master)
    if not run or run["state"] != "finished":
        raise ValueError(f"{master} has no finished merge run to drop")
    del state["merges"][master]


# ---------- what the page shows ----------
def merge_offers(jobs: list, merges: dict, num, inflight=None) -> dict:
    """What each master's tile offers to merge: {master: {"ready": the sub-stories whose session is
    ready for review and not at work (idle or gone), "skipped": [{"key", "why"}] for the ready ones
    at work, pausing, paused or parked, "run": its merge run, or None}}, by the latest job on each
    tile, keys in order (num). A master is listed when it has something ready or a run. The keys a
    run is still merging aren't offered again. inflight: the keys in In flight at the last look; a
    parked sub-story is still named, as left out, and any other sub-story elsewhere (in Done, still
    finishing its turn) isn't offered. None counts every tile."""
    latest = {j["key"]: j for j in jobs}  # the last job on each tile
    offers = {}

    def offer(master):
        return offers.setdefault(master, {"ready": [], "skipped": [], "run": merges.get(master)})

    for master in merges:
        offer(master)
    for key in sorted(latest, key=num):
        j = latest[key]
        master = j.get("master") or j.get("of")
        if not master or not j.get("ready") or (inflight is not None and key not in inflight and not j.get("parked")):
            continue
        run = merges.get(master)
        if run and run["state"] == "merging" and (key == run["current"] or key in run["left"]):
            continue
        if j.get("parked"):
            offer(master)["skipped"].append({"key": key, "why": "parked"})
        elif j.get("pausing"):
            offer(master)["skipped"].append({"key": key, "why": "pausing"})
        elif j["state"] == "started":
            offer(master)["skipped"].append({"key": key, "why": "at work"})
        elif j["state"] == "paused":
            offer(master)["skipped"].append({"key": key, "why": "paused"})
        elif j["state"] in ("idle", "lost"):
            offer(master)["ready"].append(key)
    return {m: o for m, o in offers.items() if o["ready"] or o["run"]}


SHOWN = {"idle": "idle", "lost": "gone", "paused": "paused"}  # a session that isn't at work, as its tile says it


def view(job: dict) -> dict:
    """What the page shows of a job: {"label": a word or two for its session's state ("" when the
    pill beside the key says it), "actions": the buttons open to it, in the order shown}. The
    actions are among reply (the message box: a session at work, idle or gone, not one writing its
    handoff), pause (at work; Pause now while it writes its handoff), startnow (queued), continue
    and queue (paused), continue (idle or gone), restart (never started), and close (a story ready
    for review with nothing to merge: job["empty"], set by pickup.summary). Each is one the
    server's guards allow (pickup.reply, pause, start_now, restart with nudge, requeue).

    A parked job (job["parked"]) is shown the same, but takes only reply and close: never
    continue, queue or startnow, and pause only as Pause now while it writes its handoff. It
    takes rebase (Rebase and Resolve, pickup.resolve and the rebase route) while its session is
    not at work, writing its handoff or told to merge (closing, or the tidy mark), as parked._held has it.

    Same in board.html: jobView, which the page falls back to for a server that sends no view.
    view_cases.json holds both to one table."""
    state = job["state"]
    if state == "started":
        label = "pausing" if job.get("pausing") else "working"
    elif state == "idle" and job.get("waiting"):
        label = "waiting for you"
    else:
        label = SHOWN.get(state, "")
    actions = []
    parked = job.get("parked")
    if (state in TRACKED or (parked and state == "paused")) and not job.get("pausing"):
        actions.append("reply")
    if parked:  # a parked story's card takes a message: no Pause, Continue or Queue; Pause now only while its handoff turn is going
        if state == "started" and job.get("pausing"):
            actions.append("pause")
    else:
        if state == "started":
            actions.append("pause")
        if state == "waiting":
            actions.append("startnow")
        if state in ("paused", "idle", "lost"):
            actions.append("continue")
        if state == "paused":
            actions.append("queue")
        if state == "failed":
            actions.append("restart")
    if "reply" in actions and state != "started" and job.get("ready") and job.get("empty"):
        actions.append("close")
    if parked and state != "started" and not job.get("pausing") and not job.get("closing") and not job.get("tidy"):
        actions.append("rebase")
    return {"label": label, "actions": actions}
