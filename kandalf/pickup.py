"""Pickup: a tile that lands in In flight is handed to Claude Code for development.

The board server watches the store's Build board (serve.py: watch_pickups). When a keyed tile
appears in the In flight column, however it got there (the board, an editor, an agent),
this starts a background Claude Code session for it:

    claude --bg --model opus -n "PLN-74 Title" --permission-mode auto "<the tile and the rules>"

in a git worktree of the store's app repo, inside it (myapp/.worktrees/pln-74), on a branch cut
from the trunk (pln-74-title); "worktree" and "branch" in board.json name them otherwise
(branch, worktree). A tile with a "Repos: api, web" line gets a worktree in each of those
repos on that one branch; the session starts in the first and is given the rest (--add-dir).
The In flight column is any named like one (in flight, in progress, doing, WIP...: tiles.IN_FLIGHT_RE), or
the one "pickupColumn" names (tiles.is_pickup_column). The session is told the tile, what the
board reads back from it, and the store's working rules (its pickup.md, else the default in
templates/). Every call to the claude CLI goes through claude_code.py (the agent seam).
`claude agents` lists the session; `kandalf attach <id>` (or the tile key)
opens it, and the id is written into the tile ("Claude session `ab12cd34`"). It runs in the
store's permission mode ("permission" in board.json, default auto): in auto mode it works
without stopping to ask, and Claude Code's own auto-mode checks decide what it may run.

The model is opus unless the store's board.json sets "model", or the tile has a line of its
own reading "Model: sonnet" (model_for). Change a tile's model while it is in flight and its
session is stopped and resumed on the new one (switch): a running session can't be told to
change model any other way.

One session at a time: while one is at work, the next tile waits its turn, and the board
page asks whether to start it in parallel anyway (start_now). A master and the sub-stories
that arrive with it are one job. A tile that says "No pickup" or "Task" is left alone, as are the
tiles already in flight the first time the board looks.

A session is at work while `claude agents` shows it busy. Once it finishes its turn or is
interrupted it is idle, and the next tile starts; if it is stopped, closed or removed it is
lost, and its tile flashes on the board. An idle session that waits for input (it was
interrupted, or it asked a question: read from `claude logs`, idle_reason) is marked so. Either way the tile gets a Continue button
(restart): that resumes the same conversation, or, when it can't be resumed, starts a new
session in the same worktree. A session that looks stuck, at work or idle, gets Continue
(restart with nudge): it is stopped and resumed, told to carry on. The session is told to keep a handoff note on the tile as it
works, so a new session can take over from the tile and the branch alone. Pause (pause) puts a
story aside: its session, at work, is stopped and resumed once to write a full handoff and stop;
then it is paused, its place given up, until Continue has a new session take over from the
tile. Moving a tile at work out of In flight pauses it the same way, and moving a paused one
back in queues it for that take-over.

On only with "pickup": true in board.json, for a store with an "app", and with a claude CLI
that has what pickup needs (why_off says what is in the way).
"""

import os
import re
import subprocess
import time
from dataclasses import replace
from pathlib import Path

from . import agent
from . import jobs as ledger
from . import store as stores
from . import tiles as reader
from .jobs import KEEP, KEPT, SETTLE, STOPPED, TRACKED, WAITING, load, save  # noqa: F401  (load, save, KEEP: what the tests set up and look at)


# ---------- whether pickup can run ----------
_lacking = {}  # the installed claude's answer, worked out once


def _lacks() -> list:
    if "lacks" not in _lacking:
        _lacking["lacks"] = agent.cli_lacks()
    return _lacking["lacks"]


LEAD = "Pickup is off: "


def cannot_run(store, *, installed=agent.installed, lacks=_lacks):
    """None when a session can run for the store; else the reason, as the end of a sentence
    that opens "<Feature> is off: ": the checks pickup and Draft options share (the app repo,
    the naming patterns, the repos and agent settings, the agent's CLI installed and recent
    enough). The CLI is asked only once the rest is fine."""
    if not store.app:
        return 'board.json names no "app" repo for sessions to work in, so set "app" to its path.'
    if not store.app.is_dir():
        return f'the app folder isn\'t there at {store.app}, so fix "app" in board.json.'
    naming = naming_problem(store)
    if naming:
        return naming[len(LEAD):]
    if store.repo_problem:
        return f'{store.repo_problem}, so fix "repos" in board.json.'
    if store.agent_problem:
        return f'{store.agent_problem}, so fix "agent" in board.json.'
    if not installed():
        return f"`{agent.cli()}` isn't on your PATH, so install {agent.label()} or put it there and restart the board."
    lacking = lacks()
    if lacking:
        named = ", ".join(lacking[:-1]) + " and " + lacking[-1] if len(lacking) > 1 else lacking[0]
        return f"the installed {agent.label()} lacks {named}, so update it ({agent.update_hint()}) and restart the board."
    return None


def why_off(store, *, installed=agent.installed, lacks=_lacks):
    """None when pickup can run for the store; else one sentence saying why not, and how to
    fix it. The claude CLI is asked only once pickup is on and the app is there."""
    if not store.pickup:
        return 'Pickup is off for this store: set "pickup": true in its board.json to turn it on.'
    why = cannot_run(store, installed=installed, lacks=lacks)
    return LEAD + why if why else None


def enabled(store) -> bool:
    return why_off(store) is None


# ---------- the queue's state (jobs.Ledger: board-pickup.json) ----------
def lineage(by_key: dict, key: str) -> list:
    """The in-flight tiles a tile is part of, nearest first: its master, its master's master."""
    return [by_key[k] for k in reader.climb(lambda k: by_key[k]["parent"] if k in by_key else None, key) if k in by_key]


def family_text(by_key: dict, key: str) -> str:
    """A tile's markdown, then that of the masters above it: what its session is given, and
    where its model and its family's session limit are read from (the nearest line counts)."""
    return "\n".join(t["text"] for t in [by_key[key], *lineage(by_key, key)])


def is_task(by_key: dict, key: str) -> bool:
    """Whether a tile is a task: its own line, or one on a master above it, in flight or not (a
    master outside In flight is in the "context" of the nearest tile above it that is in flight,
    so the context of every tile up the lineage is read)."""
    return reader.is_task("\n".join([family_text(by_key, key), *(t.get("context", "") for t in [by_key[key], *lineage(by_key, key)])]))


def joined(keys: list) -> str:
    """Keys read out as a list: "a", "a and b", "a, b and c"."""
    return keys[0] if len(keys) == 1 else f"{', '.join(keys[:-1])} and {keys[-1]}"


def entered(prev, tiles, sessions: int = 2) -> list:
    """The jobs for the tiles that are in flight now and weren't before. tiles: the In flight
    tiles, [{"key", "title", "text", "parent"}] (tiles.Snapshot.in_flight). A master that arrives
    with sub-stories gets no session of its own: each sub-story gets one, given the master's
    tile to read, and "limit" of them are at work at once (the master's "Sessions: n" line,
    else sessions). A sub-story that joins a master already in flight is one of them too."""
    by_key = {t["key"]: t for t in tiles}
    new = {t["key"] for t in tiles if t["key"] not in prev}
    masters = {t["parent"] for t in tiles if t.get("parent")} & new  # a sub-story in flight, whenever it arrived: the umbrella, not a job
    jobs = []
    for key in (t["key"] for t in tiles if t["key"] in new):
        above, text = lineage(by_key, key), family_text(by_key, key)
        if key in masters or reader.opted_out(text) or is_task(by_key, key) or by_key[key].get("blocked"):
            continue
        job = {"key": key, "title": by_key[key]["title"], "with": [], "text": text}
        whole = text + "\n" + (by_key[key].get("context") or "")  # a master outside In flight counts too, on autopilot
        on = reader.autopilot(whole)
        base, trunk = reader.base(whole if on else text), reader.trunk(whole if on else text)
        if base:
            job["base"] = base
        if trunk:  # the branch its autopilot Base is cut from and lands on, instead of the store's trunk
            job["trunk"] = trunk
        if on:  # its own Autopilot line or a master's: autopilot.py drives it
            job["autopilot"] = True
        if by_key[key].get("context"):  # its master isn't in flight: its tile is given to read, and nothing more
            job.update(of=by_key[key]["of"], context=by_key[key]["context"])
        if by_key[key].get("decisions"):  # what was decided for the story, kept apart from its master's tile
            job["decisions"] = by_key[key]["decisions"]
        if above:
            limit = reader.sessions(text)
            job.update(master=above[-1]["key"], limit=max(1, limit) if limit is not None else sessions)
        jobs.append(job)
    return jobs


# ---------- starting a session ----------
def model_for(store, text: str) -> str:
    """The model a tile's session runs on: the tile's own "Model: x" line, else the store's
    "model" (board.json; opus unless set)."""
    return reader.model(text) or store.model


def full_suite_on_merge(store, key: str, snap) -> bool:
    """Whether merging a story from the board runs the full suite on the trunk. The nearest
    "Tests:" line wins, the story's own, then its master's, and so up (snap: the tiles.Snapshot
    of the board's files); with none, the store's "fullSuiteOnMerge". With no snapshot, the store's."""
    named = snap.nearest(key, reader.tests) if snap is not None else None
    return store.full_suite_on_merge if named is None else named == "full"


def resolve_repos(store, names):
    """([Repo], None) for the repos a tile wants (None: the main repo only), or ([], why) if one
    isn't in board.json, isn't there or isn't a git repo."""
    if names is None:
        return [store.main_repo], None
    if not names:
        return [], "the Repos line names no repo"
    repos = []
    for name in names:
        repo = store.repo(name)
        if repo is None:
            return [], f"no repo named `{name}` in board.json"
        if not repo.path.is_dir():
            return [], f"repo `{repo.name}` isn't there at {repo.path}"
        if not (repo.path / ".git").exists():
            return [], f"repo `{repo.name}` isn't a git repo"
        repos.append(repo)
    return repos, None


def session_args(job) -> list:
    """The `claude --bg` arguments that say which model and what the session is called."""
    model = ["--model", job["model"]] if job.get("model") else []
    return [*model, "-n", f"{job['key']} {job['title']}"[:60]]


def slug(title: str, limit: int = 40) -> str:
    words = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return words if len(words) <= limit else words[:limit].rsplit("-", 1)[0]


def fill(pattern: str, **values) -> str:
    """pattern with each {name} of values put in; any other brace is left as it is."""
    return re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1), m.group(0)), pattern)


def names(store, job, repo=None) -> dict:
    """The placeholders of the store's "branch" and "worktree" patterns, for a job in a repo
    (default: the main repo; {app} is the repo's folder name)."""
    folder = repo.path if repo else store.app
    return {"key": job["key"].lower(), "KEY": job["key"], "slug": slug(job.get("title") or ""),
            "app": folder.name if folder else ""}


def branch(store, job, repo=None) -> str:
    """The job's feature branch: the store's "branch" pattern (default {key}-{slug}); {app}
    is the repo's, the one the session starts in."""
    return fill(store.branch_pattern, **names(store, job, repo)).rstrip("-")


def worktree(store, job, repo=None) -> Path:
    """The job's worktree in a repo (default: the main one): the store's "worktree" pattern
    (default {app}/.worktrees/{key}), under the repo's parent folder."""
    folder = repo.path if repo else store.app
    return Path(os.path.normpath(folder.parent / fill(store.worktree_pattern, **names(store, job, repo))))


def pattern_problem(name: str, pattern: str):
    """None when a "branch" or "worktree" pattern can be used; else what is wrong with it, as
    the end of a sentence. A worktree stays within the folder above the app's parent."""
    if "{key}" not in pattern and "{KEY}" not in pattern:
        return "has no {key}, so every story would share one; put {key} in it."
    where = os.path.normpath(pattern)
    if name == "worktree" and (os.path.isabs(where) or where.startswith("~") or where in (".", "..") or where.startswith("../..")):
        return "must be a path relative to the folder the app is in, climbing at most one folder (../), so fix it."
    return None


def naming_problem(store):
    """None when the store's "branch" and "worktree" patterns can be used; else one sentence
    saying what is wrong with them."""
    for name, pattern in (("branch", store.branch_pattern), ("worktree", store.worktree_pattern)):
        why = pattern_problem(name, pattern)
        if why:
            return f'Pickup is off: "{name}" in board.json ({pattern}) {why}'
    return None


def worktrees_at(store) -> str:
    """Where a story's worktree goes in the main repo, with {key} left in: the store's
    "worktree" pattern under the app's parent folder (just the pattern, with no app)."""
    if not store.app:
        return store.worktree_pattern
    return os.path.normpath(store.app.parent / fill(store.worktree_pattern, app=store.app.name))


def worktree_label(store, path, repo=None) -> str:
    """How a tile names a worktree: its path from the repo's parent folder (the main repo's by
    default), just the folder's name for one beside the repo."""
    base = repo.path.parent if repo else store.app.parent if store.app else None
    rel = os.path.relpath(path, base) if base else ""
    return rel if rel and not rel.startswith("../..") and not os.path.isabs(rel) else Path(path).name


def tile_cuts(store, tile_text: str):
    """(branch, [(repo name, Repo or None, worktree path or None)]) from a tile's session line:
    one cut for the old form (the main repo's), one per repo for the worktrees form. A repo
    board.json no longer has reads as (name, None, None). None when the tile has no session line
    that names its worktrees (or, in the old form, the store has no app)."""
    found = reader.session(tile_text)
    if not found or not found.cuts:
        return None
    cuts = []
    for name, label in found.cuts:
        if name is None:  # the old form names no repo: it is the main repo's
            if not store.app:
                return None
            main = store.main_repo
            cuts.append((main.name, main, Path(os.path.normpath(store.app.parent / label))))
            continue
        repo = store.repo(name)
        cuts.append((name, repo, Path(os.path.normpath(repo.path.parent / label))) if repo else (name, None, None))
    return found.branch, cuts


def tile_worktree(store, tile_text: str):
    """The worktree a tile's session line names, as a path (the first repo's when it names
    several); None when it names none."""
    found = tile_cuts(store, tile_text)
    return found[1][0][2] if found and found[1] else None


# The working rules every session is given: the store's pickup.md, else this default ({key}
# in it is the tile's key). They follow "Tick each sub-task with its commit as it lands." in
# HANDOFF: a first line that is a sentence carries on that rule, one that starts "- " is a
# rule of its own.
RULES = Path(__file__).resolve().parent / "templates" / "pickup.md"
RULES_FILE = "pickup.md"


def house_rules(store, key: str) -> str:
    """The store's working rules for a session on the tile key: its pickup.md (an empty one:
    none), else the default."""
    own = store.dir / RULES_FILE
    return (own if own.is_file() else RULES).read_text(encoding="utf-8").strip().replace("{key}", key)


HANDOFF = """Keep the tile able to hand the work over. Your session can be closed at any moment, and a new one will have only the tile and this branch to go on:
- Commit as you go, so no finished work lives only in this session.
- Tick each sub-task with its commit as it lands."""
HANDOFF_NOTE = """
- Keep one indented "Handoff:" line on the tile, rewritten after each step: what is done, what you are doing now, what comes next, and anything not yet committed or decided. The board has already noted this session, the branch and the worktree on the tile ("Claude session ..."); leave that line as it is."""


def handoff(store, key: str) -> str:
    """What a session is told about keeping the tile able to hand the work over, with the
    store's working rules in it."""
    rules = house_rules(store, key)
    joined = ("\n" if rules.startswith("- ") else " ") + rules if rules else ""
    return HANDOFF + joined + HANDOFF_NOTE


def wanted(store, job):
    """The repos a job works in, in order: the main repo alone when its tile has no Repos line,
    [] when they can't be resolved (resolve_repos)."""
    return resolve_repos(store, job.get("want"))[0]


def repos_paragraph(store, job, branch_name: str, path: Path) -> str:
    """What a session working in more than the main repo is told about its repos, or "" for one
    that works in the main repo alone."""
    repos = wanted(store, job)
    if job.get("want") is None or [r.main for r in repos] == [True]:
        return ""
    cut = {c["name"]: c["worktree"] for c in job.get("repos") or []}
    lines = [f"- {r.name}: {cut.get(r.name, '(no worktree)')} (cut from {story_trunk(store, r, job)})" for r in repos]
    return f"""

Repos: this story works in {len(repos)} repo{'s' if len(repos) > 1 else ''}, each in a git worktree of its own, all on the branch {branch_name}:
""" + "\n".join(lines) + f"""

You are in {path}; the others were added to your session, so read and edit them by their paths. The branch is shared: the same name in every repo, and each repo's commits are its own. Commit in each repo's own worktree, never in a repo's own checkout. "Don't merge, don't squash, don't push" below covers every repo."""


def tests_paragraph(job) -> str:
    """What every story's session is told about its tests: run only the ones that cover what it
    changes, the full suite being nightly's and, when the store or the tile asks, a merge's. A
    sub-story is also named as its master's."""
    master = job.get("master") or job.get("of")
    lead = f"{job['key']} is a sub-story of {master}, so run" if master else "run"
    return (f"\n\nTests: {lead} only the tests that cover what it changes (the test files, packages or tiers its code "
            f"touches), not the whole suite, and say which ran on its Gates sub-task and its Ready for review line. This stands "
            f"in for any rule, in pickup.md or CLAUDE.md, that asks for every test tier. The full suite isn't yours to run: it "
            f"runs nightly, and after a merge from the board when the store or the tile asks for it.")


