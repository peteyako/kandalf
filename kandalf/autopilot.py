"""Autopilot: a story in flight whose tile, or a master's, has an "Autopilot" line is run to done
without a person. Its sessions are told to decide their own questions (pickup.AUTOPILOT); this
module does the rest a person would do on the board, once each look, after pickup.tick:

- a session that stopped without a Ready for review line is told to decide and carry on (a reply):
  at once when it waits on a question or was interrupted, else after GRACE seconds idle, so one
  that is only waiting on a command of its own isn't stopped;
- a session that is gone, or failed to start, and isn't ready, is restarted (the Continue button);
- ready sub-stories are merged by their master's Merge finished sub-stories run, given only the
  autopilot ones: the run lands them one at a time, each rebased onto the Base the one before
  moved, so sub-stories finished together don't conflict past repair. A ready story on its own is
  sent its merge. At most one merge onto a Base is under way at once, a run's or a story's;
- a merge that didn't land (the session stopped with its tile still in flight) is sent back to be
  fixed, and a story whose merge failed MERGE_LIMIT times is left to the person;
- a master whose sub-stories have all landed again since its report is told to bring it up to date.

A story is merged by the board only when every repo it works in was cut from its Base, and that Base
isn't the repo's trunk: a sub-story never merges into the trunk itself. Landing the Base on the trunk
is the store's "autopilotMerge" setting's to say. Off, nothing is pushed or squashed, and that landing
stays the person's, a master's too. On, a story whose Base the board made (autopilot/<key>,
pickup.lands_on_trunk) is landed there once it is wholly done, by its own session, told the steps
(pickup.landing_steps: rebased onto the trunk, squashed and pushed as "autopilotSquash" and
"autopilotPush" say): a story on its own in the same reply as its merge onto Base, a master once every
sub-story has landed, none is merging onto Base, and its report is written. One landing per trunk is
under way at a time: a story told to land (its job's "land") holds its trunk, at work or stopped
partway, while it is on autopilot and not given up on; one that stops holding it partway is said
once. A landing is sent, or sent again, only while no other holds the trunk and none of a master's
sub-stories is merging onto Base. One that didn't land (the session stopped with its tile in flight
and Base not in the trunk) is sent back and counts against MERGE_LIMIT. Turning the setting off
mid-landing leaves the rest to the person, and so does a Base gone missing mid-landing: only a Base
the board's tidy deleted (pickup._tidy_base) counts as landed. A Base a person wrote is never landed
on the trunk. A story the person paused, parked, or that is being merged or rebased, is left alone.

Everything goes through pickup's own reply, restart and merge_finished, each taking the ledger's
lock in turn, so look runs outside pickup.tick's, and checks each job is as it read it just before
acting on it. What it did is kept in the ledger's state under "autopilot", so a restarted server
carries on: a job state already acted on isn't acted on again, and a story nudged LIMIT times
without its tile changing is given up on, said once on the console.
"""

import hashlib
import subprocess

from . import jobs as ledger
from . import pickup
from . import tiles as reader

LIMIT = 8  # nudges and restarts with no progress on the tile (a sub-task ticked, a decision, a ready line), before autopilot leaves a story to the person
TOTAL_LIMIT = 40  # nudges and restarts to one story in all, progress or not
MERGE_LIMIT = 3  # merges sent to one story, before autopilot leaves it to the person
GRACE = 300  # seconds a session stays idle, not asking anything, before it is nudged

NUDGE = """{key} is on autopilot: nobody is watching, and nobody will answer a question. If you stopped to ask something, decide it yourself: take what the plan and the decisions on these tiles lean toward, the smallest change that keeps the plan's intent, the one cheaper to undo, and write it on your tile as an indented line, `**Decision YYYY-MM-DD:** <the question>: <your answer>, because <why>. Also considered: <the other options>.` Then carry on. Leave undone anything that needs the person's permission (a push, production, a merge), and say so on the "Handoff:" line. If you were interrupted or something failed, take another way round it. When every sub-task and gate is done, write the Ready for review line and stop: the board lands the story."""

NUDGE_TRUNK = """ It lands it on its Base, then sends the step that lands that Base on the trunk once the story is wholly done."""

MERGE_FAILED = """{key} is on autopilot, and its merge onto {base} didn't land. Read why on your "Handoff:" line, then fix it: rebase onto {base}, settle any conflicts, and run the story's gates again. Decide anything that needs deciding yourself, as a `**Decision YYYY-MM-DD:**` line on your tile. When it's ready again, write the Ready for review line again and stop: the board sends the merge again."""

