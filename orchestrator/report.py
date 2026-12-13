"""<logs>/runs.csv: one row per finished run, the daily run count and `report`.

The row is written when the outcome is known (`venture finish`, or `run-task` by hand).
The board status is the outcome there; `run-task` has no board, so it logs the run status.
A review round and a review fix get their row as they end, with their own outcome.
"""

import csv
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median

FIELDS = ["date", "ref", "stage", "duration_sec", "turns", "cost_usd", "outcome", "model"]
STAGES = ("dev", "review", "fix", "rebase", "merge", "plan")
# Not a worker run: neither the day limit nor the shares count it; its cost still adds to the task's median.
NOT_RUNS = {"merge", "review", "plan"}
CLOSED = {"Review", "Done", "COMPLETE", "COMPLETE_UNVERIFIED"}
BLOCKED = {"Blocked", "BLOCKED", "INCOMPLETE"}
RETURNED = {"Ready", "RATE_LIMITED"}  # back in the queue: neither closed nor blocked


def runs_path(log_dir: Path) -> Path:
    return Path(log_dir) / "runs.csv"


def _upgrade_header(path: Path) -> None:
    """Rewrite a file from an older FIELDS under the current header; its rows keep their values."""
    if not path.exists():
        return
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        if reader.fieldnames == FIELDS:
            return
        rows = list(reader)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS, extrasaction="ignore", restval="")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, path)


def append_run(log_dir: Path, ref: str, stage: str, duration_sec, turns, cost_usd, outcome: str,
               at: datetime | None = None, model: str | None = None) -> None:
    path = runs_path(log_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    _upgrade_header(path)
    new = not path.exists()
    at = at or datetime.now(timezone.utc)
    with path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        if new:
            writer.writeheader()
        writer.writerow({"date": at.isoformat(timespec="seconds"), "ref": ref, "stage": stage,
                         "duration_sec": duration_sec, "turns": turns,  # csv writes None as empty
                         "cost_usd": cost_usd, "outcome": outcome, "model": model})


def load_runs(log_dir: Path) -> list[dict]:
    """Rows with `date` parsed to an aware datetime; a row with a broken date is skipped."""
    try:
        text = runs_path(log_dir).read_text(encoding="utf-8")
    except OSError:
        return []
    rows = []
    for row in csv.DictReader(text.splitlines()):
        try:
            at = datetime.fromisoformat(row.get("date") or "")
        except ValueError:
            continue
        rows.append({**row, "date": at if at.tzinfo else at.replace(tzinfo=timezone.utc)})
    return rows


def runs_today(log_dir: Path, now: datetime | None = None) -> int:
    """Runs of the current UTC day."""
    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
    return sum(row["date"].astimezone(timezone.utc).date() == today for row in load_runs(log_dir)
               if row.get("stage") not in NOT_RUNS)


def _number(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _task_median(rows: list[dict], key: str) -> float | None:
    """Median over tasks: the stages and retries of one task add up to its total."""
    totals: dict[str, float] = {}
    for row in rows:
        value = _number(row.get(key))
        if value is not None:
            totals[row["ref"]] = totals.get(row["ref"], 0.0) + value
    return median(totals.values()) if totals else None


def safe_tool_name(name: str) -> str:
    """A tool name from worker output or a run.json, safe to print: anything outside [A-Za-z0-9_.:-] becomes `?`."""
    return re.sub(r"[^A-Za-z0-9_.:-]", "?", name)[:100]


def denial_totals(log_dir: Path, since: datetime) -> dict[str, int]:
    """Refused tool calls by tool name over the dev runs started since `since`: the `denials` of each
    <log_dir>/<ref>/<stamp>/run.json (review fixes and rebases write no run.json). A run without the field (an older
    run) or with a broken file adds nothing."""
    totals: dict[str, int] = {}
    try:
        paths = Path(log_dir).glob("*/*/run.json")
        for path in paths:
            try:
                started = datetime.strptime(path.parent.name, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
                if started < since:
                    continue
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            denials = data.get("denials") if isinstance(data, dict) else None
            if not isinstance(denials, dict):
                continue
            for name, count in denials.items():
                if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                    name = safe_tool_name(name)
                    totals[name] = totals.get(name, 0) + count
    except OSError:
        pass
    return totals


def summarize(log_dir: Path, days: int, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    rows = [row for row in load_runs(log_dir) if row["date"] >= since]
    runs = [row for row in rows if row.get("stage") not in NOT_RUNS]
    decided = sum(row["outcome"] not in RETURNED for row in runs)
    blocked = sum(row["outcome"] in BLOCKED for row in runs)
    return {
        "days": days,
        "runs": len(runs),
        "tasks_closed": len({row["ref"] for row in rows if row["outcome"] in CLOSED}),
        "blocked_runs": blocked,
        "decided_runs": decided,
        "blocked_share": blocked / decided if decided else None,
        "median_cost_usd": _task_median(rows, "cost_usd"),
        "median_duration_sec": _task_median(rows, "duration_sec"),
        "denials": denial_totals(log_dir, since),
    }


def format_summary(stats: dict) -> list[str]:
    share = stats["blocked_share"]
    cost, duration = stats["median_cost_usd"], stats["median_duration_sec"]
    denials = stats.get("denials") or {}
    return [
        f"last {stats['days']} days",
        f"runs:            {stats['runs']}",
        f"tasks closed:    {stats['tasks_closed']}",
        "blocked share:   " + (f"{share:.0%} ({stats['blocked_runs']} of {stats['decided_runs']} runs)"
                               if share is not None else "n/a"),
        "median cost:     " + (f"${cost:.2f} per task" if cost is not None else "n/a"),
        "median duration: " + (f"{duration / 60:.1f} min per task" if duration is not None else "n/a"),
        "denied calls:    " + (", ".join(f"{name} {count}" for name, count in sorted(denials.items()))
                              if denials else "none") + " (dev runs)",
    ]
