"""Self-update of the orchestrator checkout: `venture update`, run by the pane wrapper before each gate
as `venture update --auto`, which does nothing unless the config has `[update] auto = true` (off by default;
a hand-typed `venture update` always runs).

When origin/main moved and no worker is registered (in any instance of this machine, and one update at a time:
update.lock in the shared dir): git pull --ff-only, sh install.sh, the tests.
`restart: true` tells the wrapper to exec its new self. A failed step rolls back to the previous commit
and the old code keeps running. Anything left behind is told once as a line in notices.md of the board
and one `update` row in runs.csv. update.json
remembers it, so a bad commit is tried only once.
"""

import fcntl
import os
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from orchestrator import board, lead, runner

REPO = Path(__file__).resolve().parents[1]
SWITCH = runner.NO_UPDATE
TEST_COMMAND = ["python3", "-m", "unittest", "discover", "orchestrator/tests"]
GIT_TIMEOUT_SEC = 60
STEP_TIMEOUT_SEC = 600

NONE, WAIT, REFUSE, UPDATE = "none", "wait", "refuse", "update"
DIRTY = "the working copy has local changes"
DIVERGED = "main diverged from origin/main, no fast-forward"
PULL_FAILED = "git pull --ff-only failed"
INSTALL_FAILED = "sh install.sh failed"
RED_TESTS = "the orchestrator tests are red"

COMMENT_ATTEMPTS = 3


@dataclass
class Facts:
    on_main: bool
    head: str
    remote: str | None  # origin/main, None when origin could not be reached
    behind: bool  # origin/main has commits the checkout lacks
    fast_forward: bool
    dirty: bool
    workers: list[str]
    tried: str  # the commit that already failed


def decide(facts: Facts) -> tuple[str, str]:
    """(action, reason). Pure. Live workers come first: nothing is judged while they run on this code."""
    if not facts.on_main or not facts.remote or not facts.behind:
        return NONE, ""
    if facts.workers:
        return WAIT, f"workers in the registry: {', '.join(facts.workers)}"
    if facts.remote == facts.tried:
        return NONE, ""
    if facts.dirty:
        return REFUSE, DIRTY
    if not facts.fast_forward:
        return REFUSE, DIVERGED
    return UPDATE, ""


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess | None:
    """None when git could not finish: no answer is never read as a yes."""
    try:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, errors="replace",
                              timeout=GIT_TIMEOUT_SEC, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.TimeoutExpired):
        return None


def _ok(repo: Path, *args: str) -> bool:
    proc = _git(repo, *args)
    return proc is not None and proc.returncode == 0


def _out(repo: Path, *args: str) -> str:
    proc = _git(repo, *args)
    return proc.stdout.strip() if proc is not None and proc.returncode == 0 else ""


def _other_workers() -> list[str]:
    """`<instance>:<ref>` of the registered workers of every other instance on this machine: they run on this code
    too. Read only and tolerant; an instance that is not in the registry is not seen."""
    mine = lead.state_dir().resolve()
    registry = lead._read_json(lead.instances_path(), {})
    found = []
    for name, entry in sorted(registry.items() if isinstance(registry, dict) else []):
        state = entry.get("state") if isinstance(entry, dict) else None
        if not isinstance(state, str) or Path(state).expanduser().resolve() == mine:
            continue
        data = lead._read_json(Path(state).expanduser() / "workers.json", {})
        workers = data.get("workers") if isinstance(data, dict) else None
        found += [f"{name}:{ref}" for ref in sorted(workers if isinstance(workers, dict) else [])]
    return found


def read_facts(repo: Path, tried: str) -> Facts:
    head = _out(repo, "rev-parse", "HEAD")
    workers = sorted(lead.load_registry()["workers"]) + _other_workers()
    if _out(repo, "symbolic-ref", "--short", "-q", "HEAD") != "main":
        return Facts(False, head, None, False, False, False, workers, tried)
    remote = _out(repo, "rev-parse", "origin/main") if _ok(repo, "fetch", "-q", "origin", "main") else None
    if not remote:
        return Facts(True, head, None, False, False, False, workers, tried)
    return Facts(True, head, remote, not _ok(repo, "merge-base", "--is-ancestor", remote, head),
                 _ok(repo, "merge-base", "--is-ancestor", head, remote), runner.is_dirty(repo), workers, tried)


