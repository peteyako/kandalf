"""The tile reader: what a board file's tiles are, what their lines say, and the edits that
keep a board's layout.

This is the one Python module that knows board-markdown grammar: no other module reads a tile's lines itself. board.html reads the same
wording (`parse`, `splitCard`, `tileFacts` there), so each rule that is written twice says
"same in board.html" and names its twin, and a change to one is a change to the other. tile_cases.json
holds both readers to the same cases (test_tiles.TileCases, test_page.js).

    parse(store, text)      every tile of a board file, as Tile
    model(md), base(md), is_task(md), autopilot(md), due(md), tests(md), repos(md), sessions(md), ready(md), decision(md), options(md), opted_out(md)
                            what one attribute line of a tile says
    is_pickup_column, is_decision_column, is_parked_column
                            whether a column's name says it is the pickup column, a decision column or a parked column
    session(md)             the tile's session line, as SessionLine
    take, without, insert_after, moved, with_session, with_status, with_decision, with_options, with_domain, with_key,
    with_tile, repointed    edits that return the board's text
    combine, combined_note, repoint
                            the text of stories combined into one (server only; the page sends the keys)
    domain_name(raw)        a domain's name as it will be written, or ValueError saying why not
    Snapshot                the build and plan boards and the archive log read once: the tile index, the
                            texts, the In flight tiles, a tile's lineage, the nearest line
                            of a kind up its family, what still blocks a tile and the
                            decisions made for it
"""

import datetime
import hashlib
import re
from dataclasses import dataclass, field
from functools import lru_cache

from . import store as stores

ARCHIVE_LOG = stores.ARCHIVE_LOG  # the archive log's path in a store

# The columns that mean under way, however they are spelt: In flight, in-flight, In progress (or a slip
# of it, "In progrees"), Doing, WIP, Working, Underway, Ongoing, Active; never one that says "not".
IN_FLIGHT_RE = re.compile(r"^(?!.*\bnot\b).*\b(?:in[\s_-]*flight|progre\w*|doing|wip|working|under[\s_-]*way|ongoing|active)\b", re.I)  # same in board.html (IN_FLIGHT_RE there)
DONE_COL_RE = re.compile(r"^(?!.*\bnot\b).*\b(?:done|shipped|completed?|finished|closed|merged|released|deployed|delivered|resolved)\b", re.I)  # same in board.html (DONE_COL_RE there): Done, Shipped, Merged...; never "Not done"
PARKED_COL_RE = re.compile(r"^(?!.*\bnot\b).*\b(?:parked|parking|on[\s_-]*hold|holding|held|shelved)\b", re.I)  # same in board.html (PARKED_COL_RE there): Parked, On hold, Shelved...; never "Not parked"
# The columns that hold decisions to make: Decisions, Design decision, Decide; never "Not a decision".
DECISION_COL_RE = re.compile(r"^(?!.*\bnot\b).*\b(?:decisions?|decide)\b", re.I)  # same in board.html (DECISION_COL_RE there)
TILE_HEAD_RE = re.compile(r"^(?:P[1-4] )?(?:~\d+(?:\.\d+)?(?:-\d+(?:\.\d+)?)?[hdw] )?(.*)$")  # priority and estimate before a title

OPT_OUT_RE = re.compile(r"\bno pickup\b", re.I)
# A tile says its story is finished and waiting for review with a line of its own that
# starts "Ready for review" (the session writes "**Ready for review:** <gate results>").
# board.html reads the same wording (READY_RE there) and outlines the tile.
READY_RE = re.compile(r"^\s+(?:\*\*)?Ready for review\b[:.]?(?:\*\*)?[:.]?[ \t]*(.*)$", re.I | re.M)
REPOS_RE = re.compile(r"^[ \t]+repos?:[ \t]*(\S.*?)\.?[ \t]*$", re.I | re.M)  # same in board.html (REPOS_RE there)
# A tile picks its own model with a line of its own, "Model: sonnet" (an alias or a full model id).
MODEL_RE = re.compile(r"^[ \t]+model:[ \t]*`?([A-Za-z0-9][A-Za-z0-9._\[\]-]*)`?\.?[ \t]*$", re.I | re.M)  # same in board.html (MODEL_RE there)
# A tile picks the branch its story is cut from and merged into with a line of its own, "Base: feature-x".
BASE_RE = re.compile(r"^[ \t]+base:[ \t]*`?([A-Za-z0-9_][A-Za-z0-9._/-]*?)`?\.?[ \t]*$", re.I | re.M)  # same in board.html (BASE_RE there)
# An autopilot story names the branch it is cut from and lands on, instead of the store's trunk, with a line of its own, "Trunk: release".
TRUNK_RE = re.compile(r"^[ \t]+trunk:[ \t]*`?([A-Za-z0-9_][A-Za-z0-9._/-]*?)`?\.?[ \t]*$", re.I | re.M)  # same in board.html (TRUNK_RE there)
TASK_RE = re.compile(r"^[ \t]+task\.?[ \t]*$", re.I | re.M)  # same in board.html (TASK_RE there)
# A tile says its story runs to done without a person with a line of its own, "Autopilot".
AUTOPILOT_RE = re.compile(r"^[ \t]+autopilot\.?[ \t]*$", re.I | re.M)  # same in board.html (AUTOPILOT_RE there)
DUE_RE = re.compile(r"^[ \t]+due:[ \t]*`?(\d{4}-\d\d-\d\d)`?\.?[ \t]*$", re.I | re.M)  # same in board.html (DUE_RE there)
# A tile says how much of the suite its merge runs with a line of its own, "Tests: full" or "Tests: affected".
TESTS_RE = re.compile(r"^[ \t]+tests:[ \t]*`?(full|affected)`?\.?[ \t]*$", re.I | re.M)  # same in board.html (TESTS_RE there)
# "Domain: Admin": the part of the product a story is in, which the story map groups by.
DOMAIN_RE = re.compile(r"^[ \t]+domain:[ \t]*`?([A-Za-z0-9][^`\n]{0,38}?)`?\.?[ \t]*$", re.I | re.M)  # same in board.html (DOMAIN_RE there)
SESSIONS_RE = re.compile(r"^[ \t]+sessions:[ \t]*`?(\d+)`?\.?[ \t]*$", re.I | re.M)  # a master's "Sessions: 3" line, same in board.html (SESSIONS_RE there)

# The session line the server writes into a tile, an indented line of its own (SESSION_RE in
# board.html). A description that quotes "Claude session `abc`" is not one.
SESSION_LINE_RE = re.compile(r"^[ \t]+(Claude|Copilot|Antigravity) session `([0-9a-f]{6,})`: `[^`]+`", re.M)  # same in board.html (SESSION_RE)
SESSION_BRANCH_RE = re.compile(r"Branch `([^`]+)`, worktree `([^`]+)`")
SESSION_REPOS_RE = re.compile(r"Branch `([^`]+)`, worktrees ([^`,]+? `[^`]+`(?:, [^`,]+? `[^`]+`)*)\.")
SESSION_ANY_BRANCH_RE = re.compile(r"Branch `([^`]+)`")
STATUS_LINE_RE = re.compile(r"^[ \t]+\*\*Status \d{4}-\d\d-\d\d \d\d:\d\d:\*\*(?:[ \t]|$)")  # same in board.html (STATUS_RE there)
# A decision answered in place: an indented "**Decision 2026-11-23:** text" line. The last one is the answer.
DECISION_LINE_RE = re.compile(r"^[ \t]+\*\*Decision (\d{4}-\d\d-\d\d):\*\*(?:[ \t]+(.*))?$", re.M)  # same in board.html (DECISION_RE there)