AUTOPILOT = """

Autopilot: {key} is on autopilot (its tile or a master's has an Autopilot line). Nobody is watching it and nobody will answer a question, so never stop to ask one, and don't wait in plan mode or on a question prompt. Where you would ask the person, decide it yourself: take what the plan doc, this repo's docs and the decisions already on these tiles lean toward, the smallest change that keeps the plan's intent, and of two such the one that is cheaper to undo. Write each answer on your own tile, as an indented line of its own, before you act on it: `**Decision YYYY-MM-DD:** <the question, as you would have asked it>: <your answer>, because <why>. Also considered: <the other options>.` Then carry on. Something that needs the person's permission (a push, production, {anywhere}, taking a "No pickup" off a tile) isn't yours to do on autopilot: leave it undone, say so on the "Handoff:" line, and carry on with the rest. {landing}

If tiles say they are part of {key} (sub-stories, on the Build board, the Plan board or the archive log) and every one of them is done, they have landed on {base}, and your work is the report. Gather every Decision line on them, and on {key}, into a section `## Questions answered by Claude` of {key}'s plan doc (make the doc, filed as the Build board's header says, if there is none), numbered Q1, Q2 and on in the order they were made and never renumbered: for each, the question, the answer and why, the options also considered, the commits that carry it, what a change would cost (cheap, moderate or expensive), and the earlier answers it rests on. Above it, a section `## Autopilot report`: what landed on {base}, story by story, with its commits and the tests that ran; the full suite's result, if a merge ran it; what was left for the person (permissions, tiles that say No pickup, blockers outside the story) and what didn't finish. Then write your Ready for review line: the report in a few lines, a link to it, and that the person can reply on this tile to change any answer ("Q3: the other option"). {report_end}

If the person replies to change answers, never rewrite an answer in the log: add `**Changed YYYY-MM-DD:** <their answer>. Follow-up: <key>.` under it, and check which later answers rested on it. File each change as a new sub-story at the top of the Build board's In flight column, saying it is part of {key}, with the person's answer as its Decision line and a Base line naming {base}; group changes to the same code into one sub-story and keep the rest apart. Then stop: the board runs them, lands them, and tells you when to bring the report up to date."""


def board_made(key: str, base) -> bool:
    """Whether base is the Base branch the board writes for a story ticked onto autopilot (autopilot/<key>,
    board.html's withAutopilot): the only Base autopilot lands on the trunk. A Base a person wrote may be shared."""
    return bool(base) and base == f"autopilot/{key.lower()}"


def lands_on_trunk(store, job) -> bool:
    """Whether autopilot lands a job's Base on the trunk once the story is wholly done: the store's
    "autopilotMerge" is on, the Base is the board's own for this story (board_made), not a master's, and
    the branch its Trunk line names, if it has one, is in every repo it works in (trunk_missing)."""
    return store.autopilot_merge and board_made(job["key"], job.get("base")) and not trunk_missing(store, job)


def trunk_missing(store, job) -> list:
    """The repos a job works in that haven't the branch its Trunk line names, by name: [] for a job with
    no Trunk line. Autopilot doesn't land such a story's Base anywhere else: landing it is the person's."""
    trunk = job.get("trunk")
    if not trunk:
        return []
    return [c["name"] for c in _cuts_of(store, job) if not stores.has_branch(repo_path(store, c), trunk)]


def land_trunk(store, job, cut):
    """The branch a job's autopilot Base is cut from and lands on in the repo of cut: its Trunk line's,
    else the repo's trunk (repo_trunk). None for a repo the store doesn't know."""
    return job.get("trunk") or repo_trunk(store, cut)


def autopilot_paragraph(store, job) -> str:
    """What a session on autopilot is told after the house rules (AUTOPILOT), or "" for one that isn't.
    A story with no Base line is told its landing is the person's. With the store's "autopilotMerge"
    off, autopilot never merges into the trunk; with it on, a story whose Base the board made is told
    the board sends it the step that lands that Base on the trunk (lands_on_trunk), a sub-story that
    its master's session is sent it, and a story on a Base a person wrote that landing it is the person's."""
    if not job.get("autopilot"):
        return ""
    key, base, on = job["key"], job.get("base"), store.autopilot_merge
    if base:
        landing = f"When you are ready for review, the board lands the story on {base} itself; don't do it yourself."
        report_end = f"Don't merge {base} anywhere."
        master = job.get("master") or job.get("of")
        onto = job.get("trunk") or "the trunk"
        if on and lands_on_trunk(store, job):
            landing += (f" Once it has landed there and the story is wholly done, the board tells you to land {base} on "
                        + (f"{onto}, the branch it was cut from." if job.get("trunk") else "the trunk it was cut from."))
            report_end = f"Then stop: the board sends you the step that lands {base} on {onto}; don't merge it before that."
        elif on and board_made(key, base):  # its Trunk line names a branch a repo hasn't
            landing += f" Its Trunk line names {onto}, which isn't a branch in every repo it works in, so landing {base} on it is the person's: say so on your Ready for review line."
        elif on and master and board_made(master, base):
            landing += f" Landing {base} on the trunk comes once every sub-story of {master} is done, and the board sends it to {master}'s session, not yours."
        elif on:
            landing += f" {base} is a Base a person wrote, so landing {base} on the trunk is the person's: say so on your Ready for review line."
        return AUTOPILOT.format(key=key, base=base, anywhere=f"a merge anywhere but {base}", landing=landing, report_end=report_end)
    why = ("autopilot lands on the trunk only a Base it made (autopilot/<key>)" if on
           else "autopilot never merges into the trunk")
    return AUTOPILOT.format(key=key, base="its Base branch", anywhere="any merge", report_end="Don't merge its Base branch anywhere.",
                            landing=f"This story has no Base line, and {why}, so landing it is the person's: say so on your Ready for review line.")


def autopilot_base(store, job, repos) -> list:
    """Cut an autopilot story's Base branch where a repo hasn't it yet, so its sessions are cut from, and
    the board lands them on, that branch and never the trunk (story_trunk). It is cut from the branch the
    story's Trunk line names where the repo has it, else from the repo's trunk, as story_trunk falls back,
    said on the console (and the story isn't landed on the trunk, trunk_missing). The lines to say."""
    base, trunk, said = job.get("base"), job.get("trunk"), []
    if not job.get("autopilot") or not base:
        return said
    for repo in repos:
        if not stores.has_branch(repo.path, base):
            there = trunk and stores.has_branch(repo.path, trunk)
            source = trunk if there else repo.trunk
            run = subprocess.run(["git", "-C", str(repo.path), "branch", base, source], capture_output=True, text=True, timeout=30)
            if trunk and not there:
                said.append(f"{job['key']} is on autopilot, but its Trunk line names {trunk}, which isn't a branch in {repo.name}: "
                            + (f"cut {base} from {repo.trunk}, and landing it is yours" if run.returncode == 0
                               else f"{base} could not be cut from {repo.trunk}: {run.stderr.strip()}"))
            else:
                said.append(f"{job['key']} is on autopilot: cut {base} from {source} in {repo.name}" if run.returncode == 0
                            else f"{job['key']} is on autopilot, but {base} could not be cut from {source} in {repo.name}: {run.stderr.strip()}")
    return said


def onto_autopilot(store, job, by_key: dict):
    """Bring a job onto autopilot when its tile was ticked onto it after the job was made (entered reads the
    tile once). A job not yet cut takes the tile's Base, Trunk and Autopilot lines as entered would. A job
    already cut is brought onto the tile's autopilot/<key> Base (its own or a master's) only when that Base
    would be cut from the branch the story was cut from in every repo (its Trunk line's where the repo has
    it, else the repo's trunk): the Base is cut there where a repo hasn't it, and the story merges onto it.
    One cut from another branch keeps its cut, as a story keeps the base it was cut from, said once. A job
    told to merge or mid-landing is left as it is. What to say, or None."""
    key = job["key"]
    if key not in by_key or job.get("tidy") or job.get("land"):
        return None
    whole = family_text(by_key, key) + "\n" + (by_key[key].get("context") or "")
    if not reader.autopilot(whole):
        return None
    base, trunk = reader.base(whole), reader.trunk(whole)
    cuts = _cuts_of(store, job)
    if not cuts:  # nothing cut yet: the tile's lines as they are now
        if (job.get("base"), job.get("trunk"), job.get("autopilot")) == (base, trunk, True):
            return None
        for field, value in (("base", base), ("trunk", trunk)):
            if value:
                job[field] = value
            else:
                job.pop(field, None)
        job["autopilot"] = True
        return f"{key} is on autopilot now: its session starts on {base or 'the trunk'}"
    if not base or not base.startswith("autopilot/") or all(cut.get("trunk") == base for cut in cuts):
        return None  # a job requeued from paused has the tile's Base already (jobs.requeue), but not its cuts
    sources = []
    for cut in cuts:
        path = repo_path(store, cut)
        source = trunk if trunk and stores.has_branch(path, trunk) else repo_trunk(store, cut)
        if not source or cut.get("trunk") != source:
            held = (f"{key} is on autopilot now, but it was cut from {cut.get('trunk') or 'the trunk'}, not {source or trunk}, "
                    f"in {cut['name']}: it stays on {cut.get('trunk') or 'the trunk'}, and landing it is yours")
            if job.get("autopilot_held") == held:
                return None
            job["autopilot_held"] = held
            return held
        sources.append((cut, path, source))
    made, cut_here = [], []
    for cut, path, source in sources:
        if not stores.has_branch(path, base):
            run = subprocess.run(["git", "-C", str(path), "branch", base, source], capture_output=True, text=True, timeout=30)
            if run.returncode != 0:  # the Base cut in the other repos just now is taken back, so none is left behind
                for there in cut_here:
                    subprocess.run(["git", "-C", str(there), "branch", "-D", base], capture_output=True, text=True, timeout=30)
                held = f"{key} is on autopilot now, but {base} could not be cut from {source} in {cut['name']}: {run.stderr.strip()}"
                if job.get("autopilot_held") == held:
                    return None
                job["autopilot_held"] = held
                return held
            made.append(f"cut {base} from {source} in {cut['name']}")
            cut_here.append(path)
    job["repos"] = [{**cut, "trunk": base} for cut in cuts]
    job["base"] = base
    if trunk:
        job["trunk"] = trunk
    else:
        job.pop("trunk", None)
    job["autopilot"] = True
    job.pop("autopilot_held", None)
    return f"{key} is on autopilot now: " + (", ".join(made) + ", and " if made else "") + f"the story merges onto {base}"


def prompt(store, job, branch_name: str, path: Path, again: bool = False) -> str:
    """What a new session is told. again: an earlier session on this tile can't be resumed,
    and this one takes over from what it left on the tile and the branch; "paused": that
    session was paused (pause) and left a handoff for this one."""
    repos = wanted(store, job) if job.get("want") is not None else []
    start = repos[0] if repos and not repos[0].main else None  # a session that starts outside the main repo
    where = f"the {start.name} repo" if start else "the app"
    home = start or store.main_repo
    trunk = story_trunk(store, home, job) if home else store.trunk
    linked = f" The plans store is linked in at docs/{store.link}." if not start or (
        path / "docs" / store.link).is_symlink() else ""
    if job.get("base") and job["base"] != trunk:  # named on the tile, but that repo hasn't it
        linked = f" Its Base line names {job['base']}, which isn't a branch there, so it was cut from {trunk}." + linked
    tiles = "this tile" if not job.get("with") else f"these tiles ({job['key']} and its sub-stories {', '.join(job['with'])})"
    if job.get("master"):
        tiles = (f"this tile, a sub-story of {job['master']}, whose tile follows it for you to read. Do only {job['key']}: "
                 f"the other sub-stories of {job['master']} have sessions of their own, some at work beside you now")
    elif job.get("context"):
        tiles = (f"this tile, a sub-story of {job['of']}, whose tile follows it for you to read: a design or a decision it "
                 f"links is yours to follow. Do only {job['key']}: {job['of']} isn't in flight")
    told = job.get("text", "") + ("\n" + job["context"] if job.get("context") else "")
    if job.get("decisions"):
        told += f"\n\nThese decisions were made before {job['key']} started. Follow them:\n{job['decisions']}"
    if again:
        why = ("was paused from the board, and wrote what it left on the tile's \"Handoff:\" line before it stopped; "
               "you carry on from there" if again == "paused" else "has closed; it can't be resumed, so you carry on from what it left")
        opening = f"""You are taking over {job['key']} "{job['title']}" on the {store.name} Build board. An earlier Claude session was developing it and {why}.

When it was picked up, {tiles} read as below. The board has moved on since: read the tile as it is now in {store.dir / store.build}, above all its "Handoff:" line and which sub-tasks are ticked.

{told}

You are in that session's git worktree of {where} at {path}, on branch {branch_name} (cut from {trunk}).{linked}

First find where it stopped: `git log {trunk}..HEAD`, `git status` and the tile. Uncommitted changes in the worktree are its unfinished work: read them before you keep or drop them. Then carry on from there; don't redo what is done."""
    else:
        opening = f"""You are picking up {job['key']} "{job['title']}" from the {store.name} Build board: it was just moved to In flight, which is the signal to start developing it.

From {store.dir / store.build}, {tiles}:

{told}

You are in a fresh git worktree of {where} at {path}, on branch {branch_name}, cut from {trunk}.{linked}

Before anything else, check nobody else has this: if the tile already notes a different branch or worktree, or another session is plainly working on it, stop and say so."""
    return f"""{opening}{repos_paragraph(store, job, branch_name, path)}

Follow this repo's CLAUDE.md and the filing rules in the header of {store.build}, the Build board. Read the plan doc the tile links, if it links one.

{handoff(store, job['key'])}{tests_paragraph(job)}{autopilot_paragraph(store, job)}

When every sub-task is ticked and every gate this repo asks for has passed, mark the story ready: add one indented line to the tile, starting `**Ready for review:**`, with the gate results, how many commits are on the branch, and what the reviewer should look at first. That line is what makes the board outline the tile for review; take it off again if you go back to work on the story. Then stop. Don't merge, don't squash, don't push, and don't move the tile to Done: those are the reviewer's to do."""


RESUME = """Your session was stopped or interrupted, and has been restarted from the Build board. Carry on with {key} from where you left off: check `git status` and the tile first, since either may have changed while you were away. Keep the tile's "Handoff:" line current as before."""
PAUSE = """The Pause button on the Build board stopped your session to put {key} aside. A new session will take it over later, perhaps on another day, with only the tile and this branch to go on, so don't start anything new. Finish or undo the step you are on, commit what is worth keeping on this branch, then rewrite the tile's "Handoff:" line in full: what is done, what is uncommitted and why, what comes next, and anything not yet decided. Then stop."""
NUDGE = """You looked stuck, so the Continue button on the Build board stopped your session and started it again. Carry on with {key} from where you left off: check `git status` and the tile first, since you may have been stopped mid-step. If a command hung or you were waiting for an answer, don't wait again: take another way, or say on the tile's "Handoff:" line what you need. Keep the tile's "Handoff:" line current as before."""


PARK = """The Build board parked {key}: its tile is in the Parked column, where the story waits unmerged until it is wanted. This session will be removed once it stops. A new session will take over later, perhaps weeks from now, with only the tile and this branch to go on, and the board keeps the branch rebased on its trunk meanwhile, so don't start anything new. Commit what is finished and safe to keep on this branch, then rewrite the tile's "Handoff:" line in full: what is done, what is left if anything, whether it is ready to merge, and what a merge needs to know. If you were waiting on an answer from the person, put the question in the handoff, as nobody will answer it here. Keep the tile's "Ready for review" line if it has one. Then stop."""


def told_first(store, job, text):
    """What an existing session is told (text; None: RESUME, resume's default), after the line
    saying the boards were renamed when its job started before the store's move (renaming.told),
    and a blank line. text as it is when there is no such line."""
    from . import renaming
    line = renaming.told(store, job)
    if not line:
        return text
    return f"{line}\n\n{text if text is not None else RESUME.format(key=job['key'])}"


def _git(repo: Path, *args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60)


def keep_out(repo: Path, path: Path):
    """Keep a worktree inside the repo out of the repo's git status: when nothing ignores it
    yet, its top folder under the repo (.worktrees) goes into the repo's info/exclude."""
    try:
        rel = Path(path).resolve().relative_to(Path(repo).resolve())
    except ValueError:  # beside the repo, not in it
        return
    if not rel.parts or _git(repo, "check-ignore", "-q", str(rel)).returncode == 0:
        return
    found = _git(repo, "rev-parse", "--git-path", "info/exclude").stdout.strip()
    if not found:
        return
    exclude = Path(repo) / found
    have = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text(have + ("" if not have or have.endswith("\n") else "\n") + f"/{rel.parts[0]}/\n", encoding="utf-8")


def cut_of(store, job, repo):
    """The worktree the job already has in a repo, as a path; None when it has none. A job
    from before several repos has its one worktree in the main repo."""
    for cut in job.get("repos") or []:
        if cut["name"] == repo.name:
            return Path(cut["worktree"])
    return Path(job["worktree"]) if job.get("worktree") and not job.get("repos") and repo.main else None


