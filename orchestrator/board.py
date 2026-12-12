"""The Venture task board as Markdown files: one file per epic (goal, finding or feature) under `<state>/board/`,
a Git repository that only this module writes.

A write takes the exclusive board lock, reads and checks the whole board, changes it, writes each file through a
temporary file and `os.replace`, and makes one commit through `runner.wgit`. A read takes the shared lock. The format
is strict: a malformed file, an unknown file, a duplicate ref, an unknown dependency or an unknown zone is a
`BoardError` naming `file:line`, and every operation fails until it is fixed.

`FileBoard` answers the planner's client calls (in the page-dict shapes of `board_schema`); the `cmd_*` handlers are
`venture board ...`, where `VENTURE_ROLE=lead` limits what a write may do (D11).
"""

import fcntl
import json
import os
import re
import shutil
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from orchestrator import board_schema, lead, runner

PREFIX = "VEN"
STATUSES = ("Backlog", "Ready", "In progress", "Review", "Blocked", "Done")
ORCHESTRATOR = "Orchestrator"  # a PR `venture merge` handed back: the orchestrator session merges it, not the operator
HUMAN = "Human"  # a task only the operator can do
EXECUTORS = ("Claude Code", HUMAN, ORCHESTRATOR)
KINDS = ("goal", "finding", "feature")
AUTHORS = ("human", "planner", "lead", "import")
PRIORITIES = tuple(board_schema.PRIORITY_ORDER)
GIT_TIMEOUT_SEC = 30
LOCK_WAIT_SEC = 120  # how long an operation waits for the board lock
# CR, VT, FF, FS, GS, RS, NEL, LINE SEPARATOR, PARAGRAPH SEPARATOR: str.splitlines() and universal newlines treat them
# as line ends, so the writer and a reader would see different lines. No raw separator appears in this source.
SEPARATORS = "\r\x0b\x0c\x1c\x1d\x1e\x85" + chr(0x2028) + chr(0x2029)
META_VERSION = 1
CLOSED_GOAL_COMMENT = "all tasks of the goal are done"

EPIC_MARK = "<!-- venture:epic v1 -->"
TASK_MARK = "<!-- venture:task -->"
BODY_MARK = "<!-- venture:body -->"
COMMENT_MARK = "<!-- venture:comment -->"
MARKER_RE = re.compile(r"<!-- venture:(epic v1|task|body|comment) -->")  # a whole line
EPIC_KEYS = ("kind", "status", "repo", "priority", "phase", "author", "created")
TASK_KEYS = ("status", "executor", "priority", "repo", "zone", "depends-on", "pr", "author", "created")

FILE_RE = re.compile(r"(VEN-\d+)(-[a-z0-9-]+)?\.md")
BOARD_REF_RE = re.compile(r"VEN-[1-9]\d*")
PR_RE = re.compile(r"https://github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/pull/[1-9]\d*")
TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}")
COMMENT_HEAD_RE = re.compile(r"\*\*(\S+) · (\S+)\*\*")
KNOWN_FILES = ("meta.json", "notices.md")  # dotfiles (.git, .gitignore, temporary files) are known too
NO_PRIORITY_RANK = len(board_schema.PRIORITY_ORDER)
KEY_REF_RE = re.compile(r"VEN-(\d+)")
TASK_BRANCH_NUMBER_RE = re.compile(r"refs/(?:heads|remotes/origin)/task/VEN-(\d+)(?:-|$)")


class BoardError(lead.LeadError):
    pass


@dataclass
class Comment:
    at: str
    author: str
    text: str


@dataclass
class Task:
    ref: str
    title: str
    status: str
    executor: str
    priority: str
    repo: str
    zone: list[str]
    depends_on: list[str]
    pr: str
    author: str
    created: str
    body: str = ""
    comments: list[Comment] = field(default_factory=list)
    line: int = field(default=0, compare=False, repr=False)  # where the heading is, for error messages


@dataclass
class Epic:
    ref: str
    kind: str
    title: str
    status: str
    repo: str
    priority: str
    phase: str
    author: str
    created: str
    body: str = ""
    comments: list[Comment] = field(default_factory=list)
    tasks: list[Task] = field(default_factory=list)
    file: str = field(default="", compare=False)  # the file name; set when the epic is read or first written
    line: int = field(default=0, compare=False, repr=False)


def board_dir() -> Path:
    return lead.state_dir() / "board"


def _number(ref: str) -> int:
    return int(ref.rpartition("-")[2])


def _when(created: str) -> datetime:
    return datetime.fromisoformat(created)


def _order(obj) -> tuple:
    """Listing order (§1.8): created, then the number of the ref."""
    return _when(obj.created), _number(obj.ref)


# --- Text rules ---------------------------------------------------------------------------------------------------

def _norm(text: str) -> str:
    return text.replace("\r\n", "\n")


def _structural(text: str, single_line: bool) -> str | None:
    """Why `text` cannot be written as it is, by the rules of the format alone (no secret check)."""
    text = _norm(text)
    if "\0" in text:
        return "a NUL character"
    found = next((ch for ch in text if ch in SEPARATORS), None)
    if found:
        return f"the line separator U+{ord(found):04X}"
    if single_line:
        if "\n" in text:
            return "a line break in a one-line value"
    elif any(MARKER_RE.fullmatch(line) for line in text.split("\n")):
        return "a line that is a board marker"
    return None


def text_problem(text: str, single_line: bool) -> str | None:
    """Why `text` may not go on the board as a title, body or field value, or None: a marker line, a NUL, a line
    separator, a line break in a one-line value, or a secret (D13)."""
    problem = _structural(text, single_line)
    if problem:
        return problem
    return "something that looks like a secret" if lead.SECRET_RE.search(text) else None


def comment_text(text: str) -> str:
    """The text of a comment as it is stored. Nothing about a comment is refused except an empty one: the lead cannot
    fix what a worker wrote."""
    if "\0" in text:
        raise BoardError("board: a comment cannot contain a NUL character")
    text = _norm(text)
    for ch in SEPARATORS:
        text = text.replace(ch, " ")
    text = lead.SECRET_RE.sub("[redacted]", text)
    text = "\n".join(f" {line}" if MARKER_RE.fullmatch(line) else line for line in text.split("\n"))
    text = text.rstrip("\n")
    if not text.strip():
        raise BoardError("board: the comment is empty")
    return text


def _one_line(value: str, what: str, required: bool = True) -> str:
    value = _norm(value)
    problem = text_problem(value, True)
    if problem:
        raise BoardError(f"board: {what} has {problem}")
    value = value.strip()
    if required and not value:
        raise BoardError(f"board: {what} is empty")
    return value


def _body_text(value: str, what: str = "the body") -> str:
    value = _norm(value).rstrip("\n")
    problem = text_problem(value, False)
    if problem:
        raise BoardError(f"board: {what} has {problem}")
    return value