@dataclass(frozen=True)
class Tile:
    """One tile of a board file. start and end are its line range, without the blank lines
    after it; text is those lines. parent is the first master its text says it is part of
    that is not itself, links the keys it says it moves with, mentions the other keys its
    text names (sorted), blockers the keys it says it is blocked by (in the order written, each
    once), done whether it is in a Done column or on the archive log."""
    key: str | None
    column: str | None
    start: int
    end: int
    text: str
    title: str
    parent: str | None
    links: list = field(default_factory=list)
    mentions: list = field(default_factory=list)
    blockers: list = field(default_factory=list)
    done: bool = False


@dataclass(frozen=True)
class SessionLine:
    """What a tile's session line says: the agent's name as written ("Claude"), the session's
    id, its branch (None if the line names none) and its cuts, [(repo name, worktree label)]:
    one per repo in the several-worktrees form, one with no repo name (None) in the old form."""
    agent: str
    id: str
    branch: str | None
    cuts: list


# A tile's options block: an indented "**Options 2026-11-23:**" line (recommends, research link, the
# note it was asked with) and the option lines directly under it.
OPTIONS_LINE_RE = re.compile(r"^[ \t]+\*\*Options (\d{4}-\d\d-\d\d):\*\*(?:[ \t]+(.*))?$")  # same in board.html (OPTIONS_RE there)
OPTION_ITEM_RE = re.compile(r"^[ \t]+[-*] \*\*([A-H])\. (.+?)\*\*(?:[ \t]+(.*))?$")  # same in board.html (OPTION_RE there)
_OPTIONS_RECOMMENDS_RE = re.compile(r"\brecommends ([A-H])\.")
_OPTIONS_DOC_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
_OPTIONS_ASKED_RE = re.compile(r"Asked: (.*)$")


def _options_spans(lines: list) -> list:
    """The (start, end) line ranges of the options blocks in a list of lines: an Options line and
    the option lines directly under it. Any other line ends a block. Same in board.html
    (optionsSpans there)."""
    spans, i = [], 0
    while i < len(lines):
        if OPTIONS_LINE_RE.match(lines[i]):
            end = i + 1
            while end < len(lines) and OPTION_ITEM_RE.match(lines[end]):
                end += 1
            spans.append((i, end))
            i = end
        else:
            i += 1
    return spans


def _without_options(md: str) -> str:
    """The tile's markdown without the lines of its options block, which quote other tiles' words
    (same in board.html: withoutOptions)."""
    lines = md.split("\n")
    drop = {i for a, b in _options_spans(lines) for i in range(a, b)}
    return "\n".join(x for i, x in enumerate(lines) if i not in drop)


@lru_cache(maxsize=None)
def _patterns(key: str) -> tuple:
    k = re.escape(key)
    head = re.compile(rf"^[-*] (?:\[[ xX]\] )?({k}-\d+) ")  # the whole key opening a tile line
    keys = re.compile(rf"\b{k}-(\d+)\b")  # a key anywhere in a line
    keyed = re.compile(rf"^({k}-\d+) ")  # the key a tile's text (after "- [ ] ") opens with
    # Linked tiles: "Moves with PLN-74" (or "PLN-74, PLN-75 and PLN-76") moves with those tiles.
    link = re.compile(rf"\bmoves with\s+({k}-\d+(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+){k}-\d+)*)", re.I)  # same in board.html (LINK_RE there)
    # Master tiles: "Part of PLN-70" makes a tile a sub-story of PLN-70. Only the first counts.
    part = re.compile(rf"\bpart of\s+({k}-\d+)\b", re.I)  # same in board.html (PART_RE there)
    number = re.compile(rf"^[-*] (?:\[[ xX]\] )?{k}-(\d+) ", re.M)  # the number of a key opening a tile line, anywhere in a file
    # Blocked tiles: "Blocked by PLN-30" (or "PLN-30, PLN-31 and PLN-32") waits on those tiles.
    blocked = re.compile(rf"\bblocked by\s+({k}-\d+(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+){k}-\d+)*)", re.I)  # same in board.html (BLOCKED_RE there)
    return head, keys, keyed, link, part, number, blocked


def _title(store, md: str) -> str:
    """A tile's title, plain: its first line without the checkbox, key, priority, estimate
    and bold (the page's splitCard)."""
    keyed = _patterns(store.key)[2]
    line = re.sub(r"^[-*] (?:\[[ xX]\] )?", "", md.split("\n", 1)[0])
    rest = TILE_HEAD_RE.match(keyed.sub("", line)).group(1)
    bold = re.match(r"^\*\*(.+?)\*\*", rest)
    title = re.sub(r"[.:]$", "", bold.group(1)) if bold else rest
    return re.sub(r"\*\*|`", "", title)


def parse(store, text: str, *, file: str = "") -> list:
    """Every tile of a board file, in order. A tile line starts "- " or "* ", and its key is
    read the same way in both. file is the board's path in the store (by default a board that
    is not the archive log): the archive log's tiles are done."""
    head, keys, _, link, part, _, blocked = _patterns(store.key)
    lines, out, column, i = text.replace("\r\n", "\n").split("\n"), [], None, 0  # a CRLF file reads as the page reads it
    while i < len(lines):
        line = lines[i]
        if line.startswith("## "):
            column = line[3:].strip()
        elif column is not None and re.match(r"^[-*] ", line):
            end = i + 1
            while end < len(lines) and (not lines[end].strip() or lines[end][0] in " \t"):
                end += 1
            while not lines[end - 1].strip():
                end -= 1
            md = "\n".join(lines[i:end])
            m = head.match(line)
            key = m.group(1) if m else None
            others = {k.group(0) for k in keys.finditer(md)} - {key}
            plain = _without_options(md)  # "Part of" and "Moves with" are not read from the options block
            moves = []
            for found in link.finditer(plain):
                for other in keys.finditer(found.group(1)):
                    if other.group(0) != key and other.group(0) not in moves:
                        moves.append(other.group(0))
            # The session, Status, Ready for review and decision lines quote other tiles' words, not this tile's.
            own = "\n".join(x for x in md.split("\n") if not (
                SESSION_LINE_RE.match(x) or STATUS_LINE_RE.match(x) or READY_RE.match(x) or DECISION_LINE_RE.match(x)))
            own = _without_options(own)
            blocking = []
            for found in blocked.finditer(own):
                for other in keys.finditer(found.group(1)):
                    if other.group(0) != key and other.group(0) not in blocking:
                        blocking.append(other.group(0))
            out.append(Tile(
                key=key, column=column, start=i, end=end, text=md, title=_title(store, md),
                parent=next((p.group(1) for p in part.finditer(plain) if p.group(1) != key), None),
                links=moves, mentions=sorted(others, key=store.num), blockers=blocking,
                done=file == ARCHIVE_LOG or bool(DONE_COL_RE.search(column))))
            i = end
            continue
        i += 1
    return out