MERGE_LANDED = """{key} is on autopilot, and its merge onto {base} landed, but its tile is still in flight with something outstanding. Finish what's left, deciding anything that needs deciding yourself as a `**Decision YYYY-MM-DD:**` line. If that means new commits, write the Ready for review line again and stop: the board lands them. If nothing needs committing, close the story as the Build board's header says."""

FINISH_MERGE = """{key} is on autopilot, and you stopped partway through landing it on {base} to ask something. Nobody will answer: decide it yourself, write it on your tile as a `**Decision YYYY-MM-DD:**` line, and finish the merge as you were told."""

LAND_FAILED = """{key} is on autopilot, and {base} didn't land on the trunk. Read why on your "Handoff:" line, then fix what stopped it: settle any conflicts with the trunk on {base}, or fix what failed. Something only the person can fix (uncommitted changes in the trunk's checkout, say) stays on the "Handoff:" line. Decide anything that needs deciding yourself, as a `**Decision YYYY-MM-DD:**` line on your tile. Then land it again, as below."""

TRUNK_LANDED = """{key} is on autopilot, and it landed {base} on the trunk, but its tile is still in flight with something outstanding. Finish what's left, deciding anything that needs deciding yourself as a `**Decision YYYY-MM-DD:**` line. If that means new commits, write the Ready for review line again and stop: the board lands them. If nothing needs committing, close the story as the Build board's header says."""

FINISH_LAND = """{key} is on autopilot, and you stopped partway through landing it to ask something. Nobody will answer: decide it yourself, write it on your tile as a `**Decision YYYY-MM-DD:**` line, and finish the steps below from where you stopped."""

REPORT = """Every sub-story of {key} has landed on its Base again since your report. Bring the report and the question log up to date as the autopilot rules say (the follow-ups, and any answer they changed), then write your Ready for review line again."""


def nudge(store, key: str) -> str:
    """What a stopped session on autopilot is told (NUDGE), and with the store's "autopilotMerge" on,
    that the board lands its Base on the trunk too (NUDGE_TRUNK)."""
    return NUDGE.format(key=key) + (NUDGE_TRUNK if store.autopilot_merge else "")


def on_autopilot(by_key: dict, key: str) -> bool:
    """Whether an in-flight tile is on autopilot: its own line, a master's in flight, or one in the
    context of masters outside In flight that the snapshot gives it."""
    t = by_key[key]
    return reader.autopilot(pickup.family_text(by_key, key) + "\n" + (t.get("context") or ""))


def lands_on_base(store, job) -> bool:
    """Whether a merge sent to a job lands on its Base and nowhere else: it names a Base, every repo it
    works in was cut from that Base, and the Base isn't that repo's trunk. A repo the store doesn't
    know counts as not."""
    base, cuts = job.get("base"), pickup._cuts_of(store, job)
    if not base or not cuts:
        return False
    for c in cuts:
        trunk = pickup.repo_trunk(store, c)
        if trunk is None or c.get("trunk") != base or base in (trunk, job.get("trunk")):
            return False
    return True


_read_at = pickup.repo_path


def _has(path, name: str) -> bool:
    return pickup._git(path, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}").returncode == 0


def base_lost(store, job) -> bool:
    """Whether a job's Base is gone from a repo it works in without the board's tidy having deleted it
    there (its job's "base_gone", pickup._tidy_base): nothing then shows what was on it reached the trunk."""
    base = job.get("base")
    try:
        return bool(base) and any(not _has(_read_at(store, c), base) and c["name"] not in (job.get("base_gone") or {})
                                  for c in pickup._cuts_of(store, job))
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def on_trunk(store, job) -> bool:
    """Whether a job's Base has landed on its repo's trunk in every repo it works in, by git alone:
    Base is in the trunk, or the board's tidy deleted it once it had (its job's "base_gone", which
    keeps the commit it deleted, still in the trunk). A Base gone for any other reason hasn't."""
    base, cuts = job.get("base"), pickup._cuts_of(store, job)
    if not base or not cuts:
        return False
    try:
        for c in cuts:
            at, trunk = _read_at(store, c), pickup.land_trunk(store, job, c)
            if not trunk or not _has(at, trunk):
                return False
            what = f"refs/heads/{base}" if _has(at, base) else (job.get("base_gone") or {}).get(c["name"])
            if not what or not pickup._contained(at, what, f"refs/heads/{trunk}"):
                return False
        return True
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def landed(store, job) -> bool:
    """Whether a job's branch is already in its Base in every repo it works in, by git alone
    (pickup._contained). With Base gone, whether Base landed on the trunk instead (on_trunk)."""
    base, cuts = job.get("base"), pickup._cuts_of(store, job)
    if not base or not job.get("branch") or not cuts:
        return False
    try:
        if not all(_has(_read_at(store, c), base) for c in cuts):
            return on_trunk(store, job)
        return all(pickup._contained(_read_at(store, c), f"refs/heads/{job['branch']}", f"refs/heads/{base}") for c in cuts)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _mark(j) -> list:
    """What a job's state is, as far as autopilot acts on it: each resume or restart stamps started."""
    return [j.get("id"), j["state"], j.get("started"), bool(j.get("ready")), bool(j.get("tidy"))]


