"""Desktop reminders for tiles that are due. While the server runs, a tile on the Build or Plan
board whose `Due:` date has come, and is not in Done or archived, is announced by one
notification a day from 09:00, however pickup is set. Which ids were told which day is kept in
a state file beside the pickup ledger, in the store's .git, so it is never committed and a
restart does not repeat the day's reminders."""

import datetime
import json
import os
import shutil
import subprocess
import sys

from . import gitlog
from . import pickup
from . import tiles

REMIND_AT = datetime.time(9, 0)
STATE = "board-reminders.json"
EVERY = 60  # seconds between looks at the boards


def state_path(store):
    """In the store's .git, as the pickup ledger is; a store that isn't a repo keeps a dotfile."""
    if store.root:
        return gitlog.git_dir(store.root) / STATE
    return store.dir / ("." + STATE)


def due_now(snap, today: datetime.date) -> list:
    """The open tiles of the Build board, then the Plan board, whose own Due date is today or
    earlier, each board by due date: [{"id", "key", "title", "due"}]. A tile with no key goes by its title."""
    found = []
    for name in (snap.build, snap.plan):
        board = []
        for t in snap.tiles(name):
            when = tiles.due(t.text)
            if when and not t.done and datetime.date.fromisoformat(when) <= today:
                board.append({"id": t.key or t.title, "key": t.key, "title": t.title, "due": when})
        found += sorted(board, key=lambda item: item["due"])
    return found


def message(store_name: str, items: list, today: datetime.date) -> tuple:
    """The notification's (title, body): "2 due: PLN-140 File it; PLN-141 Renew (overdue, Dec 1)"."""
    parts = []
    for item in items:
        label = f"{item['key']} {item['title']}" if item["key"] else item["title"]
        when = datetime.date.fromisoformat(item["due"])
        if when < today:
            label += f" (overdue, {when.strftime('%b')} {when.day})"
        parts.append(label)
    return f"kandalf · {store_name}", f"{len(items)} due: " + "; ".join(parts)


def _quoted(text: str) -> str:
    """text as the inside of an AppleScript string literal."""
    return text.replace("\\", "\\\\").replace('"', '\\"')


def notify(title: str, body: str) -> bool:
    """Show a desktop notification: osascript on macOS, notify-send on Linux when it is
    installed. True if one was sent; never raises."""
    if sys.platform == "darwin":
        argv = ["osascript", "-e", f'display notification "{_quoted(body)}" with title "{_quoted(title)}"']
    elif shutil.which("notify-send"):
        argv = ["notify-send", title, body]
    else:
        return False
    try:
        return subprocess.run(argv, capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _told(path) -> dict:
    """{id: "YYYY-MM-DD"} the file holds; empty when it is missing or unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def _save(path, told: dict):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(told, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def turn(store, ctx: dict, now: datetime.datetime, notify=notify, log=pickup.log) -> list:
    """One look at the due tiles: the items reminded (empty when none). It looks at most once a
    minute (ctx["r_last"]), not before REMIND_AT, and tells each id once a day; ids no longer due
    are forgotten, so a tile that falls due again is told again. Every reminder is also logged."""
    stamp = now.timestamp()
    if now.time() < REMIND_AT or stamp - ctx.get("r_last", float("-inf")) < EVERY:
        return []
    ctx["r_last"] = stamp
    today = now.date()
    due = due_now(tiles.Snapshot.read(store), today)
    path = state_path(store)
    told = _told(path)
    told.update(ctx.get("r_told", {}))  # what this run told, should the file not take it
    day = today.isoformat()
    still = {i["id"] for i in due}
    kept = {k: v for k, v in told.items() if v >= day or k in still}  # only an earlier day's entry is forgotten
    fresh = [i for i in due if kept.get(i["id"]) != day]
    for item in fresh:
        kept[item["id"]] = day
    ctx["r_told"] = kept
    if kept != _told(path):
        try:
            _save(path, kept)
            ctx.pop("r_error", None)
        except OSError as e:
            if ctx.get("r_error") != str(e):  # once per distinct error, again after a success
                ctx["r_error"] = str(e)
                log(f"the reminders' state could not be written: {e}")
    if fresh:
        title, body = message(store.name, fresh, today)
        sent = notify(title, body)
        log(f"reminder: {body}" + ("" if sent else " (no notification could be shown)"))
    return fresh