def numbers(store, text: str) -> list:
    """The number of every key that opens a tile line in a board file, under a column or not.
    Prose that mentions a key doesn't count."""
    return [int(n) for n in _patterns(store.key)[5].findall(text)]


def head_re(store) -> re.Pattern:
    """The pattern for a tile line that opens with a key: group 1 is the key."""
    return _patterns(store.key)[0]


def opening_key(store, line: str):
    """The key a tile's first line opens with (after its bullet and checkbox), or None."""
    found = head_re(store).match(line)
    return found.group(1) if found else None


def with_key(line: str, key: str) -> str:
    """A tile's first line with a key put in after its bullet and checkbox."""
    m = re.match(r"^([-*] (?:\[[ xX]\] )?)(.*)$", line)
    return f"{m.group(1)}{key} {m.group(2)}"


def climb(parent_of, key: str) -> list:
    """The keys above a key, nearest first: its master, its master's master. parent_of(key)
    is the key a tile is part of, or None. It stops at the first repeat, so a ring of masters
    ends where it began. A master with no tile of its own is the last one named."""
    out, seen, up = [], {key}, parent_of(key)
    while up and up not in seen:
        out.append(up)
        seen.add(up)
        up = parent_of(up)
    return out


def linked(tile_lists) -> dict:
    """{"KEY-NN": [the keys it moves with]} over these lists of tiles, for every tile in a
    group of two or more. A link counts in both directions and chains."""
    edges = {}
    for tiles in tile_lists:
        for t in tiles:
            if t.key is None:  # an unkeyed tile has no place in a group (the page skips it too)
                continue
            for other in t.links:
                edges.setdefault(t.key, set()).add(other)
                edges.setdefault(other, set()).add(t.key)
    out = {}
    for key in edges:
        seen, todo = {key}, [key]
        while todo:
            for other in edges[todo.pop()]:
                if other not in seen:
                    seen.add(other)
                    todo.append(other)
        out[key] = sorted(seen - {key})
    return out


# ---------- a tile's attribute lines ----------
def model(md: str):
    """The model a tile's own "Model: x" line names, or None."""
    found = MODEL_RE.search(md or "")
    return found.group(1) if found else None


def base(md: str):
    """The branch the first "Base: x" line in md names, or None if there is no such line."""
    found = BASE_RE.search(md or "")
    return found.group(1) if found else None


def trunk(md: str):
    """The branch the first "Trunk: x" line in md names, or None: the branch an autopilot story is cut
    from and lands on instead of the store's trunk. Given a family text, a master's line counts for its sub-story."""
    found = TRUNK_RE.search(md or "")
    return found.group(1) if found else None


def is_task(md: str) -> bool:
    """Whether the tile's own text has a "Task" line: a tile that is never given to an agent."""
    return bool(TASK_RE.search(md or ""))


def autopilot(md: str) -> bool:
    """Whether md has an "Autopilot" line: the story, and every sub-story under it, runs to done
    without a person (autopilot.py). Given a family text, a master's line counts for its sub-story."""
    return bool(AUTOPILOT_RE.search(md or ""))


def due(md: str):
    """The date the first "Due: 2026-12-15" line in md names, as written, or None if there is no
    such line or its date is not a real one (2026-02-30) or has a year before 1000."""
    found = DUE_RE.search(md or "")
    if not found:
        return None
    try:
        when = datetime.date.fromisoformat(found.group(1))
    except ValueError:
        return None
    return found.group(1) if when.year >= 1000 else None  # same in board.html (dueOf there)


def tests(md: str):
    """What the first "Tests: full" or "Tests: affected" line in md says, in lower case, or
    None if there is no such line."""
    found = TESTS_RE.search(md or "")
    return found.group(1).lower() if found else None


def domain(md: str):
    """What the first "Domain: name" line in md names, as written, or None if there is no such line."""
    found = DOMAIN_RE.search(md or "")
    return found.group(1).strip() if found else None


def repos(md: str):
    """The repos named on the first "Repos: a, b" line in md, in order, any case, no
    duplicates. None if there is no such line."""
    found = REPOS_RE.search(md or "")
    if not found:
        return None
    names = []
    for name in re.split(r"[,\s]+", found.group(1).replace("`", "")):
        if name and name.lower() not in [n.lower() for n in names]:
            names.append(name)
    return names


def sessions(md: str):
    """How many sessions a master's "Sessions: n" line allows at once, or None."""
    found = SESSIONS_RE.search(md or "")
    return int(found.group(1)) if found else None


def ready(md: str):
    """What a tile's "Ready for review" line says, "" if it says nothing more, None if the
    tile has no such line."""
    found = READY_RE.search(md or "")
    return found.group(1).strip() if found else None


def decision(md: str):
    """What a tile's last "Decision <date>:" line says, as {"date", "text"} (text "" if the line
    says nothing more), None if the tile has no such line."""
    found = DECISION_LINE_RE.findall(md or "")
    return {"date": found[-1][0], "text": found[-1][1].strip()} if found else None


def options(md: str):
    """What a tile's first Options line and the option lines under it say, as {"date",
    "recommends", "doc", "asked", "items": [{"letter", "title", "summary"}]} (recommends, doc and
    asked None when absent), None if the tile has no Options line. Same in board.html (optionsOf)."""
    lines = (md or "").split("\n")
    spans = _options_spans(lines)
    if not spans:
        return None
    a, b = spans[0]
    m = OPTIONS_LINE_RE.match(lines[a])
    rest = m.group(2) or ""
    asked = _OPTIONS_ASKED_RE.search(rest)
    head = rest[:asked.start()] if asked else rest
    rec, doc = _OPTIONS_RECOMMENDS_RE.search(head), _OPTIONS_DOC_RE.search(head)
    items = []
    for x in lines[a + 1:b]:
        i = OPTION_ITEM_RE.match(x)
        items.append({"letter": i.group(1), "title": re.sub(r"\.$", "", i.group(2)), "summary": (i.group(3) or "").strip()})
    return {"date": m.group(1), "recommends": rec.group(1) if rec else None, "doc": doc.group(1) if doc else None,
            "asked": asked.group(1).strip() if asked else None, "items": items}


def opted_out(md: str) -> bool:
    """Whether the text says "No pickup"."""
    return bool(OPT_OUT_RE.search(md or ""))


# ---------- columns ----------
def is_pickup_column(store, name: str) -> bool:
    """Whether a column's tiles are picked up: the one the store's "pickupColumn" names (any
    case), else any In flight column (IN_FLIGHT_RE). board.html asks the same (isPickupColumn)."""
    if store.pickup_column:
        return name.strip().lower() == store.pickup_column.lower()
    return bool(IN_FLIGHT_RE.search(name))


def is_decision_column(name: str) -> bool:
    """Whether a column holds decisions to make (DECISION_COL_RE). board.html asks the same
    (isDecisionCol)."""
    return bool(DECISION_COL_RE.search(name))