def _progress(text: str) -> str:
    """A short hash of what counts as progress on a tile: its sub-tasks ticked, its decision lines and
    its ready line. Its Handoff and session lines change on every turn, so they don't count."""
    lines = [x.strip() for x in (text or "").split("\n")
             if reader.SUBTASK_RE.match(x) or reader.DECISION_LINE_RE.match(x) or reader.READY_RE.match(x)]
    return hashlib.sha1("\n".join(lines).encode("utf-8")).hexdigest()[:12]


def look(store, snap, *, sessions=pickup.SESSIONS) -> list:
    """One autopilot look at the board (snap: a tiles.Snapshot). Acts as the module docstring says and
    returns the lines it said on the console."""
    flying = snap.in_flight()
    by_key = {t["key"]: t for t in flying}
    on = [k for k in by_key if on_autopilot(by_key, k)]
    if not by_key:
        return []
    state = ledger.Ledger(store).read()
    if not on and not any(j.get("land") and j["key"] in by_key for j in state["jobs"]):  # nothing on autopilot, nor mid-landing
        return []
    memo = state.get("autopilot") or {}
    for k in ("acted", "counts", "totals", "merges", "seen", "reports", "said", "texts", "freed"):
        memo.setdefault(k, {})
    before = repr(memo)
    for part in memo.values():  # a story no longer in flight is done with: what was kept for it goes
        for k in [k for k in part if k not in by_key]:
            del part[k]
    try:
        return _look(store, snap, sessions, state, memo, by_key, on)
    finally:  # kept even when a look fails part way, so what it sent is counted
        if repr(memo) != before:
            with ledger.Ledger(store).change() as now_state:
                now_state["autopilot"] = memo


