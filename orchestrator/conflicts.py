"""Which tasks may run at the same time. Pure: the lead calls this and does not judge by eye.

Two tasks may run together if their repos differ or their zones do not overlap, and neither depends
on the other. A task with no zone conflicts with everything in its repo. Anything unknown is a conflict.
"""

import json
import re
from dataclasses import dataclass

SEPARATOR_RE = re.compile(r"[,;\n]")


@dataclass(frozen=True)
class Task:
    ref: str
    repo: str = ""
    zones: frozenset[str] = frozenset()
    depends_on: tuple[str, ...] = ()
    title: str = ""


def parse_list(value) -> list[str]:
    """A board field as a list: "a, b", a multi-select's JSON text '["a", "b"]', a list, or nothing."""
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    if isinstance(value, str):
        value = SEPARATOR_RE.split(value)
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def make_task(ref: str, repo: str = "", zone=None, depends_on=None, title: str = "") -> Task:
    return Task(ref=ref, repo=repo, zones=frozenset(z.casefold() for z in parse_list(zone)),
                depends_on=tuple(parse_list(depends_on)), title=title)


def _is_reference(reference: str, task: Task) -> bool:
    """By ID (VEN-3) or by a title prefix ending at a word boundary (VEN-1 is not VEN-10)."""
    if reference.casefold() == task.ref.casefold():
        return True
    return re.match(re.escape(reference) + r"(?!\w)", task.title, re.IGNORECASE) is not None


def conflict(a: Task, b: Task) -> str | None:
    """Why a and b must not run together, or None when they may."""
    if any(_is_reference(reference, b) for reference in a.depends_on):
        return f"{a.ref} depends on {b.ref}"
    if any(_is_reference(reference, a) for reference in b.depends_on):
        return f"{b.ref} depends on {a.ref}"
    if not a.repo or not b.repo:
        return "repo unknown"
    if a.repo != b.repo:
        return None
    if not a.zones or not b.zones:
        return f"no zone in the same repo: {(a if not a.zones else b).ref}"
    shared = a.zones & b.zones
    return f"same zone: {', '.join(sorted(shared))}" if shared else None


def select_tasks(ready: list[Task], active: list[Task], free_slots: int) -> dict:
    """Split `ready`, in its own order, into what starts now and what waits.

    `active` holds running workers and tasks with an open PR (any status but Done). A task taken here blocks the
    ones after it, and a task that waits for a slot is never skipped by a conflicting later one.
    """
    take, wait = [], []
    busy = list(active)
    for task in ready:
        blockers = [(other.ref, conflict(task, other)) for other in busy if other.ref != task.ref]
        blockers = [{"ref": ref, "reason": reason} for ref, reason in blockers if reason]
        if blockers:
            wait.append({"ref": task.ref, "reason": "conflict", "blocked_by": blockers})
        elif len(take) >= free_slots:
            wait.append({"ref": task.ref, "reason": "no_slot", "blocked_by": []})
            busy.append(task)
        else:
            take.append(task)
            busy.append(task)
    return {"take": take, "wait": wait}