def is_parked_column(store, name: str) -> bool:
    """Whether a column holds parked tiles: its name matches PARKED_COL_RE and it is neither the
    pickup column nor a Done column. board.html asks the same (isParkedCol)."""
    return bool(PARKED_COL_RE.search(name)) and not is_pickup_column(store, name) and not DONE_COL_RE.search(name)


# ---------- the session line ----------
def session(md: str):
    """The session line of a tile's markdown as SessionLine, or None. Reads the
    one-worktree form (Branch `b`, worktree `w`) and the several-worktrees form (Branch `b`,
    worktrees api `a`, web `w`). Only an indented line of its own counts."""
    found = SESSION_LINE_RE.search(md or "")
    if not found:
        return None
    line = md[found.start():].split("\n", 1)[0]
    several = SESSION_REPOS_RE.search(line)
    if several:
        cuts = [(name.strip(), label) for name, label in re.findall(r"([^`,]+?) `([^`]+)`", several.group(2))]
        return SessionLine(found.group(1), found.group(2), several.group(1), cuts)
    one = SESSION_BRANCH_RE.search(line)
    if one:
        return SessionLine(found.group(1), found.group(2), one.group(1), [(None, one.group(2))])
    named = SESSION_ANY_BRANCH_RE.search(line)
    return SessionLine(found.group(1), found.group(2), named.group(1) if named else None, [])


# ---------- edits ----------
def _tile(store, text: str, key: str):
    return next((t for t in parse(store, text) if t.key == key), None)


def without(text: str, tiles) -> str:
    """The board without these tiles (Tile entries of this text), layout kept."""
    lines = text.split("\n")
    for t in sorted(tiles, key=lambda t: t.start, reverse=True):
        del lines[t.start:t.end]
        at = t.start  # the column's last tile leaves two blank lines behind: keep one
        if 0 < at < len(lines) and not lines[at - 1].strip() and not lines[at].strip():
            del lines[at]
    return "\n".join(lines)


def take(store, text: str, keys) -> tuple:
    """(the board without the tiles that have these keys, those tiles' markdown in board
    order). The board keeps its layout, so it still round-trips through board.html."""
    taken = [t for t in parse(store, text) if t.key in keys]
    return without(text, taken), [t.text for t in taken]


def insert_after(store, text: str, key: str, tile_mds) -> str:
    """Put tiles straight after the tile with this key, in order."""
    at = _tile(store, text, key)
    if at is None:
        raise KeyError(f"no {key} tile")
    lines = text.split("\n")
    lines[at.end:at.end] = [line for md in tile_mds for line in md.split("\n")]
    return "\n".join(lines)


def moved(store, text: str, key: str, column: str) -> str:
    """The board with the tile that has this key at the top of the column with this name (any
    case). Only the tile's own lines move: a column heading after it stays where it is, so no
    other tile changes column. A board with no such tile raises KeyError, one with no such
    column ValueError; a tile already at the top of the column leaves the board as it was."""
    found = parse(store, text)
    tile = next((t for t in found if t.key == key), None)
    if tile is None:
        raise KeyError(f"no {key} tile")
    names = [line[3:].strip() for line in text.split("\n") if line.startswith("## ")]
    name = next((n for n in names if n.lower() == column.strip().lower()), None)
    if name is None:
        raise ValueError(f"no {column.strip()} column: the board has {', '.join(names)}")
    if next((t for t in found if t.column == name), None) is tile:
        return text
    lines = without(text, [tile]).split("\n")
    head = next(i for i, line in enumerate(lines) if line.startswith("## ") and line[3:].strip() == name)
    rest = head + 1
    while rest < len(lines) and not lines[rest].strip():
        rest += 1
    after = lines[rest:]
    gap = [] if after and re.match(r"^[-*] ", after[0]) else [""]  # tiles sit back to back; a heading or the end gets a blank line
    return "\n".join(lines[:head + 1] + [""] + tile.text.split("\n") + gap + after)


def with_session(store, text: str, key: str, line: str) -> str:
    """The board with a session line (indented, as the server writes it) in the tile with
    this key: after the description and before the first sub-task. It replaces the line an
    earlier session left. A board with no such tile comes back as it was."""
    tile = _tile(store, text, key)
    if tile is None:
        return text
    if not line[:1].isspace():
        line = "  " + line  # an unindented line would end the tile
    lines = text.split("\n")
    body = [x for x in lines[tile.start + 1:tile.end] if not SESSION_LINE_RE.match(x)]
    at = next((i for i, x in enumerate(body) if re.match(r"^  [-*] ", x)), len(body))
    body.insert(at, line)
    lines[tile.start + 1:tile.end] = body
    return "\n".join(lines)


def with_status(store, text: str, key: str, line: str) -> str:
    """The board with a tile's status (pickup.status, "Status <date> <time>: ...") written in
    right under its session line (as its last line, if it has none), its stamp in bold,
    replacing the status it had."""
    tile = _tile(store, text, key)
    if tile is None:
        return text
    lines = text.split("\n")
    body = [x for x in lines[tile.start + 1:tile.end] if not STATUS_LINE_RE.match(x)]
    at = next((i for i, x in enumerate(body) if SESSION_LINE_RE.match(x)), None)
    body.insert(len(body) if at is None else at + 1, "  " + re.sub(r"^(Status \S+ \S+:)", r"**\1**", line))
    lines[tile.start + 1:tile.end] = body
    return "\n".join(lines)


def with_decision(md: str, answer: str, date: str) -> str:
    """A tile's markdown with its answer as the last line, "  **Decision <date>:** <answer>", and
    its opening "[ ]" ticked (a tile with no box keeps none). The answer is folded to one line:
    every run of whitespace, newlines included, becomes one space. An earlier decision stays above."""
    folded = " ".join((answer or "").split())
    lines = md.rstrip("\n").split("\n")
    lines[0] = re.sub(r"^(\s*[-*+] )\[ \]", r"\1[x]", lines[0], count=1)
    lines.append(f"  **Decision {date}:** {folded}")
    return "\n".join(lines)


def options_block(date: str, items: list, recommends=None, doc=None, asked=None) -> list:
    """The lines of an options block, indented as the server writes them: the Options line, then
    one line per item ({"letter", "title", "summary"}). Everything is folded to one line."""
    fold = lambda x: " ".join((x or "").split())
    head = f"  **Options {date}:**"
    if not items:
        head += " the draft gave no options."
    if recommends:
        head += f" recommends {recommends}."
    if doc:
        head += f" [Research]({doc})"
    if fold(asked):
        head += f" Asked: {fold(asked)}"
    out = [head]
    for it in items:
        title = fold(it["title"])
        title += "" if title.endswith((".", "?", "!")) else "."
        out.append(f"  - **{it['letter']}. {title}**" + (f" {fold(it['summary'])}" if fold(it["summary"]) else ""))
    return out