def link_store(store, repo: Path, path: Path):
    """Link the store into a worktree at docs/<link>, as the repo's own checkout has it (when
    the repo links it and the worktree has nothing there yet)."""
    link, mine = repo / "docs" / store.link, path / "docs" / store.link
    if link.is_symlink() and not mine.exists() and not mine.is_symlink():
        mine.parent.mkdir(parents=True, exist_ok=True)
        mine.symlink_to(os.path.relpath(store.dir, mine.parent))


def prepare(store, job, repo=None, name: str = None) -> tuple:
    """(worktree path, branch): the job's worktree in a repo (default the main one)
    (the one it has already, when that is still there), made if it isn't there yet on the
    branch name (default branch(); cut from the story's trunk, story_trunk), with the store linked in at
    docs/<link> as the repo's own checkout has it."""
    repo = as_story(store, repo or store.main_repo, job)
    own = cut_of(store, job, repo)
    path = own if own and own.is_dir() else worktree(store, job, repo)
    name = name or branch(store, job, repo)
    if not path.exists():
        keep_out(repo.path, path)
        exists = _git(repo.path, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}").returncode == 0
        made = _git(repo.path, "worktree", "add", *([str(path), name] if exists else ["-b", name, str(path), repo.trunk]))
        if made.returncode != 0:
            raise RuntimeError(made.stderr.strip() or "git worktree add failed")
    else:  # picked up before: carry on where its branch is
        name = _git(path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or name
    link_store(store, repo.path, path)
    return path, name


def prepare_all(store, job, repos) -> tuple:
    """([{"name", "worktree", "trunk"}], branch): a worktree in each of repos, all on one
    branch, the first's (its existing branch, when it has one). A repo that can't be cut
    raises RuntimeError("<repo>: <git's error>"); the worktrees already cut stay."""
    cuts, name = [], job.get("branch")
    if not name:  # a story cut before keeps the branch its worktrees are on
        for cut in job.get("repos") or []:
            if Path(cut["worktree"]).is_dir():
                name = _git(cut["worktree"], "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or None
                break
    for repo in repos:
        try:
            path, got = prepare(store, job, repo, name)
            name = name or got
        except RuntimeError as e:
            raise RuntimeError(f"{repo.name}: {e}") from None
        cuts.append({"name": repo.name, "worktree": str(path), "trunk": story_trunk(store, repo, job)})
    return cuts, name


def extra_dirs(store, job) -> list:
    """The worktrees of the repos a job works in now, other than the one its session starts in:
    what the session is given besides its own folder. [] when its repos can't be resolved."""
    cut = {c["name"]: c["worktree"] for c in job.get("repos") or []}
    return [cut[r.name] for r in wanted(store, job) if r.name in cut and cut[r.name] != job.get("worktree")]


def full_id(short: str):
    """A background session's full id, which --resume needs to continue it under its own id."""
    return (agent.known() or {}).get(short)


def _launch(store, job, args, cwd, text: str, extra: dict, dirs=()) -> dict:
    """Start a background session in the store's permission mode, with the board's hooks
    from the store's .claude/settings.json when it has them, and the folders in dirs added
    to what it can work in: the fields to set on the job."""
    hooks = ["--settings", str(store.hooks_file)] if store.hooks_file.is_file() else []
    began = agent.start([*hooks, *args], cwd, store.permission, text, dirs, store_dir=store.dir)
    if "error" in began:
        return {"state": "failed", "error": began["error"], **extra}
    return {"state": "started", "id": began["id"], "session": full_id(began["id"]), **extra}


def _cuts_of(store, job) -> list:
    """The cuts a job has: its repos, else (from before several repos) its one worktree as the main repo's."""
    if job.get("repos"):
        return job["repos"]
    main = store.main_repo
    return [{"name": main.name, "worktree": job["worktree"], "trunk": main.trunk}] if job.get("worktree") and main else []


def repo_path(store, cut):
    """Where git reads a cut's repo: the repo itself when the store knows it, else the cut's worktree,
    which shares its repo's branches (and may be gone once tidied)."""
    repo = store.repo(cut["name"]) if store.repos else None
    return repo.path if repo else cut["worktree"]


def repo_trunk(store, cut):
    """The trunk of the repo a cut is in, as board.json names it (not the branch the cut was taken
    from): what autopilot lands a Base on. None for a repo the store doesn't know."""
    repo = store.repo(cut["name"]) if store.repos else None
    return repo.trunk if repo else (None if store.repos else store.trunk)


def story_trunk(store, repo, job=None, tile_text: str = "") -> str:
    """The branch a story is cut from and merged into in a repo: the one its worktree there was
    cut from (the job's record), else the branch its Base line names (tile_text's, else the
    job's) when the repo has it, else the job's Trunk line's branch when the repo has it, else the
    repo's trunk. An autopilot Base that is gone (the board deletes one once it has landed on the
    trunk, _tidy_base) gives way to the same."""
    trunk = (job or {}).get("trunk")
    fallback = trunk if trunk and stores.has_branch(repo.path, trunk) else repo.trunk
    for cut in _cuts_of(store, job) if job else []:
        if cut["name"] == repo.name and cut.get("trunk"):
            gone = cut["trunk"].startswith("autopilot/") and cut["trunk"] != repo.trunk and not stores.has_branch(repo.path, cut["trunk"])
            return fallback if gone else cut["trunk"]
    base = reader.base(tile_text) or (job or {}).get("base")
    return base if base and stores.has_branch(repo.path, base) else fallback


def as_story(store, repo, job=None, tile_text: str = ""):
    """The repo with the story's own trunk (story_trunk) as its trunk."""
    return replace(repo, trunk=story_trunk(store, repo, job, tile_text))


def start(store, job, again: bool = False, told: str = None) -> dict:
    """Start a new background session for the job. The fields to set on the job: started,
    with the session id, branch and worktree; or failed, with the error. again: it takes over
    from a session that can't be resumed (prompt). told: what it is told after the prompt, after
    a blank line (a reply its old session couldn't take)."""
    repos, error = resolve_repos(store, job.get("want"))
    if error:
        return {"state": "failed", "error": error}
    for line in autopilot_base(store, job, repos):
        log(line)
    try:
        cuts, name = prepare_all(store, job, repos)
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        return {"state": "failed", "error": str(e)}
    path = Path(cuts[0]["worktree"])
    wanted_now = {c["name"] for c in cuts}  # this story's cuts first, then earlier ones it no longer names
    before = _cuts_of(store, job)
    every = cuts + [c for c in before if c["name"] not in wanted_now]
    here = {**job, "worktree": str(path), "repos": every}
    text = prompt(store, here, name, path, again) + (f"\n\n{told}" if told else "")
    return _launch(store, job, session_args(job), path, text,
                   {"branch": name, "worktree": str(path), "repos": every}, extra_dirs(store, here))


def resume(store, job, text: str = None) -> dict:
    """Continue the job's own conversation in the background, under the same session id (a
    copy, with a new id, if the CLI says the old one is still running), on the job's model.
    text: what it is told (default: that it was restarted). Fields as start. Failed, with
    nothing run, when its conversation is gone (agent.resumable)."""
    path = Path(job.get("worktree") or "")
    if not job.get("session") or not path.is_dir():
        return {"state": "failed", "error": "no session or worktree to resume"}
    if not agent.resumable(job["session"]):
        return {"state": "failed", "error": "its conversation is gone"}
    model = ["--model", job["model"]] if job.get("model") else []
    return _launch(store, job, ["--resume", job["session"], *model], path, text or RESUME.format(key=job["key"]), {},
                   extra_dirs(store, job))


SWITCH = """The Build board changed this story's model to {model}, so your session was stopped and restarted on it; a running session can't be told to change model any other way. Carry on with {key} from where you left off: check `git status` and the tile first, in case you were stopped mid-step. Keep the tile's "Handoff:" line current as before."""


def switch(store, job, model: str) -> dict:
    """Move a job's session to another model: stop it if it is at work, then resume the same
    conversation on that model. Fields as start; failed leaves a stopped session to Restart."""
    session = job.get("session") or full_id(job.get("id") or "")
    if not session:
        return {"state": "failed", "error": "its full session id isn't known"}
    try:
        if job["state"] == "started":
            agent.stop(job["id"])
    except (OSError, subprocess.SubprocessError) as e:
        return {"state": "failed", "error": str(e)}
    return resume(store, {**job, "session": session, "model": model},
                  told_first(store, job, SWITCH.format(model=model, key=job["key"])))


REPOS_CHANGED = """The Build board changed this story's repos to {repos}; your session was restarted with them. Your worktrees, all on the branch {branch}:
{lines}

Carry on with {key} from where you left off: check `git status` and the tile first, in case you were stopped mid-step. Commit in each repo's own worktree, never in a repo's own checkout. Keep the tile's "Handoff:" line current as before."""


def switch_repos(store, job, names) -> dict:
    """Move a job's session to the repos its tile names now: stop it if it is at work, cut a
    worktree in each new repo, then resume the same conversation with them added. When the
    starting repo changes, a new session takes over there instead. Every worktree ever cut
    stays on job["repos"]. Fields as start; failed leaves a stopped session to Restart."""
    repos, error = resolve_repos(store, names)
    if error:
        return {"state": "failed", "error": error}
    job = {**job, "repos": _cuts_of(store, job)}
    here = next((c["name"] for c in job.get("repos") or [] if c["worktree"] == job.get("worktree")), None)
    session = job.get("session") or full_id(job.get("id") or "")
    moved_start = here is not None and here.lower() != repos[0].name.lower()
    if not moved_start and not session:
        return {"state": "failed", "error": "its full session id isn't known"}
    try:
        if job["state"] == "started":
            agent.stop(job["id"])
    except (OSError, subprocess.SubprocessError) as e:
        return {"state": "failed", "error": str(e)}
    wants = {**job, "want": names}
    if moved_start:  # the old session can't work from another folder: a new one takes over
        return start(store, wants, again=True)
    return _add_repos(store, wants, repos, session)


def _add_repos(store, job, repos, session) -> dict:
    """Cut a worktree in each of repos the job hasn't one in, and resume its conversation with
    them added (a stopped session: the caller stops a running one). Fields as start."""
    try:
        cuts, name = prepare_all(store, job, repos)
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        return {"state": "failed", "error": str(e)}
    cut_now = {c["name"] for c in cuts}
    every = cuts + [c for c in job["repos"] if c["name"] not in cut_now]
    lines = "\n".join(f"- {c['name']}: {c['worktree']}" for c in cuts)
    text = REPOS_CHANGED.format(repos=", ".join(c["name"] for c in cuts), branch=name, lines=lines, key=job["key"])
    if job.get("model_was") and job.get("model") and job["model_was"] != job["model"]:
        text += f" Your model is now {job['model']} too."
    return {**resume(store, {**job, "session": session, "repos": every}, told_first(store, job, text)), "repos": every, "branch": name}


def session_screen(sid: str) -> str:
    """The last words on a session's screen (agent.screen_tail), by id; "" when its output
    can't be read."""
    output = agent.logs(sid)
    return "" if output is None else agent.screen_tail(output)


def idle_reason(sid: str):
    """Why an idle session waits for input (agent.waiting_for), by id; None when its output
    can't be read."""
    output = agent.logs(sid)
    return None if output is None else agent.waiting_for(output)


# ---------- the sessions adapter ----------
class Sessions:
    """What pickup does outside the ledger, as one object: start a session for a job (cutting
    its worktrees), resume it, switch it to another model, reroute it onto other repos, stop
    it, list the sessions there are (sessions: {id: "busy", "idle" or "waiting"}, None when
    they can't be listed), ask why an idle one waits (why), its full id (full_id), the last
    words on its screen (screen), retire it (archiving), say whether it is known to be off the list after removing it (removed:
    what a parked story's session gets), announce a started one on its tile, and the time
    (now). This one runs the agent (agent.py); the tests' Fake is the other. Any effect can be
    given in its place: serve's is Sessions(announce=note_session), which writes each session
    started into its tile. This one alone announces nothing."""

    EFFECTS = ("start", "resume", "switch", "reroute", "stop", "sessions", "why", "full_id", "screen", "retire", "removed", "announce", "now")

    def __init__(self, **effects):
        for name, effect in effects.items():
            if name not in self.EFFECTS:
                raise TypeError(f"a sessions adapter has no {name!r}: it has {', '.join(self.EFFECTS)}")
            setattr(self, name, effect)

    def start(self, store, job, again=False, told=None) -> dict:
        return start(store, job, again, told)

    def resume(self, store, job, text: str = None) -> dict:
        return resume(store, job, text)

    def switch(self, store, job, model: str) -> dict:
        return switch(store, job, model)

    def reroute(self, store, job, names) -> dict:
        return switch_repos(store, job, names)

    def stop(self, sid: str):
        return agent.stop(sid)

    def sessions(self):
        return agent.sessions()

    def why(self, sid: str):
        return idle_reason(sid)

    def full_id(self, short: str):
        return full_id(short)

    def screen(self, sid: str) -> str:
        return session_screen(sid)

    def retire(self, sid: str) -> bool:
        return retire(sid)

    def removed(self, sid: str) -> bool:
        return removed(sid)

    def announce(self, store, job):
        """Nothing: the server's adapter writes the session into its tile (serve.note_session)."""

    def now(self) -> float:
        return time.time()


SESSIONS = Sessions()  # the real one, announcing nothing: what the CLI and the tests' defaults use


# ---------- the queue ----------
def log(message: str):
    """A line on the board server's console."""
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} pickup: {message}", flush=True)


def _say(line):
    """A transition's line on the console, when it has one (jobs: None is nothing to say)."""
    if line:
        log(line)


def _report(store, job, line, sessions):
    """Say on the console how a launch went (line: jobs.begin's), and announce a session that
    did start (sessions.announce: the server writes it into the tile)."""
    log(line)
    if job["state"] != "started":
        return
    try:
        sessions.announce(store, job)
    except Exception as e:  # the session is running either way
            log(f"{job['key']}: its session could not be written to the tile: {e}")


def _revived(store, jobs, tile, at):
    """Give a parked tile its job back: the latest ended one with a session id is revived as
    gone (lost) and parked, and moved last; a tile with none but a session line that names a
    branch and worktrees gets a job built from that line, marked "adopted": its session is not
    one the board started, so parking never stops or removes it. Nothing for a tile with neither.
    The line to say, or None."""
    found = tile_cuts(store, tile["text"])
    if found is None or not found[0]:
        return None
    key = tile["key"]
    had = next((j for j in reversed(jobs) if j["key"] == key and j.get("id")), None)
    if had is not None and had["state"] == "ended":
        said = ledger.revive(had)
        jobs.remove(had)
        jobs.append(had)
        return said or f"{key} is parked: its session {had['id']} is kept as gone"
    cuts = [{"name": name, "worktree": str(path), "trunk": story_trunk(store, repo, None, tile["text"])}
            for name, repo, path in found[1] if repo and path]
    if not cuts:
        return None
    jobs.append({"key": key, "title": tile["title"], "id": reader.session(tile["text"]).id, "branch": found[0],
                 "worktree": cuts[0]["worktree"], "repos": cuts, "state": "lost", "parked": True, "adopted": True, "at": int(at)})
    return f"{key} is parked: its session, which the board didn't start, is left as it is"


def _begin(store, job, sessions, at):
    """Start a waiting job. One that was paused and came back to In flight (again: "paused")
    is taken over by a new session from its handoff."""
    again = job.pop("again", None)
    launched = sessions.start(store, job, again) if again else sessions.start(store, job)
    _report(store, job, ledger.begin(job, launched, at, "taken over from its handoff by a new session" if again else "picked up"), sessions)


def tick(store, tiles, *, parked=(), sessions: Sessions = SESSIONS, snap=None) -> dict:
    """One look at the board. tiles: the In flight tiles now. Queues the ones that arrived (a
    paused one, to be taken over from its handoff), drops a waiting one that left again or
    became blocked (a paused one goes back to paused), pauses a session at work whose tile left In flight, as
    the Pause button does (not one told to merge, which moves its own tile to Done), notes each session as at work, idle or lost, moves a
    session whose tile changed model onto that model or repos onto those repos, and starts the oldest waiting job if
    no session is at work, and moves each master's merge run on (_advance_merges). parked: the tiles in the Parked
    columns now (tiles.Snapshot.parked). A story there keeps its job, marked parked: a session at work or idle is stopped and
    resumed once, told to write its handoff (PARK), and once it stops the story is paused and its session removed
    (retire, once, marked "retired"); one that is gone is paused at once, and one told to merge is left to finish.
    A session a reply started on a parked story that stops is paused and removed the same way, unless it waits for the
    person (a question, an error), when it stays idle. No session is ever started for a parked tile, and a parked job
    holds no slot. A parked tile whose job ended gets it back, gone (lost) and paused at once (and its session removed, unless
    another job has that id), so a reply takes it over; one that has none but names a session and worktree on its tile gets
    one the same way, marked "adopted", whose session the board didn't start and never stops or removes. A tile that opts
    out of pickup (No pickup, a task) gets no job in Parked, and its session is left alone. The mark goes
    when the tile is back in In flight or has left Parked. No session is started or resumed in a
    story's worktrees while its branch is being rebased (ledger.rebasing): that waits for a later look. sessions: what it does to them
    (Sessions; the server's announces each start on its tile). snap: the tiles.Snapshot the tiles came from, which
    says whether a merged sub-story reached Done (read from disk when a run needs it and none is given).
    Returns the state."""
    now = sessions.now
    with ledger.Ledger(store).change() as state:
        jobs = state["jobs"]
        by_key = {t["key"]: t for t in tiles}
        # A tile that says No pickup isn't counted as seen, so it is picked up once the words go.
        live = {j["key"] for j in jobs if j["state"] in KEPT}
        # A task is left alone the same way, and for good: no session is ever started for it.
        tasks = {k for k in by_key if is_task(by_key, k)}
        held = [k for k in by_key if k not in live and (reader.opted_out(family_text(by_key, k)) or k in tasks)]
        for k in held:
            if k not in state.get("held", []):
                log(f"{k} is in flight but is a task: left alone" if k in tasks
                    else f"{k} is in flight but says No pickup: left alone until those words go")
        state["held"] = held
        # A tile blocked by tiles not yet done is left alone the same way, until they are.
        # A paused job's tile that comes back blocked waits too, to be taken over once it is not.
        # One paused in place (its tile never left In flight) stays paused until Continue, whatever blocks it.
        # A queued job is not at work: its tile, once blocked, gives up its place in the queue (below).
        seen = state["inflight"]
        at_work = {j["key"] for j in jobs if j["state"] in TRACKED or (j["state"] == "paused" and (seen is None or j["key"] in seen))}
        blocked = {k: by_key[k]["blocked"] for k in by_key if by_key[k].get("blocked") and k not in at_work and k not in held}
        for k, by in blocked.items():
            if k not in state.get("blocked", {}):
                log(f"{k} is in flight but blocked by {joined(by)}: left alone until {'it is' if len(by) == 1 else 'they are'} done")
        state["blocked"] = blocked
        keys = [k for k in by_key if k not in held and k not in blocked]
        # A master with sub-stories in flight is an umbrella and gets no session (entered). Once
        # the last of them has left, it is picked up as if it had just landed, as at the server's start (adopt).
        parents = {t.get("parent") for t in tiles}
        umbrellas = [k for k in keys if k in parents]
        freed = [k for k in state.get("umbrellas", []) if k in keys and k not in umbrellas]
        state["umbrellas"] = umbrellas
        if state["inflight"] is None:  # the first look: what is in flight already is someone's
            state["inflight"] = keys
            return state
        parked_keys = {t["key"] for t in parked}
        for j in jobs:  # a tile back in In flight, or out of Parked, takes the mark off its job (and the note it couldn't be parked)
            if (j.get("parked") or j.get("stuck")) and (j["key"] in by_key or j["key"] not in parked_keys):
                ledger.unpark(j)
        state["inflight"] = [k for k in state["inflight"] if k not in freed]
        # One tile, one session: a tile that already has a session (at work, idle or lost) or
        # a place in the queue isn't picked up again (jobs.queue), however it came to look newly arrived.
        for job in entered(state["inflight"], tiles, store.sessions):
            mine = next((j for j in reversed(jobs) if j["key"] == job["key"]), None)
            if mine and mine["state"] == "paused":  # back from where it was paused: a new session takes over in turn
                _say(ledger.requeue(state, mine, now(), tile=job))
            else:
                want = reader.repos(job["text"])
                _say(ledger.queue(state, {**job, "model": model_for(store, job["text"]), **({"want": want} if want is not None else {})}, now()))
        for j in [j for j in jobs if j["state"] == "waiting" and j["key"] not in by_key]:
            _say(ledger.unqueue(state, j))
        # A queued job whose tile became blocked leaves the queue as if its tile had left In
        # flight (a take-over goes back to paused, and is queued again once unblocked); the
        # blocked line above has said why.
        for j in [j for j in jobs if j["state"] == "waiting" and j["key"] in blocked]:
            ledger.unqueue(state, j)
        # So does one whose tile became a task (a session at work carries on).
        for j in [j for j in jobs if j["state"] == "waiting" and j["key"] in tasks]:
            ledger.unqueue(state, j)
        state["inflight"] = keys
        # A parked tile whose story has a session on it and no job: its session is kept as gone. One that
        # opts out of pickup (No pickup, a task) gets no job, and its session is left alone.
        around = {**{t["key"]: t for t in parked}, **by_key}
        for t in parked:
            if t["key"] not in by_key and not any(j["key"] == t["key"] and j["state"] in KEPT for j in jobs):
                if not (reader.opted_out(family_text(around, t["key"])) or is_task(around, t["key"])):
                    _say(_revived(store, jobs, t, now()))
        waiting = [j for j in jobs if j["state"] == "waiting"]
        latest = {j["key"]: j for j in jobs}
        for j in jobs:  # a paused story whose tile was parked is marked parked, once it is paused
            if j["state"] == "paused" and j["key"] in parked_keys and j["key"] not in by_key and latest[j["key"]] is j:
                _say(ledger.park(j))
        texts = {t["key"]: t["text"] for t in tiles}
        for j in jobs:  # a tile whose session wrote "Ready for review" on it
            if j["state"] in TRACKED and j["key"] in texts:
                _say(ledger.mark_ready(j, reader.ready(texts[j["key"]])))
        for j in jobs:  # a tile ticked onto autopilot after its job was made
            if j["state"] in KEPT and j["key"] in by_key and latest[j["key"]] is j and not j.get("parked") and not ledger.rebasing(state, j["key"]):
                _say(onto_autopilot(store, j, by_key))

        def closed_early(j):
            """ "ended" on a tile still in flight: how the first version of pickup left a stopped session."""
            return j["state"] == "ended" and j["key"] in by_key and latest[j["key"]] is j and bool(j.get("id"))

        tracked = [j for j in jobs if j["state"] in TRACKED or closed_early(j)]
        by_key = {t["key"]: t for t in tiles}
        for j in jobs:  # a failed start takes the tile's repos as they are now, so Retry tries those
            if j["state"] == "failed" and j["key"] in by_key and latest[j["key"]] is j:
                _rerepo(store, j, reader.repos(family_text(by_key, j["key"])), sessions, now())
        if waiting or tracked:
            there = sessions.sessions()
            if there is not None:
                for j in tracked:
                    seen, here = there.get(j.get("id")), j["key"] in by_key
                    if j["key"] in parked_keys and not here:
                        fresh = not j.get("parked")
                        if fresh and ledger.parks_with_handoff(j, seen, now()):
                            if ledger.rebasing(state, j["key"]):  # no session is resumed there now: parked at a later look
                                continue
                            said = ledger.park(j)  # idle or gone ones need the mark to be paused at once
                            if _pause(store, j, sessions, now(), "its tile was parked", PARK, say=not j.get("stuck")):
                                j.pop("stuck", None)
                                _say(said)
                            else:
                                ledger.unpark(j)  # it couldn't be stopped: tried again at the next look
                                j["stuck"] = True
                            continue
                        _say(ledger.park(j))
                        here = True
                        said = ledger.saw(j, seen, here, now(), sessions.why)
                        _say(said)
                        if j["state"] in ("idle", "lost") and not j.get("waiting") and (seen is not None or j["state"] == "lost"):
                            _say(ledger.paused(j, ": its tile is parked, and its session is left as it is" if j.get("adopted")
                                               else ": its tile is parked, so its handoff is on the tile"))
                        continue
                    elif ledger.pauses_on_leaving(j, seen, here, now()):
                        _pause(store, j, sessions, now(), "its tile left In flight")  # as the Pause button does
                        continue
                    _say(ledger.saw(j, seen, here, now(), sessions.why))
                for j in [*tracked, *waiting]:
                    if j["key"] in by_key and j["state"] in ("waiting", *TRACKED) and not j.get("pausing") and not ledger.rebasing(state, j["key"]):
                        text, was = family_text(by_key, j["key"]), j.get("model")
                        names = reader.repos(text)
                        # a session that is moved onto other repos is restarted once, on the new model too
                        _remodel(store, j, model_for(store, text), sessions, now(), defer=_moves(store, j, names))
                        _rerepo(store, j, names, sessions, now(), was)
                live = [j for j in tracked if j["state"] == "started" and not j.get("parked") and j["key"] not in parked_keys]  # a parked story at work holds no slot
                # In turn: a tile on its own starts while fewer sessions than the store's "parallel"
                # (default 1) are at work, a master's sub-story while fewer than its limit are. A start that fails lets the next one go.
                # One whose branch is being rebased keeps its place and starts at a later look.
                turn = [j for j in waiting if not ledger.rebasing(state, j["key"])]
                while turn and len(live) < turn[0].get("limit", store.parallel):
                    job = turn.pop(0)
                    _begin(store, job, sessions, now())
                    live += [job] if job["state"] == "started" else []
                for j in turn:
                    if j.get("behind") != live[0]["key"]:
                        j["behind"] = live[0]["key"]
                        log(f"{j['key']} \"{j['title']}\" queued behind {j['behind']}")
        for j in jobs:  # a paused story is taken over on the model and repos its tile says now
            if j["state"] == "paused" and j["key"] in by_key and latest[j["key"]] is j:
                text = family_text(by_key, j["key"])
                j["model"], names = model_for(store, text), reader.repos(text)
                if names is None:
                    j.pop("want", None)
                else:
                    j["want"] = names
        for j in jobs:  # a parked story at rest is paused with its handoff and has no session: remove it, if the board started it
            if (j["state"] == "paused" and j.get("parked") and not j.get("retired") and not j.get("adopted") and j["key"] in parked_keys
                    and latest[j["key"]] is j and j.get("id")):
                gone, why = True, ""
                for sid in [*j.get("earlier", ()), j["id"]]:  # the sessions it replaced go first, so retired means none is left
                    other = next((o for o in jobs if o["state"] in KEPT and o["key"] != j["key"] and o.get("id") == sid), None)
                    try:
                        if other is not None:
                            gone, why = False, f"{other['key']} has that session too"
                        else:
                            gone, why = sessions.removed(sid), "it is still on the agent's list, or the list can't be read"
                    except (OSError, subprocess.SubprocessError) as e:
                        gone, why = False, str(e)
                    if not gone:
                        break
                    if sid != j["id"]:
                        j["earlier"] = [e for e in j["earlier"] if e != sid]
                if not j.get("earlier"):
                    j.pop("earlier", None)
                if gone:
                    j["retired"] = True
                    j.pop("unremoved", None)
                elif j.get("unremoved") != why:  # said once, until the reason changes
                    j["unremoved"] = why
                    log(f"{j['key']} session {sid} could not be removed, tried again at the next look: {why}")
        _advance_merges(store, state, by_key, sessions, snap)
        return state


def _remodel(store, job, model: str, sessions, at, defer=False):
    """Bring a job in line with the model its tile asks for now. A session at work or idle is
    stopped and resumed on it; a queued or lost one just starts on it when it next starts."""
    was = job.get("model")
    if was == model:
        return
    job["model"] = model
    if was is None:  # a job from before the board chose models: nothing changed on the tile
        return
    if job["state"] not in ("started", "idle"):
        log(f"{job['key']} will run on {model}, not {was}, when its session starts")
        return
    if defer:  # the repos change too: that restart resumes on the new model
        return
    moved = sessions.switch(store, job, model)
    if moved["state"] == "started":
        _report(store, job, ledger.begin(job, moved, at, f"switched from {was} to {model}"), sessions)
    else:
        log(f"{job['key']} session {job.get('id')} could not be switched to {model}: {moved.get('error')}. Continue it from its tile")


def _folded(store, names):
    """The names of the repos a Repos line means, case-folded, in order: None and the main repo
    alone are the same. The line as written when it doesn't resolve."""
    repos, error = resolve_repos(store, names)
    return [n.lower() for n in names or []] if error else [r.name.lower() for r in repos if r]


def _moves(store, job, names) -> bool:
    """True when a session at work or idle has to be moved onto the repos names (_rerepo)."""
    return (job["state"] in ("started", "idle") and names != job.get("want")
            and _folded(store, names) != _folded(store, job.get("want")) and not resolve_repos(store, names)[1])


def _rerepo(store, job, names, sessions, at, model_was=None):
    """Bring a job in line with the repos its tile names now (names: reader.repos). A session at
    work or idle is moved onto them (sessions.reroute); a queued, lost or failed one just takes them
    and starts with them. A line that doesn't resolve moves no session: it is said once."""
    if names == job.get("want") or _folded(store, names) == _folded(store, job.get("want")):
        job.pop("repos_error", None)
        return
    moving = job["state"] in ("started", "idle")
    repos, error = resolve_repos(store, names)
    if moving and error:
        if job.get("repos_error") != error:
            job["repos_error"] = error
            log(f"{job['key']} keeps its repos: its tile's Repos line doesn't work: {error}")
        return
    old = job.get("want")
    job.pop("repos_error", None)
    if names is None:
        job.pop("want", None)
    else:
        job["want"] = names
    if not moving:
        log(f"{job['key']} will work in {', '.join(names or ['the main repo'])} when its session starts")
        return
    moved = sessions.reroute(store, {**job, "want": old, "model_was": model_was}, names)
    if moved["state"] == "started":
        _report(store, job, ledger.begin(job, moved, at, f"repos changed to {', '.join(r.name for r in repos)}"), sessions)
    else:
        log(f"{job['key']} session {job.get('id')} could not be moved to {', '.join(names or ['the main repo'])}: {moved.get('error')}. Continue it from its tile")


def rebasing_why(state, key: str):
    """Why nothing may start or resume the story's session now, when its branch is being rebased
    (ledger.rebasing); else None. state: the ledger's."""
    if ledger.rebasing(state, key):
        return f"{key}'s branch is being rebased: try again in a moment"
    return None


def _being_rebased(state, key: str) -> bool:
    """Whether the story's branch is being rebased (ledger.rebasing), said on the console when it is:
    a button that would start or resume its session is refused until the rebase is done."""
    why = rebasing_why(state, key)
    if why:
        log(why)
    return bool(why)


def start_now(store, key: str, *, sessions: Sessions = SESSIONS) -> bool:
    """Start a waiting job although a session is at work: the page asked, and was told yes. Not a
    parked one: its tile is in Parked; nor one whose branch is being rebased (said on the console)."""
    with ledger.Ledger(store).change() as state:
        job = next((j for j in state["jobs"] if j["key"] == key and j["state"] == "waiting" and not j.get("parked")), None)
        if job is None or _being_rebased(state, key):
            return False
        _begin(store, job, sessions, sessions.now())
        return True


def pause(store, key: str, *, sessions: Sessions = SESSIONS) -> bool:
    """The Pause button: put a story aside. Its session, at work, is stopped and resumed once,
    told to write a full handoff on the tile and stop (PAUSE); it is "pausing" until it stops,
    then paused (jobs.saw): its tile stays in In flight but gives up its place, and Continue
    (restart, nudge) has a new session take over from the tile. One that can't be resumed for
    the handoff is paused at once, with the Handoff line the tile has; Pause again while it
    writes the handoff (Pause now) stops it there. False when the tile has no session at work,
    or it couldn't be stopped. Not a parked story (its tile is in Parked, where tick pauses it with PARK) unless its handoff turn is going: Pause now stops it there."""
    with ledger.Ledger(store).change() as state:
        job = next((j for j in reversed(state["jobs"]) if j["key"] == key), None)
        if job is None or job["state"] != "started" or not job.get("id") or (job.get("parked") and not job.get("pausing")):
            return False
        if job.get("pausing"):  # it hangs on its handoff: Pause now stops it, with the Handoff line the tile has
            try:
                sessions.stop(job["id"])
            except (OSError, subprocess.SubprocessError) as e:
                log(f"{key} session {job['id']} could not be stopped: {e}")
                return False
            log(ledger.paused(job, ": stopped before it finished its handoff"))
            return True
        if not job.get("session"):  # started before the board kept the full id
            job["session"] = sessions.full_id(job["id"])
        if not _pause(store, job, sessions, sessions.now(), "Pause on its tile"):
            return False
        return True


def requeue(store, key: str, *, sessions: Sessions = SESSIONS) -> bool:
    """The Queue button on a paused story: back of the queue, to be taken over from its handoff
    by a new session when its turn comes (as moving it out of In flight and back does), where
    Continue starts that session at once. False when the tile has no paused job."""
    with ledger.Ledger(store).change() as state:
        jobs = state["jobs"]
        job = next((j for j in reversed(jobs) if j["key"] == key), None)
        if job is None or job["state"] != "paused" or job.get("parked"):
            return False
        log(ledger.requeue(state, job, sessions.now()))
        return True


def _pause(store, job, sessions, at, why: str, prompt: str = PAUSE, say: bool = True) -> bool:
    """Stop the job's session, at work or idle, and resume it once told to write its handoff and
    stop (prompt: PAUSE, or PARK for a story whose tile was parked): it is "pausing" until
    jobs.saw sees it stop. Paused at once when it can't be resumed. False when it couldn't be
    stopped. why: what paused it, for the console. say: whether to log that it couldn't be stopped."""
    key = job["key"]
    try:
        sessions.stop(job["id"])
    except (OSError, subprocess.SubprocessError) as e:
        if say:
            log(f"{key} session {job['id']} could not be stopped to pause it ({why}): {e}")
        return False
    job.pop("waiting", None)
    told = sessions.resume(store, job, told_first(store, job, prompt.format(key=key))) if job.get("session") else {"state": "failed"}
    if told["state"] == "started":
        _report(store, job, ledger.begin(job, told, at, f"paused ({why}): told to write its handoff and stop"), sessions)
        ledger.pausing(job)
    else:
        log(ledger.paused(job, f" ({why}); it couldn't be told to write a handoff: {told.get('error') or 'not resumed'}"))
    return True


# ---------- replying from the board ----------
STEPS = ("squash", "merge", "push")  # what a review reply may ask for, in the order they are done
CLOSE = "close"  # a review reply for a story with nothing to merge (nothing_to_merge): it is closed instead, alone
ACTIONS = (*STEPS, CLOSE)  # what a reply may ask for
# Told with every reply, whatever the store's own rules say: work after the sub-tasks are ticked still shows on the tile.
RERUN = ("If you run tests or gates for this, that run is a sub-task on the tile: before you start it, untick its Gates sub-task "
         "or add a new unticked one saying what runs, and tick it only when it has passed.")


def still_to_merge(store, job, snap):
    """The other sub-stories of a job's master that aren't done yet, by key, from the
    snapshot of the board's files (tiles.Snapshot): [] when the job's is the last of them. A
    tile with sub-stories of its own is an umbrella, never merged itself, so it isn't counted.
    None when the job isn't a sub-story, or there is no snapshot to go by."""
    master = job.get("master") or job.get("of")
    if not master or snap is None:
        return None
    index = snap.index()
    umbrellas = {t.get("parent") for t in index.values()}
    return sorted((k for k, t in index.items() if k != job["key"] and k not in umbrellas and not t["done"]
                   and master in reader.climb(snap.parent, k)),
                  key=store.num)


CLOSES = ("""Then, if nothing on the story is outstanding (every sub-task is ticked and every step above went through), close it: """
          """move the tile to the top of Done (the board's column for finished stories) by running `kandalf move KEY COLUMN` with the tile's key and that column's name, """
          """never by cutting and pasting it with a script or an edit of your own (a cut that runs to the next tile takes the column heading between them along, """
          """and every tile under that heading changes column). Then give the tile whatever the header of the Build board asks of """
          """a closed story. If anything is outstanding, leave the tile where it is and say what on its "Handoff:" line. Then stop.""")


def nothing_to_merge(store, job) -> bool:
    """True when a story's branch has no commits beyond its trunk and nothing uncommitted, in every
    repo it works in: its review has nothing to squash, merge or push (a master whose sub-stories
    did the work). False when a worktree isn't there to look at."""
    cuts = _cuts_of(store, job)
    for cut in cuts:
        facts = git_facts(cut["worktree"], cut.get("trunk") or store.trunk)
        if facts is None or facts["ahead"] or facts["dirty"]:
            return False
    return bool(cuts)


def landing_steps(store, job, cuts, snap) -> dict:
    """The steps that land a job's Base on the trunk it was cut from (autopilot's, lands_on_trunk), by
    name, in the order they are done: a rebase onto the trunk; a squash into one commit carrying the
    key, if the store's "autopilotSquash" says; the full suite, if full_suite_on_merge says; the trunk
    fast-forwarded; and the trunk pushed, if "autopilotPush" says. In every repo the story works in,
    each against its own trunk (land_trunk: the story's Trunk line's, else the repo's). snap: the tiles.Snapshot, for the sub-stories the squashed
    commit names."""
    key, base = job["key"], job["base"]
    trunks = [(c, land_trunk(store, job, c) or store.trunk) for c in cuts]
    if len(trunks) > 1:
        trunk, ref, tier = "its repo's trunk", "<trunk>", "every test tier each repo has"
        which = " (in each repo its own: " + ", ".join(f"{c['name']} {t}" for c, t in trunks) + ")"
        subtasks = ", ".join(f"`- [ ] **Full suite** on {c['name']} {t}`" for c, t in trunks)
    else:
        trunk = ref = trunks[0][1] if trunks else store.trunk
        which, tier, subtasks = "", "every test tier this repo has", f"`- [ ] **Full suite** on {trunk}`"
    subs = sorted((k for k, t in (snap.index() if snap is not None else {}).items() if t.get("parent") == key), key=store.num)
    body = (f"its body listing the sub-stories it brings, by key ({joined(subs)})" if subs
            else "its body saying what the commits it replaces did")
    steps = {"land": (f"Land {base} on {trunk}{which}, the branch it was cut from: in your worktree, switch to {base} (no other "
                      f"worktree has it checked out) and rebase it onto {trunk}. If that conflicts, `git rebase --abort`, leave "
                      f"{base} as it was, and stop.")}
    if store.autopilot_squash:
        steps["land_squash"] = (f"Squash the commits {base} has beyond {trunk} (from `git merge-base {ref} {base}`) into one, "
                                f"its subject carrying {key}, {body}.")
    if full_suite_on_merge(store, key, snap):
        steps["land_suite"] = (f"Run the full suite on {base}, {tier}: it checks what lands on {trunk}. Skip it only if the rebase "
                               f"left {base} where it was and the full suite has already passed on that commit. It is a sub-task on "
                               f"{key}'s tile: add {subtasks} there before you start, and tick {'each' if len(trunks) > 1 else 'it'} "
                               f"when it has passed. If it fails, stop before any step after it and say what failed on that line "
                               f"and on this tile's \"Handoff:\" line.")
    steps["land_ff"] = (f"Fast-forward {trunk} to {base}, so there is no merge commit: where {trunk} is checked out, "
                        f"`git merge --ff-only {base}` there, and if that checkout has uncommitted changes, stop and say so. "
                        f"Then switch your worktree back to {job.get('branch') or 'your own branch'}, so {base} isn't left checked out.")
    if store.autopilot_push:
        steps["land_push"] = f"Then push {trunk}."
    return steps


def reply_text(store, job, text: str, actions=(), interrupted: bool = False, snap=None, land: bool = False) -> str:
    """What a reply from the board tells the session: the words typed, then the review steps
    ticked (STEPS, done in that order, in every repo the story works in), which its rules leave
    to the reviewer. The go-ahead is for those steps only; a reply without steps withholds them.
    A merge closes the story: with nothing outstanding, the session moves its tile to Done.
    Every reply says a run of tests is an unticked sub-task while it runs (RERUN).
    interrupted: the session was at work and was stopped mid-step to take the message.
    snap: the tiles.Snapshot of the board's files, for the "Tests:" lines and the sub-stories still to merge.
    A merge runs the full suite on the trunk after it (in each repo, on its own trunk) when the
    store's "fullSuiteOnMerge" or the nearest "Tests: full" line asks (full_suite_on_merge). A
    sub-story's merge does so only if it is the last of its master's sub-stories
    (still_to_merge), and says the suite waits if it isn't. A master only in the archive counts as
    none: the story's own tile owns the suite.
    land: autopilot's landing of the story's Base on the trunk follows (landing_steps), after the merge
    if there is one, and closes the story as a merge does; the full suite then runs in the landing,
    on what lands on the trunk, not after the merge."""
    key = job["key"]
    said = f"The person on the Build board has replied about {key}" + (":\n\n" + text if text else ".")
    if interrupted:
        return (f"You were interrupted: the person on the Build board stopped your session with a message about {key}:\n\n{text}\n\n"
                "Act on it, then carry on with the story from where you were: check `git status` and the tile first, since you were "
                "stopped mid-step. Keep the tile's \"Handoff:\" line current. " + RERUN + " Don't squash, merge or push: those stay with the reviewer.")
    if CLOSE in actions:
        return (f"{said}\n\nThere is nothing to merge: the story's branch has no commits beyond its trunk and nothing uncommitted, "
                "in every repo it works in. Don't squash, merge or push. Take the \"Ready for review\" line off the tile and say on "
                "its \"Handoff:\" line that there was nothing to merge. " + CLOSES)
    if not actions and not land:
        back = (" If it sends you back to work on the story, take the tile's \"Ready for review\" line off while you work and put it back when you are done."
                if job.get("ready") else "")
        return (f"{said}\n\nAct on it.{back} Keep the tile's \"Handoff:\" line current. {RERUN} "
                "Don't squash, merge or push: those stay with the reviewer, whatever an earlier reply allowed.")
    cuts = _cuts_of(store, job)
    if len(cuts) > 1 and land:  # each repo's cut is from Base, and Base lands on that repo's own trunk
        trunk = ref = job["base"]
        where = ("Do each step in every repo this story works in: "
                 + ", ".join(f"{c['name']} (Base {job['base']}, trunk {land_trunk(store, job, c) or store.trunk}, worktree {c['worktree']})"
                             for c in cuts) + ".\n\n")
    elif len(cuts) > 1:
        trunk, ref = "the trunk", "<trunk>"
        where = ("Do each step in every repo this story works in, each against its own trunk: "
                 + ", ".join(f"{c['name']} (trunk {c.get('trunk') or store.trunk}, worktree {c['worktree']})" for c in cuts) + ".\n\n")
    else:
        trunk = ref = (cuts[0].get("trunk") if cuts else None) or store.trunk
        where = ""
    steps = {
        "squash": (f"Rebase the branch onto {trunk}, then squash the commits it has beyond {trunk} (from `git merge-base {ref} HEAD`) "
                   f"into one, its subject carrying {key}. Never squash against an older {trunk}: that would undo newer work on it."),
        "merge": (f"Merge it: rebase it onto {trunk} again if {trunk} has moved, and fast-forward {trunk} to it, so there is no merge commit: "
                  f"where {trunk} is checked out, `git merge --ff-only <branch>` there, and if that checkout has uncommitted changes, stop and say so."),
        "push": f"Then push {trunk}." if "merge" in actions else f"Push the branch {job.get('branch') or 'you are on'} to its remote.",
    }
    order = [s for s in STEPS if s in actions]
    master = job.get("master") or job.get("of")
    if master and snap is not None and snap.index().get(master, {}).get("file") == reader.ARCHIVE_LOG:
        master = None  # an archived master has no tile on the board to put the suite on
    waits = ""
    if "merge" in actions and full_suite_on_merge(store, key, snap):
        owner = master or key  # the tile the suite sub-task goes on
        if len(cuts) > 1:
            where_run = "in each repo this story works in, on its own trunk (" + ", ".join(f"{c['name']} {c.get('trunk') or store.trunk}" for c in cuts) + ")"
            subtasks = ", ".join(f"`- [ ] **Full suite** on {c['name']} {c.get('trunk') or store.trunk}`" for c in cuts)
            tier, tip = "every test tier each repo has", "in each worktree the merge left at its trunk's tip"
        else:
            where_run, subtasks = f"on {trunk}", f"`- [ ] **Full suite** on {trunk}`"
            tier, tip = "every test tier this repo has", f"in the worktree the merge left at {trunk}'s tip"
        why = (f"{master}'s sub-stories each ran only their own tests, and this run checks them together" if master
               else "the session ran only the tests for what it changed, and this run checks the story as merged")
        suite = (f"Run the full suite {where_run}, {tier}, {tip}: {why}. It is a sub-task on "
                 f"{owner}'s tile: add {subtasks} there before you start, and tick {'each' if len(cuts) > 1 else 'it'} when it has passed. "
                 f"If it fails, stop before any step after it and say what failed on that line and on this tile's \"Handoff:\" line.")
        left = still_to_merge(store, job, snap) if master else []
        if left is None:  # no index: the session checks the board itself
            steps["suite"] = (f"If every other sub-story of {master} is in Done or archived ({store.build}, {store.plan} and archive/archived.md say), "
                              f"{key} is the last to merge: {suite[0].lower()}{suite[1:]} If some are still to merge, run only the tests for what "
                              f"{key} changes: the full suite waits for the last of them.")
        elif not left:  # the last of them, or a story on its own
            steps["suite"] = suite
        else:
            waits = (f"\n\nAfter a rebase, run only the tests for what {key} changes: the full suite on {trunk} waits for the last of "
                     f"{master}'s sub-stories to merge, and {', '.join(left)} {'is' if len(left) == 1 else 'are'} still to.")
        if "suite" in steps:
            order.insert(order.index("merge") + 1, "suite")
    if land:  # the suite runs in the landing, on what lands on the trunk
        landing = landing_steps(store, job, cuts, snap)
        steps.update(landing)
        order = [s for s in order if s != "suite"] + list(landing)
    if "merge" in actions:
        if job.get("rebased"):
            waits += (f"\n\nThe board rebased this branch onto {trunk} while it was parked, after its gates ran: "
                      f"run the tests for what {key} changes before you fast-forward {trunk}.")
    listed = "\n".join(f"{n}. {steps[s]}" for n, s in enumerate(order, 1))
    first = "First do what they wrote above. Then do these" if text else "They ask you to do these"
    if "merge" in actions or land:
        done = """When they are done, take the "Ready for review" line off the tile and say what you did on its "Handoff:" line. """ + CLOSES
    else:
        done = """When they are done, keep the "Ready for review" line on the tile, since the story still waits to be merged, say what you did on its "Handoff:" line, and stop. Don't move the tile to Done."""
    return (f"{said}\n\n{first}, in this order; your rules leave them to the reviewer, and this is the reviewer saying so, "
            f"for these steps, now: afterwards squashing, merging and pushing are the reviewer's again.\n\n{where}{listed}{waits}\n\n"
            f"{RERUN} If a step can't be done cleanly (a conflict, a failing gate), stop there and say why on the tile's \"Handoff:\" line. {done}")


def reply(store, key: str, text: str, actions=(), *, sessions: Sessions = SESSIONS, snap=None, land: bool = False):
    """The message box on a tile's session: send what was typed, and any review steps ticked
    (squash, merge, push), into the same conversation (reply_text), Claude or Copilot alike. A
    session at work is interrupted: stopped mid-step, and told to act on it and carry on. An
    idle one is stopped first, as Continue does, and a gone one is resumed. Not for a paused or
    pausing story, which has Continue; but a paused story that is parked (its tile is in Parked) is taken
    over by a new session, given the reply. None when it was sent; otherwise why not. The job is as it was, but
    for a session that was stopped and then neither resumed nor taken over: that one is gone (lost).
    A session whose conversation is gone, or won't resume, is taken over by a new session in its
    worktree (start, again), given the reply after its take-over prompt. Refused while the story's
    branch is being rebased (ledger.rebasing), as no session may start there then.
    snap: the tiles.Snapshot of the board's files, which says whether a sub-story's merge is its
    master's last, and what the "Tests:" lines say (reply_text).
    land: autopilot's own, never the page's: the session also lands the story's Base on the trunk
    (reply_text), and is told to merge as far as the ledger goes (the tidy and closing marks)."""
    text, actions = (text or "").strip(), list(actions or [])
    wrong = [a for a in actions if a not in ACTIONS]
    if wrong:
        return f"{', '.join(wrong)} is not an action: squash, merge, push or close"
    if not text and not actions and not land:
        return "the message is empty"
    with ledger.Ledger(store).change() as state:
        job = next((j for j in reversed(state["jobs"]) if j["key"] == key), None)
        if job is None or not job.get("id"):
            return f"{key} has no session to reply to"
        why = rebasing_why(state, key)
        if why:
            return why
        if job.get("pausing"):
            return f"{key}'s session is pausing, writing its handoff: Continue once it is paused"
        if job.get("parked") and "squash" in actions and "merge" not in actions:
            return f"{key} is parked: it is squashed when it is merged, so tick Merge too"
        parked_aside = job["state"] == "paused" and job.get("parked")  # a paused story is parked: a new session takes it over
        if job["state"] not in ("started", "idle", "lost") and not parked_aside:
            return f"{key}'s session is {job['state']}: there is no conversation waiting for a reply"
        interrupted = job["state"] == "started"  # at work: stopped mid-step to take the message
        if not job.get("session") and not parked_aside:  # started before the board kept the full id
            job["session"] = sessions.full_id(job["id"])
        if not job.get("session") and not parked_aside:
            return f"{key}'s conversation can't be found"
        if job["state"] in ("started", "idle"):
            try:
                sessions.stop(job["id"])
            except (OSError, subprocess.SubprocessError) as e:
                return f"its session couldn't be stopped to take the reply: {e}"
        said = told_first(store, job, reply_text(store, job, text, actions, interrupted, snap, land))
        if parked_aside:  # it left a handoff: its old conversation isn't resumed
            told, how = {"state": "failed", "error": "it was paused"}, "given your reply"
        else:
            told, how = sessions.resume(store, job, said), "given your reply"
        if told["state"] != "started":  # its conversation is gone, or won't resume: a new session takes over, given the reply
            taken = sessions.start(store, job, True, said)
            if taken["state"] != "started":
                why = taken.get("error") or told.get("error") or "the conversation couldn't be resumed"
                if job["state"] in ("started", "idle"):  # it was stopped to take the reply: it is gone now
                    ledger.lose(job)
                    back = "a reply from its card tries again" if job.get("parked") else "Continue on its tile resumes it"  # a parked card has no Continue
                    return f"not sent: {why}. Its session was stopped to take the reply; {back}"
                return f"not sent: {why}"
            told, how = taken, f"taken over by a new session ({told.get('error') or 'its conversation could not be resumed'}) to take your reply"
        named = [s for s in ACTIONS if s in actions] + (["land on the trunk"] if land else [])
        line = ledger.begin(job, told, sessions.now(), how + (f" ({', '.join(named)})" if named else ""))
        job.pop("waiting", None)
        if "merge" in actions or land:
            job["tidy"] = True  # tidy_merged tidies the story once its tile is in Done
        if land:
            job["land"] = True  # told to land its Base on the trunk: autopilot goes by this, not by what it remembers
            job.pop("base_held", None)  # a new landing: an old one's Base kept for a live story is not this one
        ledger.close(job, ("merge" in actions or land or CLOSE in actions) and not interrupted)  # it may move its own tile to Done: tick leaves it to finish
        _report(store, job, line, sessions)
        return None


def rebase_refused(job):
    """Why a parked job's Rebase and Resolve are refused, or None: its view has no rebase
    (ledger.view), as its session is at work, writing its handoff or told to merge (closing, or the tidy mark)."""
    if job.get("parked") and "rebase" not in ledger.view(job)["actions"]:
        return f"{job['key']}'s session is at work: wait for it to stop"
    return None


def resolve(store, key: str, *, sessions: Sessions = SESSIONS, snap=None):
    """The Resolve button on a parked story whose rebase met conflicts: its session is sent in to
    rebase the branch onto its trunk and settle them, and told not to merge or push (reply).
    None when sent, else why not; a story whose job isn't parked is refused, and so is one whose
    session is at work, writing its handoff or told to merge (rebase_refused)."""
    state = ledger.Ledger(store).read()
    job = next((j for j in reversed(state["jobs"]) if j["key"] == key), None)
    if not job or not job.get("parked"):
        return f"{key} isn't parked"
    why = rebase_refused(job)
    if why:
        return why
    held = state.get("parked", {}).get(key) or {}
    main = store.main_repo
    cuts = _cuts_of(store, job) or [{"name": main.name if main else "", "trunk": store.trunk}]  # a job kept without worktrees
    clashing = [c for c in cuts if held.get(c["name"], {}).get("result") == "conflicts"] or cuts
    parts = []
    for c in clashing:
        files = ", ".join(held.get(c["name"], {}).get("files") or []) or "the files git names"
        trunk = c.get("trunk") or store.trunk
        parts.append(f"{c['name']}: onto {trunk}, conflicts in {files}" if len(cuts) > 1 else (trunk, files))
    if len(cuts) > 1:
        text = "Rebase the branch onto its trunk and resolve the conflicts, in each repo (" + "; ".join(parts) + ")."
    else:
        text = f"Rebase the branch onto {parts[0][0]} and resolve the conflicts ({parts[0][1]})."
    text += f" Run the tests for what {key} changes, bring the tile's Ready for review line up to date, and stop: do not merge or push."
    return reply(store, key, text, sessions=sessions, snap=snap)


# ---------- merging a master's finished sub-stories ----------
MERGE_STEPS = ("squash", "push")  # what the Merge finished sub-stories button may do beside each merge


def merge_order(store, keys: list, snap) -> list:
    """The order a master's finished sub-stories are merged in: key order, except that one is
    merged after any other of keys its tile says it is blocked by. A ring of blockers falls back
    to key order."""
    index = snap.index() if snap is not None else {}
    rest, out = sorted(keys, key=store.num), []
    while rest:
        free = next((k for k in rest if not any(b in rest and b != k for b in index.get(k, {}).get("blockers", []))), rest[0])
        out.append(free)
        rest.remove(free)
    return out


DIDNT_LAND = "its merge didn't land: its tile's Handoff line says why"  # a sub-story whose merge didn't go through


def _step_run(store, state, master: str, flying, index: dict, latest: dict, sessions, snap):
    """Take a master's merge run as far as it goes now, from the button or a look: the current
    sub-story, once sent its merge, has landed when its tile is in Done; if it isn't sent yet, it is
    sent its merge (the reply its Merge box sends) when its session is idle or gone, and waited
    for while it is at work. One that can't be merged in this run is left out, with why, and the
    run goes on to the next: one no longer ready, paused, out of In flight, whose reply couldn't be
    sent, or whose merge didn't land (its session stopped or was paused with its tile still in In
    flight, or its tile left for anywhere but Done). One already in Done
    when its turn comes is passed over as merged. It stops once a merge is sent and waits to land,
    the run waits, or the batch is done. A sent merge is waited on while its session works (on the
    merge, or on a message given meanwhile) or waits for you, so no two merges are ever under way at
    once; it didn't land once that session stops with its tile still in flight. flying: the keys in
    In flight now."""
    done = lambda k: index.get(k, {}).get("done", False)
    run = state["merges"][master]
    going = lambda: state["merges"].get(master) is run and run["state"] == "merging"  # a run that ends with nothing left out is gone
    while going():
        key, job = run["current"], latest.get(run["current"])
        if run["sent"]:
            if key in flying:
                if job is not None and job["state"] == "started":  # still at it: merging, or carrying on with a message
                    if not job.get("closing"):  # told to merge, so it may move its own tile to Done without being paused
                        ledger.close(job)
                    ledger.merges_wait(state, master, None)
                    return
                if job is not None and job["state"] == "idle" and job.get("waiting"):  # stopped mid-merge on a question: it may be half done
                    _say(ledger.merges_wait(state, master, ledger.WAITING[job["waiting"]]))
                    return
                log(f"{master}: {key} left out: {DIDNT_LAND}")
                ledger.merges_skip(state, master, DIDNT_LAND)
                continue
            if done(key):
                ledger.merges_landed(state, master)
            else:
                ledger.merges_skip(state, master, "left In flight without reaching Done")
            continue
        if done(key):  # merged from its own tile meanwhile
            ledger.merges_landed(state, master)
            continue
        if key not in flying:
            why = "left In flight"
        elif job is None or not job.get("ready"):
            why = "no longer ready to merge"
        elif job["state"] == "started" or job.get("pausing"):
            _say(ledger.merges_wait(state, master, "at work"))
            return
        elif job["state"] == "paused":
            why = "paused"
        elif job["state"] not in ("idle", "lost"):
            why = "no longer ready to merge"
        else:
            why = reply(store, key, "", ["merge", *run["steps"]], sessions=sessions, snap=snap)
            if not why:
                ledger.merges_sent(state, master)
                return
        log(f"{master}: {key} left out: {why}")
        ledger.merges_skip(state, master, why)
    if not going():
        left = "; ".join(f"{x['key']} ({x['why']})" for x in run["skipped"])
        log(f"{master}: merged {', '.join(run['merged']) or 'nothing'}" + (f"; left out {left}" if left else ""))


def merge_finished(store, master: str, steps, *, sessions: Sessions = SESSIONS, snap=None, keys=None) -> dict:
    """The Merge finished sub-stories button on a master's tile: merge each of its sub-stories
    whose session is ready for review and not at work (ledger.merge_offers), one at a time, in
    merge_order, each told the steps (MERGE_STEPS) beside its merge. The first is sent its merge
    now (_step_run); each look takes the run on until the batch is done. {"merging": the keys in
    order, "skipped": the ready ones left out, with why}, or {"error": why not}."""
    steps = list(steps or [])
    wrong = [s for s in steps if s not in MERGE_STEPS]
    if wrong:
        return {"error": f"{', '.join(wrong)} is not a step: squash or push"}
    steps = [s for s in MERGE_STEPS if s in steps]
    snap = snap if snap is not None else reader.Snapshot.read(store)
    with ledger.Ledger(store).change() as state:
        run = state.get("merges", {}).get(master)
        if run and run["state"] == "merging":
            return {"error": f"already merging {run['current']}"}
        offer = ledger.merge_offers(state["jobs"], state.get("merges", {}), store.num, state.get("inflight") or []).get(master)
        ready = [k for k in (offer or {}).get("ready", []) if keys is None or k in keys]  # keys: only these (autopilot's)
        if not ready:
            return {"error": f"none of {master}'s sub-stories is ready to merge"}
        order = merge_order(store, ready, snap)
        log(ledger.merges_start(state, master, order, steps))
        _step_run(store, state, master, {t["key"] for t in snap.in_flight()}, snap.index(),
                  {j["key"]: j for j in state["jobs"]}, sessions, snap)
        return {"merging": order, "skipped": offer["skipped"]}


def _advance_merges(store, state, by_key: dict, sessions, snap):
    """Take each master's merge run on, from tick (_step_run), and drop a finished run's note
    once every sub-story it left out is done, gone from the board, or out of In flight."""
    runs = state.get("merges", {})
    if not runs:
        return
    if snap is None:
        snap = reader.Snapshot.read(store)
    index = snap.index()
    latest = {j["key"]: j for j in state["jobs"]}
    for master in list(runs):
        run = runs[master]
        if run["state"] == "finished":
            if all(index.get(x["key"], {}).get("done", True) or x["key"] not in by_key for x in run["skipped"]):
                ledger.merges_drop(state, master)
            continue
        _step_run(store, state, master, set(by_key), index, latest, sessions, snap)


def _start_moved(store, job) -> bool:
    """True when the repos its tile names now start in another repo than the job's worktree
    is in: its session can't be resumed there, a new one has to take over."""
    here = next((c["name"] for c in _cuts_of(store, job) if c["worktree"] == job.get("worktree")), None)
    repos = resolve_repos(store, job.get("want"))[0] if job.get("want") is not None else []
    return bool(here and repos and repos[0].name.lower() != here.lower())


def restart(store, key: str, *, sessions: Sessions = SESSIONS, nudge=False) -> bool:
    """Get a tile's session going again after it went idle, was lost, or never started: the
    Restart button. Resumes the same conversation; when that can't be done, starts a new
    session in the same worktree to take over. False if the tile has no stopped session.
    nudge: the Continue button, for a session that looks stuck. A session still there, at work
    or idle, is stopped first, and the resumed one is told to carry on (NUDGE); False when
    the tile has no session the board started, or it couldn't be stopped. On a paused story
    (pause) a new session takes over from its handoff. False for a parked story (its tile is in
    Parked): it takes only a reply; and while the story's branch is being rebased (said on the console)."""
    with ledger.Ledger(store).change() as state:
        job = next((j for j in reversed(state["jobs"]) if j["key"] == key), None)
        if job is None or job["state"] not in (("started", "paused", *STOPPED) if nudge else STOPPED) or job.get("pausing") or job.get("parked"):
            return False
        if _being_rebased(state, key):
            return False
        paused = job["state"] == "paused"  # it left a handoff: a new session takes over, the old conversation isn't resumed
        stuck = nudge and job["state"] in ("started", "idle")  # stopped here to wake it: told it looked stuck
        if job.get("id") and not job.get("session"):  # started before the board kept the full id
            job["session"] = sessions.full_id(job["id"])
        if nudge and job["state"] in ("started", "idle"):
            try:
                sessions.stop(job["id"])
            except (OSError, subprocess.SubprocessError) as e:
                log(f"{key} session {job['id']} could not be stopped to continue it: {e}")
                return False
            job.pop("waiting", None)
        moved = _start_moved(store, job)  # its first repo changed: no resume, a new session takes over
        repos = resolve_repos(store, job.get("want"))[0] if job.get("want") is not None and _cuts_of(store, job) else []
        if paused:
            again = {"state": "failed"}
        elif job.get("session") and not moved and any(cut_of(store, job, r) is None for r in repos):
            again = _add_repos(store, {**job, "repos": _cuts_of(store, job)}, repos, job["session"])  # repos added to a stopped story's line
        else:
            text = told_first(store, job, NUDGE.format(key=key) if stuck else None)
            again = sessions.resume(store, job, text) if job.get("session") and not moved else {"state": "failed"}
        if again["state"] == "started":
            _report(store, job, ledger.begin(job, again, sessions.now(), "nudged to continue" if stuck else "resumed"), sessions)
        else:
            took_over = bool(job.get("id"))  # there was a session before: the new one takes over from it
            job.pop("error", None)
            launched = sessions.start(store, job, "paused" if paused else took_over)
            if paused:
                how = "taken over from its handoff by a new session"
            elif took_over:
                how = "restarted with a new session"
            else:
                how = "picked up"
            _report(store, job, ledger.begin(job, launched, sessions.now(), how), sessions)
        return True


# ---------- tidying up after an archived story ----------
def removed(session: str) -> bool:
    """True when the session is known to be off the agent's list: it wasn't on it (the list was
    read), or it was stopped and removed now and the list no longer shows it. False when the list
    can't be read, or the session is still on it."""
    there = agent.known()
    if there is None:
        return False
    if session not in there:
        return True
    agent.stop(session)
    agent.remove(session)
    after = agent.known()
    return after is not None and session not in after


def retire(session: str) -> bool:
    """Stop a background session and take it off the list (`claude stop`, `claude rm`).
    True when it was there and is gone now."""
    def listed():
        return session in (agent.known() or {})
    if not listed():
        return False
    agent.stop(session)
    agent.remove(session)
    return not listed()


def archived(store, key: str):
    """A story was archived: a paused job on it is done with ("ended"), so it doesn't stay
    paused in the state file for good, as nothing else would move it on."""
    with ledger.Ledger(store).change() as state:
        job = next((j for j in reversed(state["jobs"]) if j["key"] == key), None)
        if job and job["state"] == "paused":
            ledger.end(job)


def job_for(store, key: str):
    """The last session started on a tile, as the board remembers it (its branch, worktree and id)."""
    return ledger.Ledger(store).latest(key, "branch", "worktree")


def _tidy_cuts(store, tile_text: str, job):
    """(branch, session, [(name, Repo or None, worktree path or None)]) for a story to tidy: the
    tile's session line, else the board's record of the pickup (job); None when it has neither."""
    found = tile_cuts(store, tile_text)
    if found:
        return found[0], reader.session(tile_text).id, found[1]
    if not job:
        return None
    raw = [(c["name"], c["worktree"]) for c in _cuts_of(store, job)]
    cuts = [(name, store.repo(name), Path(path)) for name, path in raw]
    return job["branch"], job.get("id") or "", [(n, r, p if r else None) for n, r, p in cuts]


def tidy(store, tile_text: str, *, merged, job=None, sessions: Sessions = SESSIONS) -> list:
    """An archived story's worktrees, feature branch and Claude session are done with: remove
    the worktree in each repo the story worked in, delete the branch there, and stop and remove
    the session. Only what is safe goes, all or nothing across the repos. The branch must be in
    the trunk already in every repo that has it (merged(repo, branch) is True: merged, rebased
    or squashed), every worktree must hold nothing uncommitted, its session must not be at work,
    and every repo must still be in board.json; otherwise everything stays. Returns what was
    done, or why not, as lines for the console; [] for a tile no session was started on. The
    cuts are the ones on the tile's session line, or, when the tile has lost that line, the
    ones of job (the board's own record of the pickup). A store with "tidy": false keeps all,
    and gets []."""
    app = store.app
    if not store.tidy or not app or not (app / ".git").exists():
        return []
    got = _tidy_cuts(store, tile_text, job)
    if not got:
        return []
    name, session, cuts = got
    cuts = [(n, as_story(store, r, job, tile_text) if r else None, p) for n, r, p in cuts]  # merged into the story's own trunk
    if name in {r.trunk for _, r, _ in cuts if r} | {store.trunk} or any(r and p and p.resolve() == r.path for _, r, p in cuts):
        return []
    many = len(cuts) > 1 or bool(cuts and cuts[0][1] != store.main_repo)  # the several-repo form, as with_session writes it
    link = f"docs/{store.link}"  # the store, linked in by prepare
    have, there = [], []  # repos that have the branch; (repo, path) of the worktrees that are there
    for _, repo, path in cuts:
        if not repo:
            continue
        if _git(repo.path, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}").returncode == 0:
            have.append(repo)
        listed = _git(repo.path, "worktree", "list", "--porcelain").stdout.split("\n")
        if path.is_dir() and f"worktree {path.resolve()}" in listed:
            there.append((repo, path))
    if many:
        held = ", ".join([f"branch {name} in {' and '.join(r.name for r in have)}"] * bool(have)
                         + [f"worktrees {' and '.join(f'{r.name}/{p.name}' for r, p in there)}"] * bool(there)
                         + [f"session {session}"] * bool(session))
    else:
        held = " and ".join([f"branch {name}"] * bool(have) + [f"worktree {p.name}" for _, p in there] + [f"session {session}"] * bool(session))
    held = held or f"branch {name}"
    unknown = [n for n, repo, _ in cuts if not repo]
    if unknown:
        return [f"kept {held}: repo `{unknown[0]}` isn't in board.json any more"]
    if any(path is None for _, _, path in cuts):
        return [f"kept {held}: a worktree's path isn't known"]
    behind = [r for r in have if merged(r, name) is not True]
    if behind:
        where = " or ".join(f"{r.name}'s {r.trunk}" for r in behind) if many else behind[0].trunk
        return [f"kept {held}: the branch isn't in {where} yet"]
    if session and (sessions.sessions() or {}).get(session) == "busy":
        return [f"kept {held}: the session is still at work"]
    dirty = []
    for repo, path in there:
        files = [l for l in _git(path, "status", "--porcelain", "--untracked-files=all").stdout.splitlines()
                 if l != f"?? {link}"]
        if files:
            whose = f"{repo.name}'s" if many else "the"
            dirty.append(f"{len(files)} uncommitted file{'s' if len(files) != 1 else ''} in {whose} worktree")
    if dirty:
        return [f"kept {held}: {' and '.join(dirty)}"]
    done = [f"closed session {session}"] if session and sessions.retire(session) else []  # first: it sits in the worktree
    live = sessions.sessions() or {}  # a session this one replaced is closed too, unless the CLI still has it at work
    done += [f"closed session {sid}" for sid in (job or {}).get("earlier", ()) if sid != session and live.get(sid) != "busy" and sessions.retire(sid)]
    for _, repo, path in cuts:
        at = f" in {repo.name}" if many else ""
        if (repo, path) in there:
            if (path / link).is_symlink() and _git(path, "ls-files", "--error-unmatch", link).returncode != 0:
                (path / link).unlink()
            gone = _git(repo.path, "worktree", "remove", str(path))
            if gone.returncode != 0:
                return done + [f"kept worktree {path.name} and branch {name}{at}: {gone.stderr.strip() or 'git worktree remove failed'}"]
            done.append(f"removed worktree {path.name}{at}")
        _git(repo.path, "worktree", "prune")
        if repo in have:
            tip = _git(repo.path, "rev-parse", "--short", name).stdout.strip()
            cut = _git(repo.path, "branch", "-D", name)
            done.append(f"deleted branch {name}{at} (was {tip})" if cut.returncode == 0
                        else f"kept branch {name}{at}: {cut.stderr.strip() or 'git branch -D failed'}")
    return done


REMOTE_RETRY = 600  # seconds between tries to delete a merged story's branch on its remote
PUSH_TIMEOUT = 20  # seconds a delete on the remote may take: it runs on the watch thread


def _push_delete(repo_path: Path, remote: str, branch: str, sha: str, timeout: int = PUSH_TIMEOUT) -> tuple:
    """(gone, line): delete branch on remote only if it is still at sha (git push
    --force-with-lease=refs/heads/<branch>:<sha> <remote> :refs/heads/<branch>), naming that one branch only. It never
    asks for a password: no stdin, no terminal (a session of its own), no git prompt, and ssh in batch mode
    unless the person set their own ssh command (GIT_SSH_COMMAND, GIT_SSH, core.sshCommand). It is given up on
    after timeout seconds. A refusal or failure is (False, git's last line)."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    if not (env.get("GIT_SSH_COMMAND") or env.get("GIT_SSH") or _git(repo_path, "config", "--get", "core.sshCommand").stdout.strip()):
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
    try:
        got = subprocess.run(["git", "-C", str(repo_path), "push", f"--force-with-lease=refs/heads/{branch}:{sha}", remote, f":refs/heads/{branch}"],
                             capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env, timeout=timeout,
                             start_new_session=os.name == "posix")
    except subprocess.TimeoutExpired:
        return False, f"git push to {remote} timed out after {timeout} seconds"
    except OSError as e:
        return False, str(e)
    if got.returncode == 0:
        return True, f"deleted branch {branch} on {remote}"
    lines = [l.strip() for l in (got.stderr or got.stdout).splitlines() if l.strip()]
    return False, lines[-1] if lines else "git push failed"


def _contained(repo_path: Path, commit: str, into: str) -> bool:
    """Whether commit is in into by git alone: an ancestor of it, or merging it into it would
    change nothing (a rebase or squash: merge-tree's tree is into's own). Never a commit message."""
    if _git(repo_path, "merge-base", "--is-ancestor", commit, into).returncode == 0:
        return True
    merged = _git(repo_path, "merge-tree", "--write-tree", into, commit)
    tree = _git(repo_path, "rev-parse", f"{into}^{{tree}}").stdout.split()[:1]
    return merged.returncode == 0 and bool(tree) and merged.stdout.split()[:1] == tree


def _in_trunk(repo, branch: str) -> bool:
    """Whether a story's branch is in its trunk (repo: as_story's, whose trunk is the story's own)
    by git alone (_contained): tidy_merged's merged check."""
    return _contained(repo.path, f"refs/heads/{branch}", f"refs/heads/{repo.trunk}")


def _shown_in_trunk(repo_path: Path, rb: str, rt: str, tip: str, trunk_at: str) -> bool:
    """Whether the remote branch rb is in the remote trunk rt, by the refs as they stand: an
    ancestor of it; or merging it into rt would change nothing (a rebase or squash: merge-tree's
    tree is rt's own); or it is an ancestor of the recorded tip of the story's branch when it
    was tidied, and the trunk recorded then (trunk_at, which held the merge) is an ancestor of rt."""
    if _contained(repo_path, rb, rt):
        return True
    return bool(tip and trunk_at and _git(repo_path, "merge-base", "--is-ancestor", rb, tip).returncode == 0
                and _contained(repo_path, tip, trunk_at) and _git(repo_path, "merge-base", "--is-ancestor", trunk_at, rt).returncode == 0)


def drop_remote(repo_path: Path, remote: str, branch: str, trunk: str, *, tip: str = "", trunk_at: str = "",
                keep=(), timeout: int = PUSH_TIMEOUT) -> tuple:
    """(gone, line): delete a merged story's branch on its remote, only when the remote branch
    itself is shown to be in the remote's trunk (_shown_in_trunk; tip and trunk_at are the
    story's branch and trunk commits recorded before the tidy, when git showed the tip in that trunk), going by the remote-tracking
    refs as they stand, and only if it is still at the commit that was checked. (True, "") when
    its remote-tracking ref is already gone. Never a fetch, never --force, never a ref but the
    story's branch: not the trunk, nor any of keep (the other trunks)."""
    if not branch or branch in (trunk, *keep) or any(w.startswith("-") for w in (branch, remote)) or branch.startswith(("heads/", "tags/", "remotes/", "refs/")) or any(c in branch for c in "*?[:\\ "):
        return False, f"its branch stays on {remote}: {branch!r} is not a branch to delete"
    rb, rt = f"refs/remotes/{remote}/{branch}", f"refs/remotes/{remote}/{trunk}"
    sha = _git(repo_path, "rev-parse", "--verify", "--quiet", rb)
    if sha.returncode != 0:
        return True, ""
    if _git(repo_path, "rev-parse", "--verify", "--quiet", rt).returncode != 0 or not _shown_in_trunk(repo_path, rb, rt, tip, trunk_at):
        return False, f"its branch stays on {remote}: it can't be shown to be in {remote}/{trunk}"
    return _push_delete(repo_path, remote, branch, sha.stdout.strip(), timeout)


def _remote_of(repo_path: Path, branch: str):
    """The remote a story's branch was pushed to: the one its upstream names, else origin; None
    when it has no remote-tracking ref there (it was never pushed)."""
    named = _git(repo_path, "config", "--get", f"branch.{branch}.remote").stdout.strip()
    for remote in dict.fromkeys(r for r in (named, "origin") if r and r != "."):
        if _git(repo_path, "rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/{branch}").returncode == 0:
            return remote
    return None


def _latest_jobs(store) -> list:
    """The last job on each tile, as the ledger has it now."""
    return list({j["key"]: j for j in ledger.Ledger(store).read()["jobs"]}.values())


def _job_in(state: dict, job: dict):
    """The job in the ledger's state that is the one read (the same key and session id), not a
    newer one on the same tile; None when it is gone."""
    return next((j for j in reversed(state["jobs"]) if j["key"] == job["key"] and j.get("id") == job.get("id")), None)


def pending(store) -> bool:
    """Whether a story is waiting to be tidied or to have its branch deleted on a remote."""
    return any(j.get("tidy") or j.get("remote") for j in _latest_jobs(store))


def _said_once(store, job, field: str, line: str, log):
    """Say line on the console unless it is what was said last for the job's field (and note it)."""
    with ledger.Ledger(store).change() as state:
        now_job = _job_in(state, job)
        if now_job is None or now_job.get(field) == line:
            return
        now_job[field] = line
    log(f"{job['key']} merged: {line}")


def _rev(repo_path: Path, ref: str) -> str:
    return _git(repo_path, "rev-parse", "--verify", "--quiet", ref).stdout.strip()


def _tidy_merged_one(store, job, tile, sessions, log, done=()) -> list:
    """Tidy one story merged from the board whose tile is in Done (tidy_merged). Where its branch
    was pushed is noted on the job first (with the branch's commit and its trunk's), as tidy
    deletes the local branch and its config; only a repo whose local branch git shows to be in its
    trunk is noted, and each look replaces the entries of the last."""
    key, name, text = job["key"], job["branch"], tile.text
    cuts = [(c["name"], store.repo(c["name"])) for c in _cuts_of(store, job)]
    remote = {}
    for repo_name, repo in cuts:
        tip = _rev(repo.path, f"refs/heads/{name}") if repo else ""
        found = _remote_of(repo.path, name) if tip else None
        trunk = story_trunk(store, repo, job, text) if found else None
        trunk_at = _rev(repo.path, f"refs/heads/{trunk}") if found else ""
        if found and trunk_at and name not in (trunk, repo.trunk, store.trunk) and _contained(repo.path, tip, trunk_at):
            remote[repo_name] = {"remote": found, "branch": name, "trunk": trunk, "tip": tip, "trunk_at": trunk_at}
    with ledger.Ledger(store).change() as state:
        now_job = _job_in(state, job)
        if now_job is None or not now_job.get("tidy") or now_job["state"] == "started" or ledger.rebasing(state, key):
            return []  # changed since it was read, or its branch is being rebased: a later look tidies it
        if remote:  # this look's entries replace the last look's; acted on only once the tidy mark is gone
            now_job["remote"] = remote
        else:
            now_job.pop("remote", None)
    try:
        lines = tidy(store, text, merged=_in_trunk, job=job, sessions=sessions)
    except (OSError, subprocess.SubprocessError) as e:
        lines = [f"not tidied: {e}"]
    kept = [l for l in lines if l.startswith(("kept ", "not tidied"))]
    left = any(repo and _git(repo.path, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}").returncode == 0 for _, repo in cuts)
    if kept or left:
        if kept:
            _said_once(store, job, "tidy_said", "; ".join(kept), log)
        return [l for l in lines if l not in kept]
    based, base_remote, base_gone, held = _tidy_base(store, job, done)
    lines += based
    with ledger.Ledger(store).change() as state:
        now_job = _job_in(state, job)
        if now_job is not None:
            for field in ("tidy", "tidy_in_done", "tidy_said") if held else ("tidy", "land", "tidy_in_done", "tidy_said"):
                now_job.pop(field, None)
            if held:  # its Base is kept for a live story: deleted once none is left (_tidy_held_base)
                now_job["base_held"] = True
            _note_base_gone(now_job, base_remote, base_gone)
    for line in lines:
        log(f"{key} merged: {line}")
    return lines


def _note_base_gone(job, base_remote, base_gone):
    """Note on a job what deleting its Base left to do and to know: its Base on the remote goes as its
    branch does (_drop_remotes), and the commit the board's own delete took (a Base gone for this
    reason has landed, autopilot.on_trunk)."""
    if base_remote:
        job["remote"] = {**job.get("remote", {}), **base_remote}
    if base_gone:
        job["base_gone"] = {**job.get("base_gone", {}), **base_gone}


def _tidy_held_base(store, job, log, done=()) -> list:
    """Try again to delete a tidied story's Base that was kept for a live story (its job's "base_held"):
    once none works on it, it goes as _tidy_base says, and the job is done with its landing. While one
    still does, nothing is said again (the tidy said it once)."""
    based, base_remote, base_gone, held = _tidy_base(store, job, done)
    if held:
        return []
    with ledger.Ledger(store).change() as state:
        now_job = _job_in(state, job)
        if now_job is None or not now_job.get("base_held"):
            return []
        for field in ("base_held", "land"):
            now_job.pop(field, None)
        _note_base_gone(now_job, base_remote, base_gone)
    for line in based:
        log(f"{job['key']} merged: {line}")
    return based


def _tidy_base(store, job, done=()) -> tuple:
    """Delete a tidied autopilot story's own Base (autopilot/<its key>, board_made; never a Base a
    person wrote, nor a master's) in each repo it works in where git shows that Base in the repo's
    trunk (_contained), once the story was told to land it there (its job's "land"). A Base not in
    the trunk yet is kept, and so is one a live story works on: another job naming it as its Base
    or cut from it, still marked to be tidied, or not ended with its tile outside Done (done: the
    keys in Done). (lines for the console, {entry key: remote entry} for each deleted Base that has
    a remote-tracking ref, deleted there by _drop_remotes under the rules a story's branch is,
    {repo name: the commit deleted}, whether it was kept for a live story, to be tried again.)"""
    base, lines, remote, gone = job.get("base"), [], {}, {}
    if not job.get("land") or not board_made(job["key"], base):
        return lines, remote, gone, False
    users = sorted({o["key"] for o in _latest_jobs(store) if o["key"] != job["key"]
                    and (o.get("base") == base or any(c.get("trunk") == base for c in _cuts_of(store, o)))
                    and (o.get("tidy") or (o["state"] != "ended" and o["key"] not in done))}, key=store.num)
    if users:
        return [f"kept Base {base}: {joined(users)} still work{'s' if len(users) == 1 else ''} on it"], remote, gone, True
    cuts = _cuts_of(store, job)
    for cut in cuts:
        repo = store.repo(cut["name"])
        trunk = land_trunk(store, job, cut)  # its Trunk line's branch, else the repo's trunk
        if repo is None or base in (repo.trunk, trunk):
            continue
        at = f" in {repo.name}" if len(cuts) > 1 else ""
        tip, trunk_at = _rev(repo.path, f"refs/heads/{base}"), _rev(repo.path, f"refs/heads/{trunk}")
        if not tip:
            continue
        if not trunk_at or not _contained(repo.path, tip, trunk_at):
            lines.append(f"kept Base {base}{at}: it isn't in {trunk}")
            continue
        found = _remote_of(repo.path, base)  # before the delete takes its config
        cut_base = _git(repo.path, "branch", "-D", base)
        if cut_base.returncode != 0:
            lines.append(f"kept Base {base}{at}: {cut_base.stderr.strip() or 'git branch -D failed'}")
            continue
        lines.append(f"deleted Base {base}{at} (was {tip[:7]}), landed on {trunk}")
        gone[repo.name] = tip
        if found:
            remote[f"{repo.name} {base}"] = {"repo": repo.name, "remote": found, "branch": base, "trunk": trunk,
                                              "tip": tip, "trunk_at": trunk_at}
    return lines, remote, gone, False


def _drop_remotes(store, job, now: float, log) -> list:
    """Try to delete a tidied story's branch on its remotes (drop_remote), at most once every REMOTE_RETRY seconds."""
    key = job["key"]
    if now - job.get("remote_tried", now - REMOTE_RETRY) < REMOTE_RETRY:
        return []
    with ledger.Ledger(store).change() as state:
        now_job = _job_in(state, job)
        if now_job is None:
            return []
        now_job["remote_tried"] = now
    results = {}
    for name, entry in job["remote"].items():
        repo = store.repo(entry.get("repo", name))  # a Base's entry names its repo (_tidy_base)
        results[name] = (drop_remote(repo.path, entry["remote"], entry["branch"], entry["trunk"], tip=entry.get("tip", ""),
                                     trunk_at=entry.get("trunk_at", ""), keep=(repo.trunk, store.trunk)) if repo
                         else (False, f"its branch stays on {entry['remote']}: repo `{entry.get('repo', name)}` isn't in board.json any more"))
    said, stays = [], []
    with ledger.Ledger(store).change() as state:
        now_job = _job_in(state, job)
        if now_job is None:
            return []
        for name, (gone, line) in results.items():
            if gone:
                now_job.get("remote", {}).pop(name, None)
                said += [line] * bool(line)
            else:
                stays.append(line)
        if not now_job.get("remote"):
            for field in ("remote", "remote_tried", "remote_said"):
                now_job.pop(field, None)
    for line in said:
        log(f"{key} merged: {line}")
    if stays:
        _said_once(store, job, "remote_said", "; ".join(stays), log)
    return said


def _left_done(store, in_done: set, on_board: set, log):
    """Keep each marked story's "tidy_in_done" (its tile has been in Done with the tidy mark): a tile
    that was there and is back on the Build board outside Done loses the mark, and the remote
    entries a look that kept everything noted, so a later move to Done tidies nothing at once.
    in_done and on_board: the keys in the Build board's Done columns, and anywhere on it."""
    with ledger.Ledger(store).change() as state:
        for job in {j["key"]: j for j in state["jobs"]}.values():
            if job.get("base_held") and not job.get("tidy") and job["key"] in on_board and job["key"] not in in_done:
                for field in ("base_held", "land"):  # back at work: its old landing's Base is no longer owed a delete
                    job.pop(field, None)
            if not job.get("tidy"):
                continue
            if job["key"] in in_done:
                job["tidy_in_done"] = True
            elif job.get("tidy_in_done") and job["key"] in on_board:
                for field in ("tidy", "land", "tidy_in_done", "tidy_said", "remote", "remote_tried", "remote_said"):
                    job.pop(field, None)
                log(f"{job['key']} left Done: it is no longer tidied as merged")


def tidy_merged(store, snap, *, sessions: Sessions = SESSIONS, now=None, log=log) -> list:
    """Stories merged from the board are tidied at once, not when archived: each latest job with
    the tidy mark (a merge reply set it) whose tile is in a Done column of the Build board and
    whose session is not at work, nor its branch being rebased (ledger.rebasing, read in the
    transaction before the tidy), gets tidy, with the same rules: the branch in the trunk,
    nothing uncommitted, all or nothing across the repos. What is kept stays marked and is said
    once until it changes. A store with "tidy": false does nothing. Once a story is tidied its
    branch on the remote goes too (drop_remote), tried at most every REMOTE_RETRY seconds. A
    story merged by hand has no mark: archiving tidies it. One whose tile leaves Done again loses
    the mark (_left_done). Whether a branch is in its trunk goes by git alone (_in_trunk), never by
    a commit message naming it: branch names repeat, and a story reopened after its merge gets its
    old name back. snap: the tiles.Snapshot of the boards. Returns the lines of what was done, for
    the console."""
    if not store.tidy:
        return []
    now = time.time() if now is None else now
    done = {t.key: t for t in snap.tiles(store.build) if t.key and t.done}
    _left_done(store, set(done), {t.key for t in snap.tiles(store.build) if t.key}, log)
    said = []
    on_board = {t.key for t in snap.tiles(store.build) if t.key}
    for job in _latest_jobs(store):
        if job.get("tidy") and job["key"] in done and job["state"] != "started" and job.get("branch"):
            said += _tidy_merged_one(store, job, done[job["key"]], sessions, log, set(done))
    for job in _latest_jobs(store):  # a Base kept for a live story, in Done or archived since
        if job.get("base_held") and not job.get("tidy") and job["state"] != "started" and (job["key"] in done or job["key"] not in on_board):
            said += _tidy_held_base(store, job, log, set(done))
    for job in _latest_jobs(store):
        if job.get("remote") and not job.get("tidy"):
            said += _drop_remotes(store, job, now, log)
    return said


def discard(store, key: str, tile_text: str = "", *, sessions: Sessions = SESSIONS) -> list:
    """A deleted story's work is thrown away: its session stopped and removed, its worktree in
    each repo removed with whatever is uncommitted in it, and its feature branch deleted where
    it has no commits of its own (one that has is kept, so no commit is lost). Its jobs end, so
    nothing restarts or queues it. Returns what was done, as lines for the console."""
    with ledger.Ledger(store).change() as state:
        jobs = [j for j in state["jobs"] if j["key"] == key]
        for j in jobs:
            ledger.end(j)
    if not jobs and reader.session(tile_text) is None:
        return []
    last = job_for(store, key)
    got = _tidy_cuts(store, tile_text, last)
    sids = {sid for j in jobs for sid in (j.get("id"), *j.get("earlier", ())) if sid} | ({got[1]} if got and got[1] else set())
    done = [f"closed session {sid}" for sid in sorted(sids) if sessions.retire(sid)]
    if not got:
        return done
    name, _, cuts = got
    link = f"docs/{store.link}"
    for _, repo, path in cuts:
        if not repo or not path or path.resolve() == repo.path:
            continue
        at = f" in {repo.name}" if len(cuts) > 1 else ""
        listed = _git(repo.path, "worktree", "list", "--porcelain").stdout.split("\n")
        if path.is_dir() and f"worktree {path.resolve()}" in listed:
            if (path / link).is_symlink() and _git(path, "ls-files", "--error-unmatch", link).returncode != 0:
                (path / link).unlink()
            gone = _git(repo.path, "worktree", "remove", "--force", str(path))
            done.append(f"removed worktree {path.name}{at}" if gone.returncode == 0
                        else f"kept worktree {path.name}{at}: {gone.stderr.strip() or 'git worktree remove failed'}")
        _git(repo.path, "worktree", "prune")
        trunk = story_trunk(store, repo, last, tile_text)
        if name in (repo.trunk, trunk) or _git(repo.path, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}").returncode != 0:
            continue
        ahead = _git(repo.path, "rev-list", "--count", f"{trunk}..{name}").stdout.strip()
        if ahead not in ("", "0"):
            done.append(f"kept branch {name}{at}: {ahead} commit{'s' if ahead != '1' else ''} not in {trunk}")
            continue
        cut = _git(repo.path, "branch", "-D", name)
        done.append(f"deleted branch {name}{at}" if cut.returncode == 0
                    else f"kept branch {name}{at}: {cut.stderr.strip() or 'git branch -D failed'}")
    return done


def adopt(store, tiles) -> list:
    """At the server's start: the In flight tiles that never had a session (no job, no session
    line on the tile, no sub-story in flight) are taken out of what the board saw last, so its
    next look picks them up as if they had just landed. Returns their keys."""
    with ledger.Ledger(store).change() as state:
        had = {j["key"] for j in state["jobs"]}
        masters = {t["parent"] for t in tiles if t.get("parent")}
        by_key = {t["key"]: t for t in tiles}
        fresh = [t["key"] for t in tiles if t["key"] not in had and t["key"] not in masters
                 and reader.session(t["text"]) is None and not reader.opted_out(t["text"]) and not t.get("blocked")
                 and not is_task(by_key, t["key"])]
        seen = state["inflight"] if state["inflight"] is not None else [t["key"] for t in tiles]
        state["inflight"] = [k for k in seen if k not in fresh]
        return fresh


def startup_report(store, tiles, *, sessions: Sessions = SESSIONS) -> list:
    """The lines the server prints when it starts: each In flight tile with its Claude
    session and what that is doing, then any other session the board started that is still
    going. tiles: the In flight tiles now (tiles.Snapshot.in_flight)."""
    there = sessions.sessions()
    jobs = {j["key"]: j for j in ledger.Ledger(store).read()["jobs"]}  # the latest job for each key
    by_key = {t["key"]: t for t in tiles}

    def doing(sid):
        if there is None:
            return f"session {sid} (the {agent.short()} sessions could not be listed)"
        if sid not in there:
            return f"session {sid} gone (Continue is on its tile)"
        if there[sid] == "busy":
            return f"session {sid} at work"
        waiting = next((j.get("waiting") for j in jobs.values() if j.get("id") == sid), None)
        return f"session {sid} " + (f"waiting for your input ({WAITING[waiting]})" if waiting else "idle")

    lines = [f"{len(tiles)} in flight:"] if tiles else ["Nothing in flight."]
    for t in tiles:
        job, noted = jobs.get(t["key"]), reader.session(t["text"])
        sid = noted.id if noted else (job or {}).get("id")
        if job and job["state"] == "waiting":
            what = f"queued behind {job['behind']}" if job.get("behind") else "queued"
        elif job and job["state"] == "failed":
            what = f"not started: {job.get('error')}"
        elif job and job["state"] == "paused":
            what = f"paused (session {job.get('id')}): Continue on its tile has a new session take over"
        elif sid:
            what = doing(sid)
        else:
            what = ("no session: it is a task" if is_task(by_key, t["key"])
                    else "no session: its tile says No pickup" if reader.opted_out(t["text"])
                    else f"no session: blocked by {joined(t['blocked'])}" if t.get("blocked") else "no session")
        if reader.ready(t["text"]) is not None:
            what += ", ready for review"
        lines.append(f"  {t['key']} \"{t['title']}\": {what}")
    here = {t["key"] for t in tiles}
    others = [j for j in jobs.values() if j["key"] not in here and j.get("id") in (there or {})]
    if others:
        lines.append(f"{len(others)} other session{'s' if len(others) > 1 else ''} the board started:")
        lines += [f"  {j['key']} \"{j['title']}\": {doing(j['id'])}" for j in others]
    return lines


# ---------- a story's status, on request ----------
def age(seconds: float) -> str:
    """How long ago, in the largest unit that fits: 12 min, 3 h, 2 d."""
    if seconds < 3600:
        return f"{max(1, int(seconds // 60))} min"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h"
    return f"{int(seconds // 86400)} d"


def git_facts(path: Path, trunk: str):
    """Where a worktree's branch stands: {"ahead": commits past the trunk, "last_at" and
    "last": the newest commit's time and subject, "dirty": files not committed}. None when
    the worktree isn't there."""
    if not Path(path).is_dir():
        return None
    ahead = _git(path, "rev-list", "--count", f"{trunk}..HEAD").stdout.strip()
    at, _, subject = _git(path, "log", "-1", "--format=%ct%x09%s").stdout.strip().partition("\t")
    dirty = [line for line in _git(path, "status", "--porcelain").stdout.splitlines() if line.strip()]
    return {"ahead": int(ahead or 0), "last_at": int(at or 0), "last": subject, "dirty": len(dirty)}


def _doing(seen) -> str:
    return {"busy": "at work", "idle": "idle", None: "gone",
            **{k: f"waiting for your input ({v})" for k, v in WAITING.items()}}.get(seen, "could not be checked")


def repo_status_text(name: str, facts, trunk: str, now: float) -> str:
    """One repo's part of a several-repo story's status: "api: 2 commits ahead of dev, last
    5 min ago: "subject"; nothing uncommitted." facts: git_facts, None when the worktree isn't there."""
    if facts is None:
        return f"{name}: worktree isn't there."
    if facts["ahead"]:
        commits = f"{facts['ahead']} commit{'s' if facts['ahead'] > 1 else ''}"
        said = f"{name}: {commits} ahead of {trunk}, last {age(now - facts['last_at'])} ago: \"{facts['last']}\""
    else:
        said = f"{name}: no commits yet"
    if facts["dirty"]:
        return said + f"; {facts['dirty']} file{'s' if facts['dirty'] > 1 else ''} not committed."
    return said + "; nothing uncommitted."


def status_text(sid: str, seen, facts, trunk: str, now: float) -> str:
    """One line on a story's session and branch. seen: "busy", "idle", "interrupted" or
    "question" for an idle one that waits for input, None when the session is gone, or
    "unknown" when the sessions couldn't be listed. facts: git_facts."""
    said = f"session `{sid}` {_doing(seen)}."
    if facts is None:
        return said + " Its worktree isn't there."
    if facts["ahead"]:
        commits = f"{facts['ahead']} commit{'s' if facts['ahead'] > 1 else ''}"
        said += f" Branch {commits} ahead of {trunk}; last commit {age(now - facts['last_at'])} ago: \"{facts['last']}\"."
    else:
        said += " Branch has no commits yet."
    if facts["dirty"]:
        return said + f" {facts['dirty']} file{'s' if facts['dirty'] > 1 else ''} not committed."
    return said + " Nothing uncommitted."


SUB_TASK_RE = re.compile(r"^  [-*] \[( |x|X)\] ", re.M)
ESTIMATE_RE = re.compile(r"~((\d+(?:\.\d+)?)(?:-(\d+(?:\.\d+)?))?([hdw]))(?= )")  # ~4h, ~1.5d, ~12-18h, in the tile's first line
HOURS = {"h": 1, "d": 24, "w": 168}  # estimates are wall-clock time (the board's estHours)


def eta_text(tile_text: str, started, now: float) -> str:
    """When a story should be done, from its tile: by the pace of its ticked sub-tasks since
    it started, else by what is left of its estimate. started: when it was picked up, if known."""
    ticks = [m.group(1) != " " for m in SUB_TASK_RE.finditer(tile_text)]
    done, total = sum(ticks), len(ticks)
    est = ESTIMATE_RE.search(tile_text.split("\n", 1)[0])
    when = lambda seconds: time.strftime("%Y-%m-%d %H:%M", time.localtime(now + seconds))
    if total and done == total:  # the work is written; whether it is done is what the Ready for review line says
        if reader.ready(tile_text) is None:
            return f"All {total} sub-tasks ticked, but not done yet: its tests and review are still to finish (no Ready for review line)."
        return f"All {total} sub-tasks ticked, and it is ready for review."
    progress = f"{done} of {total} sub-tasks ticked" if total else ""
    if started is None:
        return (progress + ". " if progress else "") + "No ETA: when it started isn't known."
    spent = now - started
    if done:
        left = spent * (total - done) / done
        return f"{progress} in {age(spent)}; at that pace about {age(left)} to go (ETA {when(left)})."
    lead = f"{progress} after {age(spent)}" if progress else ""
    if not est:
        return (lead + ". " if lead else "") + "No ETA: no sub-tasks ticked and no estimate to go by."
    low, high = float(est.group(2)), float(est.group(3) or est.group(2))
    left = (low + high) / 2 * HOURS[est.group(4)] * 3600 - spent
    if left <= 0:
        return (lead + ". " if lead else "") + f"It is {age(-left)} past its ~{est.group(1)} estimate."
    by = f"its ~{est.group(1)} estimate about {age(left)} to go (ETA {when(left)})."
    return f"{lead}; by {by}" if lead else f"By {by}"


def status(store, key: str, tile_text: str, *, sessions: Sessions = SESSIONS):
    """The status line for a tile, as of now: "Status 2026-11-18 14:58: session ... at work.
    Branch ... 2 of 5 sub-tasks ticked ... (ETA ...) On its screen (rough): ...". None if the
    tile has no Claude session."""
    why, screen, now = sessions.why, sessions.screen, sessions.now
    job = ledger.Ledger(store).latest(key) or {}
    noted = reader.session(tile_text)
    sid = noted.id if noted else job.get("id")
    if not sid:
        return None
    found = tile_cuts(store, tile_text)
    cuts = found[1] if found else [(c["name"], store.repo(c["name"]), Path(c["worktree"]) if store.repo(c["name"]) else None)
                                   for c in job.get("repos") or []]
    if len(cuts) > 1 or (cuts and store.main_repo and cuts[0][1] != store.main_repo):  # several repos: a part for each
        there = sessions.sessions()
        seen = "unknown" if there is None else there.get(sid)
        if seen in ("idle", "waiting"):  # blocked on input counts as a question
            seen = why(sid) or ("question" if seen == "waiting" else "idle")
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(now()))
        parts = []
        for name, repo, path in cuts:
            trunk = story_trunk(store, repo, job, tile_text) if repo else ""
            parts.append(repo_status_text(name, git_facts(path, trunk) if repo and path else None, trunk, now()))
        said = f"session `{sid}` {_doing(seen)}. " + " ".join(parts)
        said += " " + eta_text(tile_text, job.get("at") or job.get("started"), now())
        showing = screen(sid) if seen not in (None, "unknown") else ""
        return f"Status {stamp}: {said}" + (f' On its screen (rough): "{showing}".' if showing else "")
    path = job.get("worktree") or (tile_worktree(store, tile_text) or worktree(store, {"key": key}) if store.app else "")
    there = sessions.sessions()
    seen = "unknown" if there is None else there.get(sid)
    if seen in ("idle", "waiting"):
        seen = why(sid) or ("question" if seen == "waiting" else "idle")
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(now()))
    trunk = story_trunk(store, store.main_repo, job, tile_text) if store.main_repo else store.trunk
    said = status_text(sid, seen, git_facts(path, trunk) if path else None, trunk, now())
    said += " " + eta_text(tile_text, job.get("at") or job.get("started"), now())
    showing = screen(sid) if seen not in (None, "unknown") else ""  # a session that is there has a screen to read
    return f"Status {stamp}: {said}" + (f' On its screen (rough): "{showing}".' if showing else "")