def _look(store, snap, sessions, state, memo, by_key, on) -> list:
    acted, counts, totals, merges, seen, reports, said_once, texts, freed = (
        memo[k] for k in ("acted", "counts", "totals", "merges", "seen", "reports", "said", "texts", "freed"))
    said = []
    now = sessions.now()

    def say(line, once=None):
        if once is not None:
            if said_once.get(once) == line:
                return
            said_once[once] = line
        pickup.log(line)
        said.append(line)

    def fresh(key):
        return next((j for j in reversed(ledger.Ledger(store).read()["jobs"]) if j["key"] == key), None)

    def act(key, j, do, what, counted=counts, limit=LIMIT) -> bool:
        """Do one thing to a story, once for this state of its job, if the job is still in that state.
        True when it was done."""
        mark = _mark(j)
        if acted.get(key) == mark:
            return False
        if counted.get(key, 0) >= limit or totals.get(key, 0) >= TOTAL_LIMIT:
            say(f"{key} is on autopilot, but it was nudged {counted.get(key, 0)} times without getting anywhere: it is left to you", once=key)
            return False
        now_j = fresh(key)
        if now_j is None or _mark(now_j) != mark:  # it moved on since this look read it: the next look sees
            return False
        counted[key] = counted.get(key, 0) + 1  # every attempt counts, one refused too: a refusal can stop and start sessions
        totals[key] = totals.get(key, 0) + 1
        why = do()
        if why:
            say(f"{key} on autopilot: not {what}: {why}", once=key)
            return False
        acted[key] = mark
        say(f"{key} on autopilot: {what}")
        return True

    latest = {j["key"]: j for j in state["jobs"]}
    index = snap.index()
    kids = {k: [c for c, v in index.items() if v.get("parent") == k] for k in on}
    runs = state.get("merges", {})
    in_run = {k for r in runs.values() if r.get("state") == "merging" for k in [r.get("current"), *r.get("left", [])] if k}

    def trunks(j):
        return {(c["name"], pickup.land_trunk(store, j, c)) for c in pickup._cuts_of(store, j)}

    def at_work_closing(k):
        """Whether a story's session is at work, told to merge or land (closing)."""
        o = latest.get(k) or {}
        return bool(o.get("closing")) and o.get("state") == "started"

    def gave_up(k) -> bool:
        """Whether autopilot has given a story up to the person: any of its limits reached."""
        return counts.get(k, 0) >= LIMIT or totals.get(k, 0) >= TOTAL_LIMIT or merges.get(k, 0) >= MERGE_LIMIT

    def mid_landing(o) -> bool:
        """Whether a story was told to land (its job's "land", which the ledger keeps whatever autopilot
        remembers) and is at work or stopped partway (idle, asking, lost or failed). One that landed and whose
        Base is only kept for a live story (its job's "base_held") is done with its landing."""
        return bool(o.get("land")) and not o.get("base_held") and o["state"] in ("started", *ledger.STOPPED)

    def in_landing(o) -> bool:
        """Whether a story mid-landing holds its trunk: its session is at work (it may be mid fast-forward,
        so it holds whatever its tile now says), or it stopped partway while still on autopilot in flight,
        neither given up on (gave_up) nor without its Base (base_lost)."""
        return mid_landing(o) and (o["state"] == "started" or (
            o["key"] in on and not (gave_up(o["key"]) or base_lost(store, o))))

    def landing(key, j):
        """Whether another story's landing on one of this job's trunks is under way: one per trunk at a time."""
        mine = trunks(j)
        return any(o != key and in_landing(oj) and trunks(oj) & mine for o, oj in latest.items())

    def merging(key):
        """Whether a master's sub-stories are still merging onto its Base: a run going, or one at work told to merge."""
        return (runs.get(key) or {}).get("state") == "merging" or any(at_work_closing(c) for c in kids[key])

    def missing_trunk(key, j) -> bool:
        """Whether a story's own Base would land on the trunk but for a Trunk line naming a branch a repo
        hasn't (pickup.trunk_missing): said once, and that landing is the person's."""
        missing = store.autopilot_merge and pickup.board_made(key, j.get("base")) and pickup.trunk_missing(store, j)
        if missing:
            say(f"{key} is on autopilot, but its Trunk line names {j['trunk']}, which isn't a branch in {', '.join(missing)}: "
                f"landing {j['base']} on it is yours", once=key)
        return bool(missing)

    def trunk_changed(key, j) -> bool:
        """Whether a story's Trunk line on its tile (its family text, as entered reads it) isn't the one its
        job was cut from: said once, and landing it is the person's. The job is never brought up to date
        from the tile, as rebasing a Base cut from one branch onto another would carry the first one's commits."""
        if key not in by_key or not store.autopilot_merge or not pickup.board_made(key, j.get("base")):
            return False
        now = reader.trunk(pickup.family_text(by_key, key) + "\n" + (by_key[key].get("context") or ""))
        if (now or None) == (j.get("trunk") or None):
            return False
        say(f"{key} is on autopilot, but its Trunk line changed to {now or 'none'} after it was cut from "
            f"{' and '.join(sorted({t for _, t in trunks(j) if t})) or 'the trunk'}: landing {j['base']} is yours", once=key)
        return True

    def may_land(key, j):
        """Whether a story may be sent (or sent again) the steps that land its Base on the trunk now. One
        given up on is not, nor one whose Trunk line changed since it was cut (trunk_changed), and that is
        said once: landing it is the person's."""
        if not store.autopilot_merge or trunk_changed(key, j):
            return False
        if gave_up(key):
            say(f"{key} is on autopilot, but it was given up on: landing it on the trunk is yours", once=key)
            return False
        return not landing(key, j) and not (kids[key] and merging(key))

    def land(key, j, actions, text):
        """Send a story the steps that land its Base on the trunk (pickup.landing_steps), after actions."""
        if act(key, j, lambda: pickup.reply(store, key, text, actions, sessions=sessions, snap=snap, land=True),
               "sent its landing on the trunk" if not actions else "sent its merge and landing on the trunk",
               counted=merges, limit=MERGE_LIMIT):
            latest[key] = {**latest[key], "closing": True, "state": "started", "land": True}  # under way, as far as the rest of this look goes

    for key in on:  # progress on the tile (a tick, a decision, a ready line) starts its count again
        f = _progress(by_key[key]["text"])
        if texts.get(key) != f:
            texts[key] = f
            counts.pop(key, None)

    for key in by_key:  # a story stopped mid-landing that no longer holds its trunk, said once
        o = latest.get(key)
        if not o or not mid_landing(o) or o["state"] == "started" or in_landing(o):
            freed.pop(key, None)
            continue
        if key not in on:
            why = "it is no longer on autopilot"
        elif gave_up(key):
            why = "autopilot has given it up"
        else:
            why = f"its Base {o.get('base')} is gone, and the board didn't delete it, so nothing shows its work reached the trunk"
        if not freed.get(key):
            held = " and ".join(sorted(t for _, t in trunks(o) if t)) or "its trunk"
            say(f"{key} stopped partway through landing {o.get('base')} on the trunk, and {why}: it no longer holds {held}, so finishing it is yours")
            freed[key] = True

    for key in on:
        j = latest.get(key)
        if (not j or j.get("pausing") or j.get("parked") or j["state"] in ("paused", "waiting", "ended", "started")
                or ledger.rebasing(state, key)):
            seen.pop(key, None)
            continue
        if j.get("land") and not store.autopilot_merge:  # turned off mid-landing: what is left of it is the person's
            say(f"{key} on autopilot stopped partway through landing {j.get('base')} on the trunk, and autopilotMerge is off: finishing it is yours", once=key)
            continue
        if j.get("tidy") and j.get("waiting") and j["state"] == "idle" and lands_on_base(store, j) and j.get("land"):  # it asked mid-landing
            if may_land(key, j):
                act(key, j, lambda k=key: pickup.reply(store, k, FINISH_LAND.format(key=k), [] if kids[k] or landed(store, j) else ["merge"],
                                                       sessions=sessions, snap=snap, land=True),
                    "asked mid-landing: told to decide and finish it")
            continue
        if j.get("tidy") and j.get("waiting") and j["state"] == "idle" and lands_on_base(store, j):  # it asked mid-merge
            act(key, j, lambda k=key, b=j["base"]: pickup.reply(store, k, FINISH_MERGE.format(key=k, base=b), ["merge"], sessions=sessions, snap=snap),
                "asked mid-merge: told to decide and finish landing it")
            continue
        if j.get("closing") or key in in_run:
            seen.pop(key, None)
            continue
        if j.get("tidy"):  # told to merge, and stopped with its tile still in flight, ready or not
            if not lands_on_base(store, j):  # a merge the person sent: theirs to follow, not autopilot's
                continue
            if j.get("land") and base_lost(store, j):  # said above: nothing shows the landing went through, so it is the person's
                continue
            on_base = bool(kids[key] and j.get("land")) or landed(store, j)  # a master landing has no merge onto Base of its own
            if j.get("land") and on_base and on_trunk(store, j):
                act(key, j, lambda k=key, b=j["base"]: pickup.reply(store, k, TRUNK_LANDED.format(key=k, base=b), [], sessions=sessions, snap=snap),
                    "its landing on the trunk went through with work outstanding: told to finish it")
            elif j.get("land") and on_base:  # on Base, but not on the trunk
                if may_land(key, j):
                    land(key, j, [], LAND_FAILED.format(key=key, base=j["base"]))
            elif on_base:
                act(key, j, lambda k=key, b=j["base"]: pickup.reply(store, k, MERGE_LANDED.format(key=k, base=b), [], sessions=sessions, snap=snap),
                    "its merge landed with work outstanding: told to finish it")
            else:
                act(key, j, lambda k=key, b=j["base"]: pickup.reply(store, k, MERGE_FAILED.format(key=k, base=b), [], sessions=sessions, snap=snap),
                    "its merge didn't land: sent back to fix it")
            continue
        if j["state"] in ("lost", "failed"):
            failed_master = store.autopilot_merge and kids[key] and j["state"] == "failed"  # a reply can't resume it: restarted, ready or not
            if not j.get("ready") or failed_master:  # a ready one is resumed by its merge
                act(key, j, lambda k=key: None if pickup.restart(store, k, sessions=sessions) else "it couldn't be restarted",
                    "restarted its session")
            if not (store.autopilot_merge and kids[key] and j.get("ready") and j["state"] == "lost"):  # a ready master gone is resumed by its landing
                continue
        if kids[key]:  # a master: waits while its sub-stories work, then writes and keeps its report
            if any(c in by_key for c in kids[key]):
                continue
            if j.get("ready"):
                gone_in = sorted(c for c in kids[key] if index[c].get("done"))  # its sub-stories that have landed
                if key not in reports:
                    reports[key] = gone_in  # its report covers these
                elif set(gone_in) - set(reports[key]):
                    if act(key, j, lambda k=key: pickup.reply(store, k, REPORT.format(key=k), [], sessions=sessions, snap=snap),
                           "told to bring its report up to date"):
                        reports[key] = gone_in
                    continue
                if not store.autopilot_merge or len(gone_in) < len(kids[key]):  # one not landed: the master waits
                    continue
                if missing_trunk(key, j):
                    continue
                if not pickup.lands_on_trunk(store, j):
                    say(f"{key} is on autopilot and done, but {j.get('base') or 'its Base'} isn't a Base the board made for it: landing it on the trunk is yours", once=key)
                    continue
                if not lands_on_base(store, j):
                    say(f"{key} is on autopilot and done, but it wasn't cut from its Base {j['base']}: landing it on the trunk is yours", once=key)
                    continue
                if may_land(key, j):
                    land(key, j, [], "Autopilot: every sub-story has landed and the report is written, so land the story on the trunk.")
                continue
        if not j.get("ready"):
            mark = _mark(j)
            if seen.get(key, [None])[0] != mark:
                seen[key] = [mark, now]
            if j.get("waiting") or now - seen[key][1] >= GRACE:
                act(key, j, lambda k=key: pickup.reply(store, k, nudge(store, k), [], sessions=sessions, snap=snap),
                    "told to decide and carry on")
            continue
        seen.pop(key, None)

    # Ready stories land on their Base, one merge under way per Base at a time. Only a story still in
    # flight holds it: one merged and done keeps its job's "closing" flag, and its Base may be shared.
    def busy(base):
        return any(o.get("base") == base and o["key"] in by_key and (o.get("closing") or o["key"] in in_run)
                   for o in latest.values())

    ready = [k for k in on if (j := latest.get(k)) and j.get("ready") and not j.get("tidy") and not j.get("closing")
             and j["state"] in ("idle", "lost") and k not in in_run and not kids[k] and not j.get("parked") and not j.get("pausing")]
    for key in ready:
        if not lands_on_base(store, latest[key]):
            say(f"{key} is on autopilot and ready, but it wasn't cut from a Base of its own: merging it is yours", once=key)
        elif merges.get(key, 0) >= MERGE_LIMIT:
            say(f"{key} is on autopilot, but its merge didn't land {MERGE_LIMIT} times: it is left to you", once=key)
    ready = [k for k in ready if lands_on_base(store, latest[k]) and merges.get(k, 0) < MERGE_LIMIT]
    groups = {}
    for key in ready:
        groups.setdefault(latest[key].get("master") or latest[key].get("of"), []).append(key)
    for group, keys in sorted(groups.items(), key=lambda g: (g[0] is None, g[0] or "")):
        if group is None:  # stories on their own: one merge per Base at a time
            for key in keys:
                if busy(latest[key]["base"]):
                    continue
                missing_trunk(key, latest[key])
                if pickup.lands_on_trunk(store, latest[key]) and not trunk_changed(key, latest[key]):  # merged onto Base, then Base landed on the trunk, in one reply
                    if may_land(key, latest[key]):
                        land(key, latest[key], ["merge"], "Autopilot: the story is ready, so land it.")
                    continue
                if act(key, latest[key], lambda k=key: pickup.reply(store, k, "Autopilot: the story is ready, so land it.", ["merge"],
                                                                    sessions=sessions, snap=snap), "sent its merge", counted=merges, limit=MERGE_LIMIT):
                    latest[key] = {**latest[key], "closing": True}  # under way, as far as the rest of this look goes
            continue
        if (runs.get(group) or {}).get("state") == "merging" or any(busy(latest[k]["base"]) for k in keys):
            continue
        done = pickup.merge_finished(store, group, [], sessions=sessions, snap=snap, keys=keys)
        if "error" in done:
            say(f"{group} on autopilot: its ready sub-stories weren't merged: {done['error']}", once=group)
            continue
        for k in done["merging"]:
            merges[k] = merges.get(k, 0) + 1
            latest[k] = {**latest[k], "closing": True}
        say(f"{group} on autopilot: merging {', '.join(done['merging'])} onto {latest[done['merging'][0]]['base']}, one at a time")

    return said