def with_options(store, text: str, key: str, block: list) -> str:
    """The board with an options block (options_block) in the tile with this key: after the
    description and before the first tick-box sub-task. It replaces a block already on the tile,
    wherever that is. A board with no such tile comes back as it was."""
    tile = _tile(store, text, key)
    if tile is None:
        return text
    lines = text.split("\n")
    body = lines[tile.start + 1:tile.end]
    drop = {i for a, b in _options_spans(body) for i in range(a, b)}
    body = [x for i, x in enumerate(body) if i not in drop]
    at = next((i for i, x in enumerate(body) if re.match(r"^  [-*] \[[ xX]\] ", x)), len(body))
    body[at:at] = block
    lines[tile.start + 1:tile.end] = body
    return "\n".join(lines)


# The lines a tile's description ends before: a sub-task, the session line, a status, ready, options or
# decision line, or the archive's stamp.
AFTER_DESCRIPTION_RE = re.compile(r"^(?:  [-*] |[ \t]+(?:\*\*Status|\*\*Ready for review|Ready for review|\*\*Options|\*\*Decision|Archived ))")


def domain_name(raw: str) -> str:
    """A domain's name as it will be written: raw trimmed. Raises ValueError with a sentence
    saying why when it is empty, starts with anything but a letter or a digit, holds a backtick
    or a line break, is over 39 characters or ends in a full stop. Same rule in board.html
    (domainName there); the cases are tile_cases.json's domainNames."""
    name = (raw or "").strip()
    if not name:
        raise ValueError("A domain needs a name.")
    if not re.match(r"[A-Za-z0-9]", name):
        raise ValueError("A domain's name starts with a letter or a digit.")
    if "`" in name or "\n" in name or "\r" in name:
        raise ValueError("A domain's name can't hold a backtick or a line break.")
    if len(name) > 39:
        raise ValueError("A domain's name is at most 39 characters.")
    if name.endswith("."):
        raise ValueError("A domain's name can't end in a full stop.")
    return name


_TITLE_HEAD_RE = re.compile(r"^((?a:[A-Za-z][\w&-]*))(?=[ :])[^:]{0,30}:\s")  # \w ASCII as in JS; \s Unicode as in JS  # same in board.html (tileDomains' head)


def tile_domains(index: dict) -> dict:
    """Each tile's domain as the map draws it, {key: name or ""}, for an index of {key: {"title",
    "parent", "domain"}} (Snapshot.index): its own Domain line, else its master's domain, else
    the first word before the colon in its title ("Admin: analytics") when two masters or three
    stories start with that word. Names that differ only in case are one domain, spelt as the
    first met. Same in board.html (tileDomains there); the cases are tile_cases.json's tileDomains."""
    def head(t):
        found = _TITLE_HEAD_RE.match(t.get("title") or "")
        return found.group(1) if found else ""
    masters = {t["parent"] for t in index.values() if t.get("parent")}
    stories, led = {}, {}
    for k, t in index.items():
        h = head(t).lower()
        if h:
            stories[h] = stories.get(h, 0) + 1
            if k in masters:
                led[h] = led.get(h, 0) + 1
    spelt, out = {}, {}

    def shared(h):
        return led.get(h, 0) >= 2 or stories.get(h, 0) >= 3

    def find(k, seen):
        if k in out:
            return out[k]
        t, up = index[k], index[k].get("parent")
        up = up if up and up in index and up not in seen else None
        if t.get("domain"):
            d = spelt.setdefault(t["domain"].lower(), t["domain"])
        elif up:
            seen.add(k)
            d = find(up, seen)
        else:
            d = ""
        if not d and shared(head(t).lower()):
            d = spelt.setdefault(head(t).lower(), head(t))
        out[k] = d
        return d
    for k in index:
        find(k, set())
    return out


def with_domain(store, text: str, key: str, name) -> str:
    """The board with the tile with this key in the domain name: its first Domain: line
    replaced by "  Domain: name", or one added as the last line of its description (before a
    sub-task, the session line, a status, ready, options or decision line or the archive's
    stamp). None takes the first Domain: line off. A name domain_name refuses raises its
    ValueError. A board with no such tile, or where nothing would change, comes back as it was."""
    if name is not None:
        name = domain_name(name)
    tile = _tile(store, text, key)
    if tile is None:
        return text
    lines = text.split("\n")
    body = lines[tile.start + 1:tile.end]
    found = next((i for i, x in enumerate(body) if DOMAIN_RE.match(x)), None)
    if name is None:
        if found is None:
            return text
        del body[found]
    elif found is not None:
        if domain(body[found]) == name:
            return text
        body[found] = f"  Domain: {name}"
    else:
        at = next((i for i, x in enumerate(body) if AFTER_DESCRIPTION_RE.match(x) or SESSION_LINE_RE.match(x)), len(body))
        while at == len(body) and at > 0 and not body[at - 1].strip():
            at -= 1  # not after the blank lines that end the tile
        body.insert(at, f"  Domain: {name}")
    lines[tile.start + 1:tile.end] = body
    return "\n".join(lines)


# ---------- combining stories ----------
SUBTASK_RE = re.compile(r"^([ \t]+)[-*] \[[ xX]\] ")
# Where a tile's description ends: its first sub-task, session, status, ready, options, decision,
# handoff or archive-stamp line.
DESCRIPTION_END_RE = re.compile(r"^[ \t]+(?:[-*] \[[ xX]\] |\*\*Status|\*\*Ready for review|Ready for review|\*\*Options|\*\*Decision|Handoff:|Archived )")
_ATTRIBUTE_RES = (DOMAIN_RE, REPOS_RE, MODEL_RE, BASE_RE, TRUNK_RE, TESTS_RE, SESSIONS_RE, AUTOPILOT_RE)
_NO_PICKUP_RE = re.compile(r"[ \t]*\bno pickup\b[.,;]?", re.I)


def _quoting(lines: list) -> set:
    """The indexes of the lines that quote other tiles' words, which no reference is read from:
    the session, status, ready and decision lines and the options block (what parse skips)."""
    out = {i for i, x in enumerate(lines) if SESSION_LINE_RE.match(x) or STATUS_LINE_RE.match(x)
           or READY_RE.match(x) or DECISION_LINE_RE.match(x)}
    out.update(i for a, b in _options_spans(lines) for i in range(a, b))
    return out


def _fenced(lines: list) -> set:
    """The indexes of the lines inside a fenced code block, fences included: what they say is
    text, never a sub-task, an attribute or a reference."""
    out, inside = set(), False
    for i, x in enumerate(lines):
        if re.match(r"^\s*(```|~~~)", x):
            out.add(i)
            inside = not inside
        elif inside:
            out.add(i)
    return out


def _unique(keys) -> list:
    return list(dict.fromkeys(keys))


