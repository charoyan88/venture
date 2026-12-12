"""The page-dict shapes of the task board that the planner and FileBoard share (no third-party deps).

Property names, the status and executor values, the read form of a page (`_row`) and the write form of a property
(`prop_value`, `copy_value`, `text_blocks`).
"""

import re
from dataclasses import dataclass

# Board property names.
PROP_TITLE = "Task"
PROP_STATUS = "Status"
PROP_ASSIGNEE = "Assignee"
PROP_PRIORITY = "Priority"
PROP_DEPENDS = "Depends on"
PROP_REPO = "Repo"
PROP_ID = "ID"
PROP_ZONE = "Zone"
PROP_GOAL = "Goal"
PROP_PHASE = "Phase"

ASSIGNEE = "Claude Code"
PLANNER = "Planner"
READY = "Ready"
DONE = "Done"
BACKLOG = "Backlog"
IN_PROGRESS = "In progress"
BLOCKED = "Blocked"
FINDING_PREFIX = "Finding:"
PRIORITY_ORDER = {"P0": 0, "P1": 1, "P2": 2}
# Property types copy_value can write.
COPY_KINDS = ("select", "multi_select", "rich_text", "relation")

COMMENT_CHUNK = 2000  # one rich_text item holds at most 2000 characters.


class SchemaError(Exception):
    """A property or a row that does not fit the page-dict shapes."""


@dataclass
class _Row:
    page_id: str
    ref: str
    title: str
    status: str
    assignee: str
    priority: str
    depends: str
    repo: str
    url: str
    created: str
    zone: str = ""
    goal: str = ""  # "Goal": the goal's ref (text) or page ids (relation), comma-separated
    created_by_id: str = ""  # the user who created the page; a page answer names only that id, not the user's type


def _plain(rich_text: list) -> str:
    return "".join(item.get("plain_text", "") for item in rich_text or [])


def _prop_text(prop: dict | None) -> str:
    """Plain-text value of a property of any of the types used on the board."""
    if not prop:
        return ""
    kind = prop.get("type")
    value = prop.get(kind)
    if kind in ("title", "rich_text"):
        return _plain(value)
    if kind in ("status", "select"):
        return (value or {}).get("name", "")
    if kind == "unique_id":
        value = value or {}
        if value.get("number") is None:
            return ""
        prefix = value.get("prefix")
        return f"{prefix}-{value['number']}" if prefix else str(value["number"])
    if kind == "url":
        return value or ""
    if kind == "multi_select":
        return ", ".join(item.get("name", "") for item in value or [])
    if kind == "relation":
        return ", ".join(item.get("id", "") for item in value or [])
    return ""


def _row(page: dict) -> _Row:
    props = page.get("properties", {})
    return _Row(
        page_id=page["id"],
        ref=_prop_text(props.get(PROP_ID)),
        title=_prop_text(props.get(PROP_TITLE)),
        status=_prop_text(props.get(PROP_STATUS)),
        assignee=_prop_text(props.get(PROP_ASSIGNEE)),
        priority=_prop_text(props.get(PROP_PRIORITY)),
        depends=_prop_text(props.get(PROP_DEPENDS)),
        repo=_prop_text(props.get(PROP_REPO)),
        url=page.get("url", ""),
        created=page.get("created_time", ""),
        zone=_prop_text(props.get(PROP_ZONE)),
        goal=_prop_text(props.get(PROP_GOAL)),
        created_by_id=str((page.get("created_by") or {}).get("id") or ""),
    )


def _rich_text(text: str) -> list[dict]:
    chunks = [text[i:i + COMMENT_CHUNK] for i in range(0, len(text), COMMENT_CHUNK)] or [""]
    return [{"type": "text", "text": {"content": chunk}} for chunk in chunks]


def _names(value) -> list[str]:
    return [value] if isinstance(value, str) else list(value)


def prop_value(schema_prop: dict, value) -> dict:
    """The write value of a property by its schema type; a type this cannot write is an error naming it."""
    kind = schema_prop.get("type")
    if kind in ("title", "rich_text"):
        return {kind: _rich_text(str(value))}
    if kind in ("select", "status"):
        return {kind: {"name": value}}
    if kind == "multi_select":
        return {kind: [{"name": name} for name in _names(value)]}
    if kind == "relation":
        return {kind: [{"id": page_id} for page_id in _names(value)]}
    raise SchemaError(f"property {schema_prop.get('name', '?')!r} has type {kind!r}, which cannot be written")


def copy_value(prop: dict) -> dict:
    """The writable form of a page property (as read), to copy it onto another page."""
    kind = prop.get("type")
    value = prop.get(kind)
    if kind == "select":
        return {kind: {"name": value["name"]} if value else None}
    if kind == "multi_select":
        return {kind: [{"name": item["name"]} for item in value or []]}
    if kind == "rich_text":
        return {kind: [{"type": "text", "text": {"content": item.get("plain_text", "")}} for item in value or []]}
    if kind == "relation":
        return {kind: [{"id": item["id"]} for item in value or []]}
    raise SchemaError(f"property of type {kind!r} cannot be copied")


def text_blocks(markdown: str) -> list[dict]:
    """Page blocks of a small markdown: "## " heading_2, "- " bulleted_list_item, other non-empty lines paragraphs."""
    blocks = []
    for line in markdown.splitlines():
        if line.startswith("## "):
            kind, text = "heading_2", line[3:]
        elif line.startswith("- "):
            kind, text = "bulleted_list_item", line[2:]
        elif line.strip():
            kind, text = "paragraph", line
        else:
            continue
        blocks.append({"object": "block", "type": kind, kind: {"rich_text": _rich_text(text.strip())}})
    return blocks


def parse_depends(text: str) -> list[str]:
    """Split the free-text "Depends on" field into references ("VEN-1, VEN-3" -> ["VEN-1", "VEN-3"])."""
    return [part.strip() for part in re.split(r"[,;\n]", text or "") if part.strip()]