def log_path() -> Path:
    return lead.state_dir() / "update.log"


def _step(repo: Path, command: list[str]) -> bool:
    env = {**runner.worker_env(), SWITCH: "1"}
    try:
        with log_path().open("a", encoding="utf-8") as log:
            return subprocess.run(command, cwd=repo, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                  env=env, timeout=STEP_TIMEOUT_SEC).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def apply(repo: Path, head: str) -> str | None:
    """Pull, install, test. Returns why it failed, with the checkout and the skills back on `head`."""
    log_path().write_text("", encoding="utf-8")
    if not _ok(repo, "pull", "-q", "--ff-only", "origin", "main"):
        return PULL_FAILED
    problem = None if _step(repo, ["sh", "install.sh"]) else INSTALL_FAILED
    if not problem and not _step(repo, TEST_COMMAND):
        problem = RED_TESTS
    if problem:
        _ok(repo, "reset", "-q", "--hard", head)
        _step(repo, ["sh", "install.sh"])
    return problem


def post_comment(text: str) -> bool:
    """A line for the operator: in notices.md of the board."""
    return board.notice(text)


def memory_path() -> Path:
    return lead.state_dir() / "update.json"


def _load_memory() -> dict:
    data = lead._read_json(memory_path(), {})
    return data if isinstance(data, dict) else {}


def _report(memory: dict) -> None:
    """The failure comment, retried at later gates. A usage pause costs no attempt."""
    if memory.get("reported") or lead.active_pause():
        return
    text = f"The orchestrator did not move to {memory['sha'][:7]}: {memory['reason']}. Running on {memory['head'][:7]}."
    memory["attempts"] = memory.get("attempts", 0) + 1
    memory["reported"] = post_comment(text)
    if not memory["reported"] and memory["attempts"] >= COMMENT_ATTEMPTS:
        memory["reported"] = True
        lead.append_run("update", status="comment_failed", detail=text)
    lead._write_json(memory_path(), memory)


@contextmanager
def _update_lock():
    """One `venture update` on the machine at a time, whatever the instance (they share one checkout): yields False
    when another holds it. Every lead session holds it shared (lead-pane.sh), so an update also waits for a gap
    between the sessions of all instances. The kernel drops the lock with the process."""
    with (lead.shared_dir() / "update.lock").open("a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def cmd_update(config, repo: Path | None = None, auto: bool = False) -> dict:
    repo = repo or REPO

    def result(action: str, reason: str = "", restart: bool = False) -> dict:
        return {"action": action, "restart": restart, "reason": reason}

    if os.environ.get(SWITCH):
        return result(NONE)
    if auto and not config.update_auto:  # the wrapper's call with [update] auto = false: nothing at all
        return result(NONE)
    with _update_lock() as held:
        if not held:
            return result(NONE, "another instance is updating or has a lead session running")
        memory = _load_memory()
        facts = read_facts(repo, memory.get("sha", "") if memory.get("tried") else "")
        action, reason = decide(facts)
        status = "refused"
        if action == UPDATE:
            problem = apply(repo, facts.head)
            if not problem:
                detail = f"{facts.head[:7]}..{_out(repo, 'rev-parse', 'HEAD')[:7]}"
                lead.append_run("update", status="updated", detail=detail)
                memory_path().unlink(missing_ok=True)
                return result(UPDATE, f"updated {detail}, restarting the wrapper", restart=True)
            action, reason, status = REFUSE, problem, "rolled_back"
        if action == REFUSE and (memory.get("sha"), memory.get("reason")) != (facts.remote, reason):
            memory = {"sha": facts.remote, "head": facts.head, "reason": reason, "tried": status == "rolled_back"}
            lead._write_json(memory_path(), memory)  # before _report: a usage pause must not lose it
            lead.append_run("update", status=status, detail=f"{facts.remote[:7]}: {reason}")
        elif action == NONE and facts.remote and not facts.behind:
            memory = {}  # the checkout got there some other way: nothing left to tell
            memory_path().unlink(missing_ok=True)
        if memory:
            _report(memory)
        return result(action, reason)