def _edit_refs(store, lines: list, which: str, fn) -> list:
    """The lines with each "Part of", "Moves with" or "Blocked by" phrase (which: part, link, blocked)
    given the keys fn(keys) answers, in place of the keys it names; a phrase fn leaves with no key
    goes, with the full stop after it, and a line left empty goes too. The first line is never dropped."""
    _, keys, _, link, part, _, blocked = _patterns(store.key)
    rx = {"part": part, "link": link, "blocked": blocked}[which]
    skip, out = _quoting(lines) | _fenced(lines), []
    for i, line in enumerate(lines):
        new = line
        for m in ([] if i in skip else reversed(list(rx.finditer(line)))):
            was = [k.group(0) for k in keys.finditer(m.group(1))]
            want = fn(was)
            if want == was:
                continue
            if want:
                new = new[:m.start(1)] + ", ".join(want) + new[m.end(1):]
                continue
            end = m.end() + (1 if m.end() < len(new) and new[m.end()] in ".,;" else 0)
            before, after = new[:m.start()], new[end:]
            if before.strip():
                before = before.rstrip(" \t")
                after = after if not after or after[0] in " \t" else " " + after
            else:
                after = after.lstrip(" \t")
            new = before + after
        if new.strip() or i == 0 or not line.strip():
            out.append(new)
    return out


def _refs(store, lines: list, which: str) -> list:
    """The keys the lines' phrases of this kind name, each once, in order."""
    found = []
    _edit_refs(store, lines, which, lambda keys: found.extend(keys) or keys)
    return _unique(found)


def _description_end(lines: list) -> int:
    """The index where a tile's description ends (after its last description line, the blank
    lines before the next part left out): its end when it has no such part."""
    fenced = _fenced(lines)
    at = next((i for i, x in enumerate(lines) if i and i not in fenced and (DESCRIPTION_END_RE.match(x) or SESSION_LINE_RE.match(x))), len(lines))
    while at > 1 and not lines[at - 1].strip():
        at -= 1
    return at


def _subtasks(lines: list) -> list:
    """The (start, end) line ranges of a tile's sub-tasks: a checkbox line and the lines indented
    deeper under it."""
    spans, i, fenced = [], 1, _fenced(lines)
    while i < len(lines):
        m = SUBTASK_RE.match(lines[i]) if i not in fenced else None
        if not m:
            i += 1
            continue
        end = i + 1
        while end < len(lines) and lines[end].strip() and len(lines[end]) - len(lines[end].lstrip()) > len(m.group(1)) \
                and not DESCRIPTION_END_RE.match(lines[end]):
            end += 1
        spans.append((i, end))
        i = end
    return spans


def opening(store, md: str):
    """The key a tile's markdown opens with, or None."""
    return opening_key(store, md.split("\n", 1)[0])


def combine(store, survivor_md: str, others_md, repos=None, has_master=False, title=None) -> str:
    """The survivor's markdown with the other stories (their markdown, in key order) combined into it.
    The survivor keeps its title, priority, estimate, Part of, Model, Base, Tests and Sessions lines.
    Its description gets each other story's description as a paragraph that starts "From PLN-NN
    (Title):" (a story with none says just that). Its sub-tasks are followed by theirs, ticks kept.
    Blocked by and Moves with name the keys all of them did, never one of the stories combined. repos,
    when given, is the list the survivor's Repos line is to say (the caller works out what every story
    combined works in); a survivor with a master takes its Domain from it, so only one without gets the
    survivor's own, else the first other's that has one. Its Due stays, else it takes the earliest
    of the others' (their own Due lines, and their Task lines, are not carried over). What
    belongs to a story's own work (session, status, ready for review, options, decision, handoff and
    "No pickup" lines, Part of) is left behind with the story. Not read in board.html: the page
    sends the server the stories to combine. title, when given, is the survivor's new title (already
    valid: serve.valid_title), written as its bold with the rest of its first line kept."""
    sk = opening(store, survivor_md)
    others = [(opening(store, md), md.split("\n")) for md in others_md]
    combined = {sk, *(k for k, _ in others)}
    keyed = _patterns(store.key)[2]

    # What the other stories say, with their Part of, Blocked by and Moves with taken out.
    extra = {"blocked": [], "link": []}
    cleaned = []
    for key, lines in others:
        for which in ("part", "blocked", "link"):
            if which != "part":
                extra[which] += _refs(store, lines, which)
            lines = _edit_refs(store, lines, which, lambda _: [])
        cleaned.append((key, [x for x in lines if not (DUE_RE.match(x) and due(x)) and not TASK_RE.match(x)]))

    lines = survivor_md.split("\n")
    for which in ("blocked", "link"):
        mine = _refs(store, lines, which)
        want = [k for k in _unique(mine + extra[which]) if k not in combined]
        seen = []
        lines = _edit_refs(store, lines, which, lambda ks: [] if seen else (seen.append(1) or want))
        extra[which] = [] if seen else want  # a phrase of its own for what the survivor had no place for

    added = []
    if extra["blocked"]:
        added.append(f"  Blocked by {', '.join(extra['blocked'])}.")
    if extra["link"]:
        added.append(f"  Moves with {', '.join(extra['link'])}.")
    if domain(survivor_md) is None and not has_master:
        first = next((d for d in (domain("\n".join(x)) for _, x in cleaned) if d), None)
        if first:
            added.append(f"  Domain: {first}")
    if due(survivor_md) is None:
        earliest = min(filter(None, (due(md) for md in others_md)), default=None)
        if earliest:
            added.append(f"  Due: {earliest}")
    if repos:
        at = next((i for i, x in enumerate(lines) if REPOS_RE.match(x)), None)
        if at is None:
            added.append(f"  Repos: {', '.join(repos)}")
        else:
            lines[at] = f"  Repos: {', '.join(repos)}"

    paragraphs, tasks = [], []
    for key, olines in cleaned:
        quoted = _quoting(olines)
        fenced = _fenced(olines)
        spans = _subtasks(olines)
        inside = {i for a, b in spans for i in range(a, b)}
        for a, b in spans:
            tasks += olines[a:b]
        rest = re.sub(r"^[-*] (?:\[[ xX]\] )?", "", olines[0])
        rest = TILE_HEAD_RE.match(keyed.sub("", rest)).group(1)
        bold = re.match(r"^\*\*(.+?)\*\*", rest)
        text = [rest[bold.end():].strip()] if bold and rest[bold.end():].strip() else []
        for i, x in enumerate(olines[1:], 1):
            if i not in fenced and (i in quoted or i in inside or DESCRIPTION_END_RE.match(x) or any(r.match(x) for r in _ATTRIBUTE_RES)):
                continue
            x = _NO_PICKUP_RE.sub("", x)
            if x.strip():
                text.append(x)
            elif text and text[-1].strip():
                text.append("")
        while text and not text[-1].strip():
            text.pop()
        named = _title(store, "\n".join(olines))
        if text:
            paragraphs += ["", f"  From {key} ({named}): {text[0].strip()}", *text[1:]]
        else:
            paragraphs += ["", f"  From {key} ({named})."]

    at = _description_end(lines)
    lines[at:at] = [*added, *paragraphs]
    spans = _subtasks(lines)
    if spans:
        at = spans[-1][1]
    else:  # where its own would go: before the status, ready, decision, handoff and archive lines
        skip = _fenced(lines) | {i for a, b in _options_spans(lines) for i in range(a, b)}
        at = next((i for i, x in enumerate(lines) if i and i not in skip and DESCRIPTION_END_RE.match(x)), len(lines))
        while at > 1 and not lines[at - 1].strip():
            at -= 1
    lines[at:at] = tasks
    if title:
        lines[0] = retitled(store, lines[0], title)
    return "\n".join(lines)