def _names(text: str) -> list[str]:
    """"a, b" -> ["a", "b"] for the zone and depends-on arguments."""
    return [part.strip() for part in text.split(",") if part.strip()]


def _read_input(path, what: str) -> str:
    try:
        return Path(path).read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BoardError(f"board: cannot read {what} {path}: {exc}") from None


# --- Field rules --------------------------------------------------------------------------------------------------

def _time_problem(value: str) -> str | None:
    if not TIME_RE.fullmatch(value):
        return "a time must look like 2026-11-11T10:00:00+00:00"
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return "not a real time"
    return None


def _field_problem(key: str, value: str) -> str | None:
    """Why the text of a `- key: value` line is wrong, or None."""
    if value != value.strip():
        return "surrounding whitespace"
    problem = _structural(value, True)
    if problem:
        return problem
    allowed = {"kind": KINDS, "status": STATUSES, "executor": EXECUTORS, "author": AUTHORS,
               "priority": ("", *PRIORITIES)}
    if key in allowed:
        return None if value in allowed[key] else f"must be one of: {', '.join(v or 'empty' for v in allowed[key])}"
    if key == "repo":
        return None if value == "" or lead.REPO_RE.fullmatch(value) else "must be owner/name"
    if key == "pr":
        return None if value == "" or PR_RE.fullmatch(value) else "must be a GitHub pull request URL"
    if key == "created":
        return _time_problem(value)
    if key in ("zone", "depends-on"):
        items = value.split(", ") if value else []
        for item in items:
            if not item or item != item.strip() or "," in item:
                return f"bad item {item!r}"
            if key == "depends-on" and not BOARD_REF_RE.fullmatch(item):
                return f"{item!r} is not a ref like VEN-5"
        return "an item is listed twice" if len(set(items)) != len(items) else None
    return None  # phase


def _title_problem(title: str) -> str | None:
    if not title:
        return "the title is empty"
    if title != title.strip():
        return "the title has surrounding whitespace"
    return _structural(title, True)


def _comment_problem(comment: Comment) -> str | None:
    if _time_problem(comment.at):
        return f"the comment time: {_time_problem(comment.at)}"
    if comment.author not in AUTHORS:
        return f"the comment author must be one of: {', '.join(AUTHORS)}"
    if not comment.text.strip():
        return "the comment is empty"
    return _structural(comment.text, False)


def _epic_pairs(epic: Epic) -> list[tuple[str, str]]:
    return [("kind", epic.kind), ("status", epic.status), ("repo", epic.repo), ("priority", epic.priority),
            ("phase", epic.phase), ("author", epic.author), ("created", epic.created)]


def _task_pairs(task: Task) -> list[tuple[str, str]]:
    return [("status", task.status), ("executor", task.executor), ("priority", task.priority), ("repo", task.repo),
            ("zone", ", ".join(task.zone)), ("depends-on", ", ".join(task.depends_on)), ("pr", task.pr),
            ("author", task.author), ("created", task.created)]


def _problems(ref: str, title: str, pairs: list[tuple[str, str]], body: str) -> list[tuple[str, str]]:
    """(where, what) for every rule broken; `where` is a field key, "heading" or "body"."""
    found = []
    if not BOARD_REF_RE.fullmatch(ref):
        found.append(("heading", f"the ref {ref!r} must look like VEN-5"))
    if _title_problem(title):
        found.append(("heading", _title_problem(title)))
    for key, value in pairs:
        problem = _field_problem(key, value)
        if problem:
            found.append((key, f"{key}: {problem}"))
    for key, value in pairs:
        if key == "depends-on" and ref in value.split(", "):
            found.append((key, "depends-on: a task cannot depend on itself"))
    if _structural(body, False):
        found.append(("body", f"the body has {_structural(body, False)}"))
    return found


# --- Rendering ----------------------------------------------------------------------------------------------------

def _clean(value: str, what: str) -> str:
    value = _norm(str(value))
    problem = _structural(value, True)
    if problem:
        raise BoardError(f"board: {what} has {problem}")
    return value.strip()


def _field_lines(pairs: list[tuple[str, str]]) -> list[str]:
    return [f"- {key}: {value}" if value else f"- {key}:" for key, value in pairs]


def _comment_chunks(ref: str, comments: list[Comment]) -> list[list[str]]:
    chunks = []
    for comment in comments:
        problem = _comment_problem(comment)
        if problem:
            raise BoardError(f"board: {ref}: {problem}")
        chunks.append([COMMENT_MARK, f"**{comment.at} · {comment.author}**", *_norm(comment.text).rstrip("\n").split("\n")])
    return chunks


def _block_chunks(mark: str, level: str, obj, pairs: list[tuple[str, str]]) -> list[list[str]]:
    """The heading chunk, the body chunk and the comment chunks of an epic or a task."""
    ref = obj.ref
    title = _clean(obj.title, f"{ref} title")
    pairs = [(key, _clean(value, f"{ref} {key}")) for key, value in pairs]
    body = _norm(obj.body).rstrip("\n")
    for where, what in _problems(ref, title, pairs, body):
        raise BoardError(f"board: {ref}: {what}")
    return [[mark, f"{level} {ref} · {title}", "", *_field_lines(pairs)],
            [BODY_MARK, *(body.split("\n") if body else [])],
            *_comment_chunks(ref, obj.comments)]


def render(epic: Epic) -> str:
    """The file text of an epic. Refuses what the format cannot hold (BoardError); drops trailing empty lines of a
    body or comment and surrounding whitespace of a one-line value. `parse(render(x)) == x` for what it accepts."""
    chunks = _block_chunks(EPIC_MARK, "#", epic, _epic_pairs(epic))
    for task in epic.tasks:
        chunks += _block_chunks(TASK_MARK, "##", task, _task_pairs(task))
    lines = []
    for chunk in chunks:
        lines += [*chunk, ""]
    return "\n".join(lines[:-1]) + "\n"


# --- Parsing ------------------------------------------------------------------------------------------------------