def seen_sessions(state: dict) -> dict:
    """The sessions as the board last saw them, from the ledger's state: {id: "busy"} for a job at
    work and a draft drafting, "idle" for any other job with a session. A listing that runs no CLI."""
    seen = {j["id"]: "busy" if j["state"] == "started" else "idle" for j in state["jobs"] if j.get("id")}
    seen.update({d["id"]: "busy" for d in state.get("drafts", []) if d.get("state") == "working" and d.get("id")})
    return seen


def summary(store, *, sessions: Sessions = None) -> dict:
    """What the page shows: the jobs, without the tiles' text, and whether pickup is on (why:
    why_off's sentence when it is off). A story ready for review whose session isn't at work
    carries "empty" when it has nothing to merge (nothing_to_merge): its review is Close. Each job
    carries its "view" (ledger.view): its label and the actions open to it. "boards" names the
    store's two board files ({build, plan}), and "renaming" is what the page says about the move
    to Plan and Build (renaming.notice), with the sessions as listed by sessions, or by default
    as the ledger last saw them (seen_sessions). "merges" is what each master's tile offers to
    merge (ledger.merge_offers)."""
    from . import renaming
    state = ledger.Ledger(store).read()
    jobs = [{k: v for k, v in j.items() if k != "text"} for j in state["jobs"]]
    for j in jobs:
        if j.get("ready") and j["state"] in ("idle", "lost") and nothing_to_merge(store, j):
            j["empty"] = True
    for j in jobs:
        j["view"] = ledger.view(j)
    why = why_off(store)
    build, plan = store.boards
    notice = renaming.notice(store, sessions=sessions or Sessions(sessions=lambda: seen_sessions(state)))
    return {"enabled": why is None, "why": why, "jobs": jobs, "blocked": state.get("blocked", {}),
            "merges": ledger.merge_offers(state["jobs"], state.get("merges", {}), store.num, state.get("inflight") or []),
            "parked": state.get("parked", {}),
            "boards": {"build": build, "plan": plan}, "renaming": notice}