def retitled(store, line: str, title: str) -> str:
    """A tile's first line with its title replaced: the bold after its key, priority and estimate is
    written "**Title.**" as a new tile's is (no full stop added after ? or !), and the rest of the
    line is kept. A line with no bold gets one in front of the rest of its line, which stays as it was."""
    bullet = re.match(r"^[-*] (?:\[[ xX]\] )?", line).end()
    key = _patterns(store.key)[2].match(line[bullet:])
    at = bullet + (key.end() if key else 0)
    head = TILE_HEAD_RE.match(line[at:])
    at += head.start(1)
    title = title.strip()
    bold = f"**{title}{'' if title.endswith(('.', '?', '!')) else '.'}**"
    old = re.match(r"^\*\*(.+?)\*\*", line[at:])
    if old:
        return line[:at] + bold + line[at + old.end():]
    return line[:at] + bold + (" " + line[at:] if line[at:].strip() else "")


def brief(store, md: str, limit: int = 200) -> str:
    """The start of a tile's description on one line, at most `limit` characters: what follows its
    title on the first line, then the lines under it up to the first attribute, sub-task or status line."""
    lines = md.split("\n")
    first = TILE_HEAD_RE.match(_patterns(store.key)[2].sub("", re.sub(r"^[-*] (?:\[[ xX]\] )?", "", lines[0]))).group(1)
    bold = re.match(r"^\*\*(.+?)\*\*", first)
    text = [first[bold.end():] if bold else ""]
    for x in lines[1:]:
        if DESCRIPTION_END_RE.match(x) or any(r.match(x) for r in _ATTRIBUTE_RES):
            break
        text.append(x)
    return " ".join(" ".join(text).split())[:limit].strip()


def combined_note(store, md: str, into: str) -> str:
    """The markdown of a story that was combined into another, with "Combined into PLN-NN." as the
    last line of its description, and no Part of, so its master doesn't count it as a sub-story never done."""
    lines = _edit_refs(store, md.split("\n"), "part", lambda _: [])
    at = _description_end(lines)
    lines.insert(at, f"  Combined into {into}.")
    return "\n".join(lines)


def repoint(store, md: str, absorbed, into: str) -> str:
    """A tile's markdown with each Part of, Moves with and Blocked by that names one of the
    absorbed keys naming `into` instead (once, and never the tile's own key). Prose that merely
    mentions a key is left alone."""
    own = opening(store, md)
    absorbed = set(absorbed)

    def fn(keys):
        if not absorbed.intersection(keys):
            return keys
        return [k for k in _unique(into if k in absorbed else k for k in keys) if k != own]
    lines = md.split("\n")
    for which in ("part", "link", "blocked"):
        lines = _edit_refs(store, lines, which, fn)
    return "\n".join(lines)


# ---------- splitting a story ----------
# Not read in board.html: the page sends the server the sub-stories to write.
def task_key(text: str) -> str:
    """A sub-task's text as a split matches it: lower case, spaces collapsed, no full stop at the end."""
    return " ".join(text.split()).rstrip(".").strip().lower()


def subtasks(md: str) -> list:
    """A tile's own sub-tasks, in order: [{"text", "done"}], the text of each one's checkbox line
    (the lines indented under it are left out)."""
    lines = md.split("\n")
    out = []
    for a, _ in _subtasks(lines):
        line = lines[a]
        out.append({"text": SUBTASK_RE.sub("", line).strip(), "done": line.lstrip()[3] in "xX"})
    return out


def subtask_lines(md: str) -> dict:
    """{task_key: the lines of that sub-task (its checkbox line and the lines under it)} for a
    tile's own sub-tasks; the first of two that match wins."""
    lines, out = md.split("\n"), {}
    for a, b in _subtasks(lines):
        out.setdefault(task_key(SUBTASK_RE.sub("", lines[a])), lines[a:b])
    return out


def without_subtasks(md: str, keys) -> str:
    """A tile's markdown without, for each task_key in keys, its first own sub-task that has it
    (with the lines under it), as subtask_lines picks it; a second sub-task alike, every other
    line and every other sub-task's tick stay as they were."""
    lines, keys, drop = md.split("\n"), set(keys), set()
    for a, b in _subtasks(lines):
        k = task_key(SUBTASK_RE.sub("", lines[a]))
        if k in keys:
            keys.discard(k)
            drop.update(range(a, b))
    return "\n".join(x for i, x in enumerate(lines) if i not in drop)


_ANY_KEY = r"[A-Za-z][A-Za-z0-9]*-\d+"
# A "Part of", "Moves with" or "Blocked by" phrase with its keys (any store's prefix), and a full stop after it.
_RELATION_RE = re.compile(rf"\b(?:part of|moves with|blocked by)\s+{_ANY_KEY}(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+){_ANY_KEY})*[.,;]?", re.I)
_LEADING_KEYS_RE = re.compile(rf"^(?:{_ANY_KEY}\b[\s:.,-]*)+")


def without_relations(text: str) -> str:
    """Text on one line with no Part of, Moves with or Blocked by phrase in it: a sub-story a split
    writes gets its master from the split alone, and no link or blocker from what was proposed."""
    return " ".join(_RELATION_RE.sub(" ", text).split())


def story_title(raw: str) -> str:
    """A title as a new tile's bold takes it: on one line, without asterisks, backticks, keys at its
    start, relations (without_relations) or a full stop or colon at the end; "" when nothing is left."""
    title = without_relations(raw.replace("*", "").replace("`", ""))
    return _LEADING_KEYS_RE.sub("", title).strip().rstrip(".:,;").strip()


def sub_story(key: str, master: str, title: str, description: str, tasks) -> str:
    """A new sub-story's markdown: "- [ ] KEY **Title.** Part of MASTER. Description" on one line
    (the title as story_title gives it, the description on one line without_relations), then its
    sub-tasks, each given as its lines (a checkbox line and any lines under it) or as
    {"text", "done"}, indented as a tile's are. No Domain or Repos line: a sub-story takes its master's."""
    title = story_title(title)
    end = "" if title.endswith(("?", "!")) else "."
    first = f"- [ ] {key} **{title}{end}** Part of {master}."
    words = without_relations(description)
    out = [f"{first} {words}" if words else first]
    for task in tasks:
        if isinstance(task, dict):
            out.append(f"  - [{'x' if task.get('done') else ' '}] {' '.join(str(task.get('text') or '').split())}")
        else:
            out += task
    return "\n".join(out)


def with_tile(store, text: str, key: str, md: str) -> str:
    """The board with the tile that has this key replaced by md; a board with no such tile comes
    back as it was."""
    tile = _tile(store, text, key)
    if tile is None:
        return text
    lines = text.split("\n")
    lines[tile.start:tile.end] = md.split("\n")
    return "\n".join(lines)


def repointed(store, text: str, absorbed, into: str, skip=()) -> str:
    """The board with repoint applied to every tile but the ones with a key in skip."""
    lines = text.split("\n")
    for t in sorted(parse(store, text), key=lambda t: t.start, reverse=True):
        if t.key not in skip:
            lines[t.start:t.end] = repoint(store, t.text, absorbed, into).split("\n")
    return "\n".join(lines)