def parse(text: str, name: str) -> Epic:
    """The epic of one file's text; `name` is the file name, for messages and for the ref check. Any deviation from
    what `render` writes is a BoardError naming `name:line`."""
    def fail(line: int, what: str):
        raise BoardError(f"board: {name}:{line}: {what}")

    if text.startswith("﻿"):
        fail(1, "the file starts with a byte order mark")
    lines = text.split("\n")
    for number, line in enumerate(lines, 1):
        if "\0" in line:
            fail(number, "a NUL character")
        found = next((ch for ch in line if ch in SEPARATORS), None)
        if found:
            fail(number, f"the line separator U+{ord(found):04X}")
    if lines[-1] != "":
        fail(len(lines), "the file does not end with a newline")
    lines.pop()
    marks = [(i, MARKER_RE.fullmatch(line).group(1)) for i, line in enumerate(lines) if MARKER_RE.fullmatch(line)]
    if not marks or marks[0] != (0, "epic v1"):
        fail(1, f"the file must start with {EPIC_MARK}")
    blocks = [(i, kind, lines[i + 1:marks[n + 1][0] if n + 1 < len(marks) else len(lines)])
              for n, (i, kind) in enumerate(marks)]
    previous = None
    for i, kind, _content in blocks:
        if previous in ("epic v1", "task") and kind != "body":
            fail(i + 1, "the body marker is missing after the fields")
        if kind == "epic v1" and previous is not None:
            fail(i + 1, "a second epic marker")
        if kind == "body" and previous not in ("epic v1", "task"):
            fail(i + 1, "a body marker must follow a heading block")
        if kind in ("task", "comment") and previous not in ("body", "comment"):
            fail(i + 1, f"a {kind} marker must follow a body or a comment")
        previous = kind
    if previous in ("epic v1", "task"):
        fail(blocks[-1][0] + 1, "the body marker is missing after the fields")

    def header(start: int, content: list[str], level: str, keys: tuple[str, ...]):
        """(ref, title, values by key, line of each key, heading line) of an epic or task block."""
        heading_line = start + 2
        if not content or not content[0].startswith(f"{level} "):
            fail(heading_line, f"expected a heading starting with {level!r}")
        ref, sep, title = content[0][len(level) + 1:].partition(" · ")
        if not sep:
            fail(heading_line, "the heading must be `<ref> · <title>`")
        if len(content) < 2 or content[1] != "":
            fail(heading_line + 1, "expected an empty line after the heading")
        values, where = {}, {}
        for offset, key in enumerate(keys):
            number = heading_line + 2 + offset
            line = content[2 + offset] if 2 + offset < len(content) else ""
            if line == f"- {key}:":
                value = ""
            elif line.startswith(f"- {key}: ") and line != f"- {key}: ":  # an empty value is written `- key:`
                value = line[len(key) + 4:]
            else:
                fail(number, f"expected the field `- {key}:` here, found {line!r}")
            values[key], where[key] = value, number
        tail = content[2 + len(keys):]
        if tail != [""]:
            fail(heading_line + 2 + len(keys) + (1 if tail and tail[0] == "" else 0),
                 "expected one empty line, then the body marker")
        return ref, title, values, where, heading_line

    epic = None
    target = None  # the epic or the task that the bodies and comments after a heading block belong to
    owner = None  # (ref, title, values, where, heading line, keys) of that heading block
    for i, kind, content in blocks:
        if kind == "epic v1":
            ref, title, values, where, heading_line = header(i, content, "#", EPIC_KEYS)
            epic = Epic(ref, values["kind"], title, values["status"], values["repo"], values["priority"],
                        values["phase"], values["author"], values["created"], file=name, line=heading_line)
            owner = (ref, title, values, where, heading_line, EPIC_KEYS)
            target = epic
            match = FILE_RE.fullmatch(name)
            if not match or match.group(1) != ref:
                fail(heading_line, f"the ref {ref} does not match the file name")
        elif kind == "task":
            ref, title, values, where, heading_line = header(i, content, "##", TASK_KEYS)
            task = Task(ref, title, values["status"], values["executor"], values["priority"], values["repo"],
                        values["zone"].split(", ") if values["zone"] else [],
                        values["depends-on"].split(", ") if values["depends-on"] else [], values["pr"],
                        values["author"], values["created"], line=heading_line)
            epic.tasks.append(task)
            owner = (ref, title, values, where, heading_line, TASK_KEYS)
            target = task
        elif kind == "body":
            target.body = "\n".join(content).rstrip("\n")
            ref, title, values, where, heading_line, keys = owner
            for key, what in _problems(ref, title, [(k, values[k]) for k in keys], target.body):
                fail({**where, "body": i + 1}.get(key, heading_line), what)
        else:
            head = COMMENT_HEAD_RE.fullmatch(content[0]) if content else None
            if not head:
                fail(i + 2, "expected a comment line `**<time> · <author>**`")
            comment = Comment(head.group(1), head.group(2), "\n".join(content[1:]).rstrip("\n"))
            problem = _comment_problem(comment)
            if problem:
                fail(i + 2, problem)
            target.comments.append(comment)
    return epic


# --- Reading the whole board --------------------------------------------------------------------------------------

def _meta_problem(raw) -> str | None:
    if not isinstance(raw, dict) or set(raw) != {"version", "next_id", "zones"}:
        return 'must be an object with exactly "version", "next_id" and "zones"'
    if raw["version"] != META_VERSION or isinstance(raw["version"], bool):
        return f"version must be {META_VERSION}"
    if isinstance(raw["next_id"], bool) or not isinstance(raw["next_id"], int) or raw["next_id"] < 1:
        return "next_id must be a positive integer"
    zones = raw["zones"]
    if not isinstance(zones, list) or not all(isinstance(zone, str) for zone in zones):
        return "zones must be a list of strings"
    for zone in zones:
        if not zone or zone != zone.strip() or "," in zone or _structural(zone, True):
            return f"bad zone {zone!r}: a non-empty one-line name without a comma"
    return "a zone is listed twice" if len(set(zones)) != len(zones) else None


def _meta_bytes(meta: dict) -> bytes:
    data = {"version": meta["version"], "next_id": meta["next_id"], "zones": meta["zones"]}
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _read_meta(directory: Path) -> dict:
    try:
        raw = json.loads((directory / "meta.json").read_bytes().decode("utf-8"))
    except ValueError as exc:  # JSONDecodeError and UnicodeDecodeError both
        raise BoardError(f"board: meta.json:1: not valid JSON: {exc}") from None
    problem = _meta_problem(raw)
    if problem:
        raise BoardError(f"board: meta.json:1: {problem}")
    return raw


def _loc(epic: Epic, obj) -> str:
    return f"{epic.file}:{obj.line}" if obj.line else epic.file


def _integrity(meta: dict, epics: list[Epic]) -> None:
    """The whole-board rules (§1.5) that a single file cannot show."""
    by_ref = {}
    for epic in epics:
        for obj in (epic, *epic.tasks):
            if obj.ref in by_ref:
                raise BoardError(f"board: {_loc(epic, obj)}: {obj.ref} is also in {by_ref[obj.ref][0].file}")
            by_ref[obj.ref] = (epic, obj)
    for epic in epics:
        for obj in (epic, *epic.tasks):
            where = _loc(epic, obj)
            if _number(obj.ref) >= meta["next_id"]:
                raise BoardError(f"board: {where}: {obj.ref} is not below next_id {meta['next_id']} of meta.json")
            if obj is not epic or epic.kind != "feature":
                if not obj.repo:
                    raise BoardError(f"board: {where}: {obj.ref} has no repo")
            for dep in getattr(obj, "depends_on", []):
                if dep not in by_ref:
                    raise BoardError(f"board: {where}: {obj.ref} depends on {dep}, which is not on the board")
            for zone in getattr(obj, "zone", []):
                if zone not in meta["zones"]:
                    raise BoardError(f"board: {where}: zone {zone!r} is not in the zones of meta.json")