# ---------- a snapshot across the boards ----------
class Snapshot:
    """The tiles of the build board, the plan board and the archive log, read once, with what
    the whole family answers: where a key's tile is, its masters, the nearest line of a kind up
    its family, and which of the build board's tiles are in flight (in_flight) or parked
    (parked). A key on two files is the first one's tile (build, plan, archive in that order).
    A ring of masters is broken the way board.html does: the first of them stands as the
    master and has none."""

    def __init__(self, store, files: dict):
        """files: {name: text}, names as in the store's family (any others read as plain
        boards). build and plan are the board names these files go by, taken once, by the
        store's rule (store.names) applied to the names given, or the store's own names when
        no build board is among them."""
        self.store = store
        self.files = dict(files)
        given = stores.BUILD in self.files or stores.OLD_BUILD in self.files
        self.build, self.plan = stores.names(self.files) if given else store.boards
        self._parsed = {name: parse(store, text, file=name) for name, text in self.files.items()}
        self._at = {}  # key -> (file name, Tile)
        for name, found in self._parsed.items():
            for t in found:
                if t.key and t.key not in self._at:
                    self._at[t.key] = (name, t)
        self._parent = {k: t.parent for k, (_, t) in self._at.items()}
        for k in self._parent:
            up, seen = self._parent[k], set()
            while up and up != k and up not in seen:
                seen.add(up)
                up = self._parent.get(up)
            if up == k:
                self._parent[k] = None

    @classmethod
    def read(cls, store, names=None):
        """The snapshot of these files of the store that exist (by default its family)."""
        names = store.family if names is None else names
        files = {n: (store.dir / n).read_text(encoding="utf-8") for n in names if (store.dir / n).is_file()}
        return cls(store, files)

    def tiles(self, name: str) -> list:
        """The tiles of one file, in order."""
        return self._parsed.get(name, [])

    def tile(self, key: str):
        """The Tile with this key, or None."""
        found = self._at.get(key)
        return found[1] if found else None

    def parent(self, key: str):
        """The master a key's tile is part of, or None (a ring of masters broken)."""
        return self._parent.get(key)

    def index(self) -> dict:
        """{"KEY-NN": {"title", "file", "column", "done", "parent", "mentions", "blockers",
        "decision", "tests", "domain", "task", "autopilot", "base", "rev"}} for every keyed tile. done: in a Done column,
        or in the archive log. parent: the master it says it is part of, or None. mentions: the other keys
        its text names, sorted. blockers: the keys its own text says block it. decision: its
        last decision line, as {"date", "text"}, or None. tests: its own "Tests:" value.
        domain: its own "Domain:" value. task: its own text has a "Task" line. autopilot: its own
        text has an "Autopilot" line. base: its own "Base:" branch, or None. rev: a short hash of
        the tile's text, which a request that acts on the tile sends back to say what it read."""
        return {k: {"title": t.title, "file": name, "column": t.column, "done": t.done,
                    "parent": self._parent[k], "mentions": t.mentions, "blockers": t.blockers,
                    "decision": decision(t.text), "tests": tests(t.text), "domain": domain(t.text),
                    "autopilot": autopilot(t.text), "base": base(t.text),
                    "task": is_task(t.text), "rev": hashlib.sha1(t.text.encode("utf-8")).hexdigest()[:12]}
                for k, (name, t) in self._at.items()}

    def texts(self) -> dict:
        """{key: tile markdown} for every keyed tile."""
        return {k: t.text for k, (_, t) in self._at.items()}

    def linked(self) -> dict:
        """What linked(...) says over every tile of these files."""
        return linked(self._parsed.values())

    def lineage(self, key: str) -> list:
        """The tiles a tile is part of, nearest master first, as far as they have tiles."""
        return [self._at[k][1] for k in climb(self._parent.get, key) if k in self._at]

    def is_task(self, key: str) -> bool:
        """Whether the tile, or any master up its lineage, has a "Task" line; a key with no
        tile is not a task. Same in board.html (`isTask` there)."""
        return any(is_task(t.text) for t in [self.tile(key), *self.lineage(key)] if t)

    def nearest(self, key: str, reader):
        """The first value reader(markdown) gives that is not None, going from the key's own
        tile up its masters; None if no tile up the family has one."""
        for t in [self.tile(key), *self.lineage(key)]:
            found = reader(t.text) if t else None
            if found is not None:
                return found
        return None

    def _blockers_of(self, key: str) -> list:
        """The blocker keys of a tile and of each master up its lineage, nearest first, each
        once, never the tile's own key. Same in board.html (`blockerKeys` there)."""
        out = []
        for t in [self.tile(key), *self.lineage(key)]:
            for b in (t.blockers if t else []):
                if b != key and b not in out:
                    out.append(b)
        return out

    def blocking(self, key: str) -> list:
        """The keys still blocking a tile: its own blockers, then each master's up the lineage,
        each once, never its own key. A blocker blocks until its tile is done (Tile.done); a key
        with no tile (tile(k) is None) is unknown, and blocks. Same in board.html (`blocking` there)."""
        return [b for b in self._blockers_of(key) if not (self.tile(b) and self.tile(b).done)]

    def decisions(self, key: str) -> list:
        """The done blockers of a tile and its masters whose text has a decision line, as Tile,
        in the order blocking lists blockers. Same in board.html (`decisionsFor` there)."""
        found = (self.tile(b) for b in self._blockers_of(key))
        return [t for t in found if t and t.done and decision(t.text)]

    def parked(self) -> list:
        """The keyed tiles in the build board's parked columns (is_parked_column), in board
        order: [{"key", "title", "text", "parent"}]."""
        return [{"key": t.key, "title": t.title, "text": t.text, "parent": self._parent.get(t.key)}
                for t in self.tiles(self.build) if t.key and is_parked_column(self.store, t.column)]

    def in_flight(self) -> list:
        """The keyed tiles in the build board's pickup column (is_pickup_column), for
        pickup.py: [{"key", "title", "text", "parent"}]. A tile whose master isn't in flight
        (it sits in another column, on the backlog or in the archive) also carries "of", that
        master's key, and "context", the tiles of the masters above it, for its session to
        read: a design or a decision is often linked from the master alone. A tile with keys
        still blocking it carries "blocked", those keys, and one with decisions made for it
        carries "decisions", those tiles' markdown joined by a newline."""
        flying = [t for t in self.tiles(self.build) if t.key and is_pickup_column(self.store, t.column)]
        in_flight = {t.key for t in flying}
        out = []
        for t in flying:
            tile = {"key": t.key, "title": t.title, "text": t.text, "parent": self._parent.get(t.key)}
            above = []
            for k in climb(self._parent.get, t.key):
                if k in in_flight or k not in self._at:
                    break
                above.append(self._at[k][1])
            if above:
                tile.update(of=above[0].key, context="\n".join(a.text for a in above))
            blocked, decided = self.blocking(t.key), self.decisions(t.key)
            if blocked:
                tile["blocked"] = blocked
            if decided:
                tile["decisions"] = "\n".join(d.text for d in decided)
            out.append(tile)
        return out