def _load(directory: Path) -> tuple[dict, list[Epic]]:
    """meta and the epics (§1.8 order) of a board directory, after every check; the caller holds the lock."""
    if not (directory / "meta.json").is_file():
        raise BoardError(f"board: there is no board at {directory} (venture board init)")
    meta = _read_meta(directory)
    epics = []
    for entry in sorted(directory.iterdir(), key=lambda path: path.name):
        name = entry.name
        if name.startswith(".") or name in KNOWN_FILES:
            continue
        if not entry.is_file() or not FILE_RE.fullmatch(name):
            raise BoardError(f"board: {name}: unexpected file")
        try:
            text = entry.read_bytes().decode("utf-8")
        except UnicodeDecodeError as exc:
            raise BoardError(f"board: {name}:1: not valid UTF-8: {exc}") from None
        epics.append(parse(text, name))
    epics.sort(key=_order)
    _integrity(meta, epics)
    return meta, epics


# --- Locking, atomic writes, commits ------------------------------------------------------------------------------

@contextmanager
def _locked(exclusive: bool):
    """flock of <state>/board.lock: exclusive for a write, shared for a read. Not reentrant by design: nothing below
    a public function takes it again. lead.state_lock is another lock and is not used here."""
    with (lead.state_dir() / "board.lock").open("a") as fh:
        deadline = time.monotonic() + LOCK_WAIT_SEC
        while True:
            try:
                fcntl.flock(fh, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise BoardError("board: the board is locked by another process") from None
                time.sleep(0.05)
        yield


@contextmanager
def _read():
    """(meta, epics) under the shared lock."""
    try:
        with _locked(False):
            yield _load(board_dir())
    except OSError as exc:
        raise BoardError(f"board: {exc}") from None


def _write_atomic(directory: Path, name: str, data: bytes) -> None:
    tmp = directory / f".{name}.{os.getpid()}.tmp"
    try:
        tmp.write_bytes(data)
        os.replace(tmp, directory / name)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _commit(directory: Path, message: str) -> str | None:
    """Git add and commit under the lock, each bounded in time; the error text, or None. An index.lock older than two
    git timeouts is what a killed git left behind (every board git call runs under the board lock): it is removed."""
    lock = directory / ".git" / "index.lock"
    try:
        if time.time() - lock.stat().st_mtime > 2 * GIT_TIMEOUT_SEC:
            lock.unlink(missing_ok=True)
    except OSError:  # no lock, or one that cannot be removed: git reports it
        pass
    try:
        runner.wgit(directory, "add", "-A", timeout=GIT_TIMEOUT_SEC)
        runner.wgit(directory, "commit", "-q", "-m", message, timeout=GIT_TIMEOUT_SEC)
    except runner.RunnerError as exc:
        return str(exc)
    return None


class _Tx:
    """One write: the board as read under the exclusive lock, the changes made to it, and the files they touch."""

    def __init__(self, directory: Path, meta: dict, epics: list[Epic], who: str):
        self.dir, self.meta, self.epics, self.who = directory, meta, epics, who
        self.meta_dirty = False
        self.dirty: dict[str, Epic] = {}
        self.extra: dict[str, bytes] = {}  # files that are not epics (notices.md)
        self.ref, self.what = "", ""
        self.commit_error: str | None = None

    def find(self, ref: str) -> tuple[Epic, Task | None]:
        for epic in self.epics:
            if epic.ref == ref:
                return epic, None
            for task in epic.tasks:
                if task.ref == ref:
                    return epic, task
        raise BoardError(f"board: {ref} is not on the board")

    def alloc(self) -> str:
        """A new ref. next_id only grows, so a number is never used twice."""
        number = self.meta["next_id"]
        self.meta["next_id"] = number + 1
        self.meta_dirty = True
        return f"{PREFIX}-{number}"

    def touch(self, epic: Epic) -> None:
        self.dirty[epic.file] = epic

    def add_epic(self, epic: Epic) -> None:
        epic.file = _epic_name(epic)
        self.epics.append(epic)
        self.touch(epic)

    def note(self, ref: str, what: str) -> None:
        self.ref, self.what = ref, what

    def flush(self) -> None:
        if not (self.dirty or self.meta_dirty or self.extra):
            return
        problem = _meta_problem(self.meta)
        if problem:
            raise BoardError(f"board: meta.json:1: {problem}")
        _integrity(self.meta, self.epics)
        files = {}
        for name, epic in self.dirty.items():
            text = render(epic)
            parse(text, name)  # what the serializer wrote must load
            files[name] = text.encode("utf-8")
        if self.meta_dirty:
            _write_atomic(self.dir, "meta.json", _meta_bytes(self.meta))  # first: a crash then leaves a gap, not a reuse
        for name, data in {**files, **self.extra}.items():
            _write_atomic(self.dir, name, data)
        self.commit_error = _commit(self.dir, f"{self.ref}: {self.what} [{self.who}]")
        if self.commit_error:
            lead.append_run("board", ref=self.ref, status="commit_error", detail=self.commit_error[:200])


@contextmanager
def _transaction(who: str):
    """An exclusive write: read and check the whole board, let the caller change it, then write and commit. An
    exception from the caller writes nothing."""
    try:
        with _locked(True):
            directory = board_dir()
            meta, epics = _load(directory)
            if not (directory / ".git").exists():
                raise BoardError(f"board: {directory} is not a Git repository")
            tx = _Tx(directory, meta, epics, who)
            yield tx
            tx.flush()
    except OSError as exc:
        raise BoardError(f"board: {exc}") from None


def _epic_name(epic: Epic) -> str:
    return f"{epic.ref}-{runner.slugify(epic.title)}.md"


def create_board(meta: dict, epics: list[Epic], message: str, who: str) -> list[Path]:
    """A new board directory with these epics in one commit (init and the import). Refuses an existing directory.
    The board is built in a sibling directory, read back through the normal loader, committed there, and only then
    renamed into place, so `board/` is either absent or complete, whatever kills the process. Any failure removes the
    sibling again; one left by a killed run is removed by the next call (it holds the lock, so none is live). Returns
    the epic files."""
    directory = board_dir()
    temp = directory.with_name(f".board-new.{os.getpid()}")
    try:
        with _locked(True):
            if directory.exists():
                raise BoardError(f"board: {directory} already exists")
            for stale in directory.parent.glob(".board-new.*"):
                shutil.rmtree(stale, ignore_errors=True)
            temp.mkdir()
            try:
                (temp / ".gitignore").write_bytes(b".*.tmp\n")
                (temp / "meta.json").write_bytes(_meta_bytes(meta))
                paths = []
                for epic in epics:
                    epic.file = epic.file or _epic_name(epic)
                    (temp / epic.file).write_bytes(render(epic).encode("utf-8"))
                    paths.append(directory / epic.file)
                _load(temp)
                runner.wgit(temp, "init", "-q", timeout=GIT_TIMEOUT_SEC)
                runner.wgit(temp, "add", "-A", timeout=GIT_TIMEOUT_SEC)
                runner.wgit(temp, "commit", "-q", "-m", f"{message} [{who}]", timeout=GIT_TIMEOUT_SEC)
                os.rename(temp, directory)
            except runner.RunnerError as exc:
                shutil.rmtree(temp, ignore_errors=True)
                raise BoardError(f"board: git failed, nothing was created: {exc}") from None
            except BaseException:
                shutil.rmtree(temp, ignore_errors=True)
                raise
            return paths
    except OSError as exc:
        raise BoardError(f"board: {exc}") from None


def notice(text: str) -> bool:
    """Append `- <time> · <text>` to notices.md and commit. True when the line is on disk. False, creating nothing,
    when there is no board, and False when the board cannot be written."""
    try:
        if not (board_dir() / "meta.json").is_file():
            return False
        line = " ".join(lead.SECRET_RE.sub("[redacted]", _norm(text)).translate(
            {ord(ch): " " for ch in SEPARATORS + "\0\n"}).split())
        with _transaction("human") as tx:  # the wrapper's own notices, not the lead's words, whatever VENTURE_ROLE says
            path = tx.dir / "notices.md"
            old = path.read_bytes() if path.exists() else b""
            tx.extra["notices.md"] = old + f"- {lead.iso()} · {line}\n".encode("utf-8")
            tx.note("notices", "a line added")
        return True
    except (BoardError, OSError, runner.RunnerError):
        return False


# --- Rows and queries ---------------------------------------------------------------------------------------------

def _row(base: Path, epic: Epic, task: Task | None = None) -> dict:
    obj = task or epic
    return {"ref": obj.ref, "kind": "task" if task else epic.kind, "epic": epic.ref, "title": obj.title,
            "status": obj.status, "executor": task.executor if task else "", "priority": obj.priority,
            "repo": obj.repo, "zone": ", ".join(task.zone) if task else "",
            "depends_on": ", ".join(task.depends_on) if task else "", "pr": task.pr if task else "",
            "author": obj.author, "created": obj.created, "file": str(base / epic.file)}


def _all(epics: list[Epic]) -> list[tuple[Epic, Task | None]]:
    """Every epic header and task, in listing order."""
    return sorted([(epic, None) for epic in epics] + [(epic, task) for epic in epics for task in epic.tasks],
                  key=lambda pair: _order(pair[1] or pair[0]))


def _met(epics: list[Epic], task: Task) -> bool:
    """Every dependency is Done: a task by its own status, an epic by its own."""
    status = {obj.ref: obj.status for epic in epics for obj in (epic, *epic.tasks)}
    return all(status.get(dep) == "Done" for dep in task.depends_on)


def _ready_tasks(epics: list[Epic]) -> list[tuple[Epic, Task]]:
    """The one READY rule: Ready, executor Claude Code, every dependency Done; priority, then created, then number."""
    ready = [(epic, task) for epic in epics for task in epic.tasks
             if task.status == "Ready" and task.executor == board_schema.ASSIGNEE and _met(epics, task)]
    return sorted(ready, key=lambda pair: (board_schema.PRIORITY_ORDER.get(pair[1].priority, NO_PRIORITY_RANK),
                                           *_order(pair[1])))


def _pr_rows(base: Path, epics: list[Epic]) -> list[dict]:
    """Every task with a PR and a status other than Done, of any executor: the rows that hold a zone (the gate's
    REVIEW set, the `review` list of `venture plan`). An epic header has no PR."""
    return [_row(base, epic, task) for epic, task in _all(epics)
            if task is not None and task.pr and task.status != "Done"]


def plan_rows() -> tuple[list[dict], list[dict]]:
    """(ready, review) for `venture plan`: the rows of the READY rule in its order, and every task with a PR and a
    status other than Done (the list is still named `review`)."""
    with _read() as (_meta, epics):
        base = board_dir()
        return [_row(base, epic, task) for epic, task in _ready_tasks(epics)], _pr_rows(base, epics)


def gate_lists() -> dict:
    """What the gate's board check says: sorted refs of READY and REVIEW (the tasks with a PR and a status other
    than Done: the same rows `plan_rows` returns), the
    refs of Ready goals, and the sorted distinct repos of Backlog findings."""
    with _read() as (_meta, epics):
        base = board_dir()
        return {"ready": sorted({task.ref for _epic, task in _ready_tasks(epics)}),
                "review": sorted(row["ref"] for row in _pr_rows(base, epics)),
                "goals": sorted(epic.ref for epic in epics if epic.kind == "goal" and epic.status == "Ready"),
                "findings": sorted({epic.repo for epic in epics if epic.kind == "finding"
                                    and epic.status == "Backlog"})}


# --- Commands (venture board ...) ---------------------------------------------------------------------------------

def _role() -> str:
    """Who writes: `lead` when VENTURE_ROLE says so, the operator (`human`) when it is unset or empty, and `other`
    for any other value (a worker's, say), which may not write at all."""
    value = os.environ.get("VENTURE_ROLE", "")
    return value if value == "lead" else "human" if not value else "other"


def _refuse(detail: str) -> dict:
    return {"ok": False, "reason": "human_only", "detail": detail}


def _barred() -> dict | None:
    """The refusal of every write for a role that is neither the operator nor the lead, else None."""
    if _role() != "other":
        return None
    return {"ok": False, "reason": "role",
            "detail": f"VENTURE_ROLE={os.environ['VENTURE_ROLE']!r}: only the operator (unset) and the lead may write"}


def _done(result: dict, tx: _Tx) -> dict:
    if tx.commit_error:
        result["commit_error"] = tx.commit_error
    return result


def cmd_list(config, kind=None, status=None, executor=None, repo=None, epic=None) -> dict:
    wanted = {"kind": kind, "status": status, "executor": executor, "repo": repo, "epic": epic}
    with _read() as (_meta, epics):
        base = board_dir()
        rows = [_row(base, owner, task) for owner, task in _all(epics)]
    return {"rows": [row for row in rows if all(want is None or row[key] == want for key, want in wanted.items())]}


def cmd_show(config, ref: str, full: bool = False) -> dict:
    with _read() as (_meta, epics):
        base = board_dir()
        owner, task = next(((e, t) for e, t in _all(epics) if (t or e).ref == ref), (None, None))
        if owner is None:
            raise BoardError(f"board: {ref} is not on the board")
        out = _row(base, owner, task)
        obj = task or owner
        if task is None:
            out["tasks"] = [t.ref for t in owner.tasks]
        if full:
            out["body"] = obj.body
            out["comments"] = [{"at": c.at, "author": c.author, "text": c.text} for c in obj.comments]
    return out


def cmd_spec(config, ref: str) -> dict:
    """<state>/specs/<ref>.md: the task's text for a worker. The lead never reads the body itself."""
    with _read() as (_meta, epics):
        owner, task = next(((e, t) for e, t in _all(epics) if (t or e).ref == ref), (None, None))
        if owner is None:
            raise BoardError(f"board: {ref} is not on the board")
        obj = task or owner
        data = f"# {obj.ref}: {obj.title}\n\n{obj.body}\n".encode("utf-8")
    specs = lead.state_dir() / "specs"
    try:
        specs.mkdir(exist_ok=True)
        _write_atomic(specs, f"{ref}.md", data)
    except OSError as exc:
        raise BoardError(f"board: {exc}") from None
    return {"ref": ref, "spec_file": str(specs / f"{ref}.md")}


def cmd_set(config, ref: str, status=None, executor=None, pr=None, comment=None, comment_file=None, title=None,
            body_file=None, priority=None, zone=None, depends_on=None, repo=None, phase=None) -> dict:
    """Change fields of a task or epic and append a comment, in one commit. The lead may set status, executor
    (not to Claude Code, and not away from Human), pr and comments, and no status of a Backlog row: the rest is
    the operator's (D11)."""
    if barred := _barred():
        return barred
    who = _role()
    human = {"title": title, "body": body_file, "priority": priority, "zone": zone, "depends-on": depends_on,
             "repo": repo, "phase": phase}
    given = [name for name, value in human.items() if value is not None]
    if who == "lead":
        if given:
            return _refuse(f"the lead may not set {', '.join(given)}")
        if executor == board_schema.ASSIGNEE:
            return _refuse(f"the lead may not give a task to {board_schema.ASSIGNEE}")
    if comment is not None and comment_file is not None:
        raise BoardError("board: give --comment or --comment-file, not both")
    text = comment if comment is not None else _read_input(comment_file, "the comment file") \
        if comment_file is not None else None
    new_body = _read_input(body_file, "the body file") if body_file is not None else None
    with _transaction(who) as tx:
        owner, task = tx.find(ref)
        obj = task or owner
        if who == "lead" and status is not None and status != obj.status and obj.status == "Backlog":
            return _refuse(f"{ref} is in Backlog: only the operator moves it")
        if who == "lead" and executor is not None and task is not None and task.executor == HUMAN \
                and executor != HUMAN:
            return _refuse(f"{ref} is with {HUMAN}: only the operator takes it off their list")
        if task is None and any(value is not None for value in (executor, pr, zone, depends_on)):
            raise BoardError(f"board: {ref} is an epic: it has no executor, pr, zone or depends-on")
        if task is not None and phase is not None:
            raise BoardError(f"board: {ref} is a task: the phase belongs to its epic")
        changes = {}
        if status is not None:
            if status not in STATUSES:
                raise BoardError(f"board: status must be one of: {', '.join(STATUSES)}")
            changes["status"] = status
        if executor is not None:
            if executor not in EXECUTORS:
                raise BoardError(f"board: executor must be one of: {', '.join(EXECUTORS)}")
            changes["executor"] = executor
        if pr is not None:
            changes["pr"] = _one_line(pr, "the pr", required=False)
        if title is not None:
            changes["title"] = _one_line(title, "the title")
            if task is None and owner.kind in ("goal", "finding") \
                    and changes["title"].startswith(board_schema.FINDING_PREFIX) != (owner.kind == "finding"):
                return _finding_title(owner.kind)
        if new_body is not None:
            changes["body"] = _body_text(new_body)
        if priority is not None:
            changes["priority"] = _one_line(priority, "the priority", required=False)
        if zone is not None:
            changes["zone"] = _names(_one_line(zone, "the zone", required=False))
        if depends_on is not None:
            changes["depends_on"] = _names(_one_line(depends_on, "depends-on", required=False))
        if repo is not None:
            changes["repo"] = _one_line(repo, "the repo", required=False)
        if phase is not None:
            changes["phase"] = _one_line(phase, "the phase", required=False)
        changed = []
        for key, value in changes.items():
            if getattr(obj, key) != value:
                setattr(obj, key, value)
                changed.append(key.replace("_", "-"))
        if "depends-on" in changed:
            _no_cycle(tx.epics, ref)
        if text is not None:
            obj.comments.append(Comment(lead.iso(), who, comment_text(text)))
            changed.append("comment")
        if changed:
            tx.touch(owner)
            tx.note(ref, ", ".join(f"status {obj.status}" if key == "status" else key for key in changed))
        out = {"ref": ref, "changed": changed, "row": _row(tx.dir, owner, task)}
    return _done(out, tx)


def cmd_close_goals(config) -> dict:
    """Goals and features that are In progress, have tasks, and have only Done tasks become Done."""
    if barred := _barred():
        return barred
    who = _role()
    with _transaction(who) as tx:
        closed = [epic for epic in tx.epics if epic.kind in ("goal", "feature") and epic.status == "In progress"
                  and epic.tasks and all(task.status == "Done" for task in epic.tasks)]
        for epic in closed:
            epic.status = "Done"
            epic.comments.append(Comment(lead.iso(), who, comment_text(CLOSED_GOAL_COMMENT)))
            tx.touch(epic)
        refs = [epic.ref for epic in closed]
        tx.note("close-goals", f"closed {', '.join(refs)}")
    return _done({"closed": refs}, tx)


def _finding_title(kind: str) -> dict:
    """The refusal of a title that the "Finding:" rule (a finding has the prefix, a goal never does) forbids."""
    detail = f"a goal's title cannot start with {board_schema.FINDING_PREFIX}: findings are filed by the lead" \
        if kind == "goal" else f"a finding's title must start with {board_schema.FINDING_PREFIX}"
    return {"ok": False, "reason": "finding_title", "detail": detail}


def _no_cycle(epics: list[Epic], ref: str) -> None:
    """A BoardError naming the cycle when `ref` waits, through any chain of dependencies, for itself."""
    deps = {task.ref: task.depends_on for epic in epics for task in epic.tasks}
    seen: set[str] = set()

    def walk(path: list[str]) -> None:
        for dep in deps.get(path[-1], []):
            if dep == ref:
                raise BoardError(f"board: a dependency cycle: {' -> '.join([*path, ref])}")
            if dep not in seen:
                seen.add(dep)
                walk([*path, dep])

    walk([ref])


def cmd_new(config, kind: str, repo: str, title: str, body_file, priority: str = "", phase: str = "") -> dict:
    if barred := _barred():
        return barred
    if _role() == "lead":
        return _refuse("the lead may not create epics")
    if kind not in ("goal", "feature"):
        raise BoardError("board: --kind must be goal or feature")
    title = _one_line(title, "the title")
    if kind == "goal" and title.startswith(board_schema.FINDING_PREFIX):
        return _finding_title(kind)
    body = _body_text(_read_input(body_file, "the body file"))
    with _transaction("human") as tx:
        ref = tx.alloc()
        epic = Epic(ref, kind, title, "Ready" if kind == "goal" else "In progress",
                    _one_line(repo, "the repo", required=False), _one_line(priority, "the priority", required=False),
                    _one_line(phase, "the phase", required=False), "human", lead.iso(), body)
        tx.add_epic(epic)
        tx.note(ref, f"new {kind}")
    return _done({"ref": ref, "file": str(tx.dir / epic.file)}, tx)


def cmd_task(config, epic: str, title: str, body_file, repo=None, priority: str = "", zone: str = "",
             depends_on: str = "", status: str = "Ready") -> dict:
    if barred := _barred():
        return barred
    if _role() == "lead":
        return _refuse("the lead may not create tasks")
    if status not in ("Ready", "Backlog"):
        raise BoardError("board: --status must be Ready or Backlog")
    title = _one_line(title, "the title")
    body = _body_text(_read_input(body_file, "the body file"))
    with _transaction("human") as tx:
        owner, task = tx.find(epic)
        if task is not None:
            raise BoardError(f"board: {epic} is a task, not an epic")
        ref = tx.alloc()
        task = Task(ref, title, status, board_schema.ASSIGNEE, _one_line(priority, "the priority", required=False),
                    _one_line(repo, "the repo", required=False) if repo else owner.repo,
                    _names(_one_line(zone, "the zone", required=False)),
                    _names(_one_line(depends_on, "depends-on", required=False)), "", "human", lead.iso(), body)
        owner.tasks.append(task)
        _no_cycle(tx.epics, ref)
        tx.touch(owner)
        tx.note(ref, f"new task in {owner.ref}")
    return _done({"ref": ref, "file": str(tx.dir / owner.file)}, tx)


def cmd_zones(config, new_zones: str | None = None) -> dict:
    """The zone names of the board; with `new_zones` ("a, b, c") the operator replaces them, except that a zone some
    task uses stays."""
    if new_zones is None:
        with _read() as (meta, _epics):
            return {"zones": list(meta["zones"])}
    if barred := _barred():
        return barred
    if _role() == "lead":
        return _refuse("the lead may not change the zones")
    names = _names(_one_line(new_zones, "the zones", required=False))
    with _transaction("human") as tx:
        dropped = sorted({zone for epic in tx.epics for task in epic.tasks for zone in task.zone} - set(names))
        if dropped:
            return {"ok": False, "reason": "zone_in_use", "detail": f"tasks still use: {', '.join(dropped)}"}
        if names != tx.meta["zones"]:
            tx.meta["zones"] = names
            tx.meta_dirty = True
            tx.note("zones", f"set {', '.join(names) or 'none'}")
    return _done({"zones": names}, tx)


def _next_id(config, problems: list[str]) -> int:
    """One above every number in use: the registry, merge.json and outside.json, and every task branch of every
    checkout in [repos]."""
    used: list[int] = []
    registry, state = lead.load_registry(), lead.state_dir()
    for table in (registry["workers"], registry.get("planners"), lead._read_json(state / "merge.json", {}),
                  lead._read_json(state / "outside.json", {})):
        for key in table if isinstance(table, dict) else []:
            match = KEY_REF_RE.fullmatch(key)
            used += [int(match.group(1))] if match else []
    for name, path in sorted(config.repos.items()):
        try:  # a refs-only read of a [repos] checkout (runner._git), not a git call on the board
            out = runner._git(path, "for-each-ref", "--format=%(refname)", "refs/heads/task/",
                              "refs/remotes/origin/task/").stdout
        except (runner.RunnerError, OSError) as exc:  # an unknown branch set could hide a number in use
            problems.append(f"repo {name}: cannot list the task branches: {exc}")
            continue
        used += [int(match.group(1)) for match in map(TASK_BRANCH_NUMBER_RE.match, out.split()) if match]
    return max(used, default=0) + 1


def cmd_init(config, next_id: int) -> dict:
    if barred := _barred():
        return barred
    if _role() == "lead":
        return _refuse("the lead may not create the board")
    if isinstance(next_id, bool) or not isinstance(next_id, int) or next_id < 1:
        raise BoardError("board: --next-id must be a positive integer")
    if board_dir().exists():
        return {"ok": False, "reason": "exists", "detail": f"{board_dir()} already exists"}
    problems: list[str] = []
    floor = _next_id(config, problems)  # one above every number a branch, entry or PR uses
    if problems:
        raise BoardError(f"board: cannot tell which numbers are in use: {'; '.join(problems)}")
    if next_id < floor:
        return {"ok": False, "reason": "next_id_in_use",
                "detail": f"VEN-{floor - 1} or a higher number is already used (registry, merge, outside, task "
                          f"branches): --next-id must be at least {floor}"}
    create_board({"version": META_VERSION, "next_id": next_id, "zones": []}, [], "init board", "human")
    return {"dir": str(board_dir()), "next_id": next_id}


# --- The planner's client -----------------------------------------------------------------------------------------

STATUS_OPTIONS = list(STATUSES)
ASSIGNEE_OPTIONS = [board_schema.ASSIGNEE, board_schema.PLANNER, HUMAN]


def _options(*names: str) -> list[dict]:
    return [{"name": name} for name in names]


def _text_prop(text: str) -> dict:
    return {"type": "rich_text", "rich_text": [{"plain_text": text}] if text else []}


def _select_prop(name: str) -> dict:
    return {"type": "select", "select": {"name": name} if name else None}


def _written(prop: dict) -> str:
    """A property in the write form (`{"rich_text": [...]}`, as `board_schema.prop_value` and `copy_value` make it) as text."""
    if not isinstance(prop, dict) or len(prop) != 1:
        raise BoardError(f"board: cannot read the property {prop!r}")
    kind, value = next(iter(prop.items()))
    try:
        if kind in ("title", "rich_text"):
            return "".join(item["text"]["content"] for item in value)
        if kind in ("select", "status"):
            return value["name"] if value else ""
        if kind == "multi_select":
            return ", ".join(item["name"] for item in value)
    except (KeyError, TypeError):
        raise BoardError(f"board: cannot read the {kind} property {value!r}") from None
    raise BoardError(f"board: a {kind!r} property cannot be written to the board")


def _blocks_text(blocks: list[dict]) -> str:
    """The text of the blocks `board_schema.text_blocks` makes, one line per block: "## ", "- " or no prefix."""
    prefixes = {"heading_2": "## ", "bulleted_list_item": "- ", "paragraph": ""}
    lines = []
    for block in blocks:
        kind = block.get("type") if isinstance(block, dict) else None
        if kind not in prefixes:
            raise BoardError(f"board: a block of type {kind!r} cannot be written to the board")
        try:
            lines.append(prefixes[kind] + "".join(item["text"]["content"] for item in block[kind]["rich_text"]))
        except (KeyError, TypeError):
            raise BoardError(f"board: cannot read the {kind} block") from None
    return "\n".join(lines)


def _page(epic: Epic, task: Task | None = None) -> dict:
    """A task or a goal/finding header in the page-dict shape the planner reads (read form)."""
    obj = task or epic
    props = {
        board_schema.PROP_ID: {"type": "unique_id", "unique_id": {"prefix": PREFIX, "number": _number(obj.ref)}},
        board_schema.PROP_TITLE: {"type": "title", "title": [{"plain_text": obj.title}]},
        board_schema.PROP_STATUS: {"type": "status", "status": {"name": obj.status}},
        board_schema.PROP_ASSIGNEE: _select_prop(task.executor if task else board_schema.PLANNER),
        board_schema.PROP_PRIORITY: _select_prop(obj.priority),
        board_schema.PROP_REPO: _select_prop(obj.repo),
        board_schema.PROP_DEPENDS: _text_prop(", ".join(task.depends_on) if task else ""),
        board_schema.PROP_ZONE: {"type": "multi_select", "multi_select": [{"name": z} for z in (task.zone if task else [])]},
        board_schema.PROP_GOAL: _text_prop(epic.ref if task else ""),
        board_schema.PROP_PHASE: _text_prop(epic.phase),
    }
    return {"id": obj.ref, "url": "", "created_time": obj.created,
            "created_by": {"id": "human" if obj.author in ("human", "import") else "venture"}, "properties": props}


class FileBoard:
    """The planner's board client over the files: eight calls (rows, schema, page, ...), answering in
    the page-dict shapes of `board_schema`, with the ref as the page id. Raises only BoardError. Every write is one commit, by `planner`
    (a task, a comment, a status) or by `lead` (the finding epic that `venture finding` files)."""

    def rows(self) -> list:
        with _read() as (_meta, epics):
            return [board_schema._row(_page(epic, task)) for epic, task in _all(epics)
                    if task is not None or epic.kind != "feature"]

    def schema(self) -> dict:
        with _read() as (meta, _epics):
            zones = list(meta["zones"])
        return {
            board_schema.PROP_ID: {"type": "unique_id", "unique_id": {"prefix": PREFIX}},
            board_schema.PROP_TITLE: {"type": "title", "title": {}},
            board_schema.PROP_STATUS: {"type": "status", "status": {"options": _options(*STATUS_OPTIONS)}},
            board_schema.PROP_ASSIGNEE: {"type": "select", "select": {"options": _options(*ASSIGNEE_OPTIONS)}},
            board_schema.PROP_PRIORITY: {"type": "select", "select": {"options": _options(*PRIORITIES)}},
            board_schema.PROP_DEPENDS: {"type": "rich_text", "rich_text": {}},
            board_schema.PROP_ZONE: {"type": "multi_select", "multi_select": {"options": _options(*zones)}},
            board_schema.PROP_GOAL: {"type": "rich_text", "rich_text": {}},
            board_schema.PROP_REPO: {"type": "select", "select": {"options": []}},
            board_schema.PROP_PHASE: {"type": "rich_text", "rich_text": {}},
        }

    def page(self, ref: str) -> dict:
        with _read() as (_meta, epics):
            for epic, task in _all(epics):
                if (task or epic).ref == ref:
                    return _page(epic, task)
        raise BoardError(f"board: {ref} is not on the board")

    def page_markdown(self, ref: str) -> str:
        with _read() as (_meta, epics):
            for epic, task in _all(epics):
                if (task or epic).ref == ref:
                    return (task or epic).body
        raise BoardError(f"board: {ref} is not on the board")

    def me(self) -> str:
        return "venture"  # so a goal this client created is never taken for a human's (planner._kind)

    def create_page(self, properties: dict, blocks: list[dict]) -> dict:
        """A task in the epic named by "Goal", or, with no "Goal", the "Finding:" epic `venture finding` files."""
        values = {name: _written(prop) for name, prop in properties.items()}
        known = {board_schema.PROP_TITLE, board_schema.PROP_STATUS, board_schema.PROP_ASSIGNEE, board_schema.PROP_PRIORITY, board_schema.PROP_GOAL,
                 board_schema.PROP_ZONE, board_schema.PROP_REPO, board_schema.PROP_PHASE, board_schema.PROP_DEPENDS}
        unknown = set(values) - known
        if unknown:
            raise BoardError(f"board: unknown properties: {', '.join(sorted(unknown))}")
        title = _one_line(values.get(board_schema.PROP_TITLE, ""), "the title")
        body = _body_text(_blocks_text(blocks))
        goal = values.get(board_schema.PROP_GOAL, "").strip()
        if goal:
            return self._create_task(goal, title, body, values)
        finding = {board_schema.PROP_TITLE, board_schema.PROP_STATUS, board_schema.PROP_ASSIGNEE, board_schema.PROP_REPO}
        if (values.get(board_schema.PROP_ASSIGNEE) == board_schema.PLANNER and title.startswith(board_schema.FINDING_PREFIX)
                and set(values) <= finding):
            return self._create_finding(title, body, values)
        raise BoardError("board: a page needs 'Goal' (a task) or the planner's 'Finding:' title (a finding)")

    def _create_task(self, goal: str, title: str, body: str, values: dict) -> dict:
        with _transaction("planner") as tx:
            epic, task = tx.find(goal)
            if task is not None:
                raise BoardError(f"board: {goal} is a task, not an epic")
            ref = tx.alloc()
            task = Task(ref, title, values.get(board_schema.PROP_STATUS, ""), values.get(board_schema.PROP_ASSIGNEE, ""),
                        values.get(board_schema.PROP_PRIORITY, ""), values.get(board_schema.PROP_REPO, ""),
                        _names(values.get(board_schema.PROP_ZONE, "")), board_schema.parse_depends(values.get(board_schema.PROP_DEPENDS, "")),
                        "", "planner", lead.iso(), body)
            epic.tasks.append(task)
            tx.touch(epic)
            tx.note(ref, f"created in {epic.ref}")
        return _page(epic, task)

    def _create_finding(self, title: str, body: str, values: dict) -> dict:
        with _transaction("lead") as tx:
            ref = tx.alloc()
            epic = Epic(ref, "finding", title, values.get(board_schema.PROP_STATUS, ""), values.get(board_schema.PROP_REPO, ""),
                        "", "", "lead", lead.iso(), body)
            tx.add_epic(epic)
            tx.note(ref, "new finding")
        return _page(epic)

    def comment(self, ref: str, text: str) -> None:
        with _transaction("planner") as tx:
            epic, task = tx.find(ref)
            (task or epic).comments.append(Comment(lead.iso(), "planner", comment_text(text)))
            tx.touch(epic)
            tx.note(ref, "comment")

    def set_status(self, ref: str, status: str) -> None:
        if status not in STATUSES:
            raise BoardError(f"board: status must be one of: {', '.join(STATUSES)}")
        with _transaction("planner") as tx:
            epic, task = tx.find(ref)
            obj = task or epic
            if obj.status == status:
                return
            obj.status = status
            tx.touch(epic)
            tx.note(ref, f"status {status}")
