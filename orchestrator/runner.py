"""One task run: clone of the branch -> `claude -p` -> logs -> snapshot of the clone's files -> intake.

A worker never touches the shared repository. It works in a clone of the task branch (`git clone --no-hardlinks`,
outside the working copy, no `origin`), and the orchestrator never opens that clone's `.git`: after the run it copies
the clone's files through directory fds into a directory of its own (no link followed, `.git` skipped), builds a tree
from the copy with Git under a scrubbed environment, and checks that tree out in an "intake" worktree of the real
repository, which is where `venture commit`, the review and the push work. The branch stays so the dispatcher can push
it and open a PR. A task whose earlier run left a WIP commit continues on that branch, rebased on fresh main.
"""

import errno
import functools
import atexit
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from orchestrator import instance, report
from orchestrator.config import DEFAULT_MODELS, DEFAULT_WORKER_EFFORT

STREAM_LOG = "stdout.jsonl"
DRAIN_TIMEOUT_SEC = 10  # after the agent exits; a background child of it may keep stdout open forever
NO_UPDATE = "VENTURE_NO_UPDATE"  # set for tests of a commit: their wrappers must not update anything
GROUP_GONE_SEC = 30  # after a run: how long a process of its group may stay before it is logged as a survivor
METADATA_DIR = ".venture"  # a run's own notes (the /inspect rule brief): never part of a snapshot, commit or PR

# Enough to test code and to commit on the task branch; nothing else. Reading and editing files is not listed:
# reads stay inside the worktree by the profile's own setting, and `Edit(/<worktree>/**)` (the one rule for every
# file-writing tool) is added per run by run_claude. `Skill` is absent on purpose: a skill can widen its own tools.
# Runs use --permission-mode dontAsk, so anything not listed is denied, never prompted.
ALLOWED_TOOLS = [
    "TodoWrite", "Agent",
    "Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)",
    "Bash(git add:*)", "Bash(git commit:*)", "Bash(git rev-parse:*)",
    "Bash(ls:*)", "Bash(cat:*)", "Bash(head:*)", "Bash(tail:*)", "Bash(wc:*)",
    "Bash(python -m unittest:*)", "Bash(python3 -m unittest:*)", "Bash(pytest:*)",
    "Bash(python -m pytest:*)", "Bash(python3 -m pytest:*)",
    "Bash(npm test:*)", "Bash(npm run test:*)", "Bash(npm run lint:*)", "Bash(go test:*)",
    "Bash(cargo test:*)", "Bash(make test:*)",
]

# On top of ALLOWED_TOOLS for the headless /inspect of `venture repo add` (the commands its allowed-tools list names,
# and the two scripts of its Phase 3.5 and 4). The run reads the skill by absolute path: the profile has no Skill
# tool and no user settings, so SKILLS_DIR is added to its readable places (`--add-dir` and the sandbox's allowRead).
SKILLS_DIR = Path("~/.claude/skills").expanduser()
INSPECT_TOOLS = [
    "Bash(stat:*)", "Bash(command -v:*)", "Bash(chmod +x .claude/hooks/*)",
    f"Bash(bash {SKILLS_DIR}/inspect/render-read-only-hook.sh:*)",
    f"Bash(python3 {SKILLS_DIR}/inspect/build-rule-brief.py:*)",
]

LIMIT_STATUS = "RATE_LIMITED"
STATUSES = ("COMPLETE", "COMPLETE_UNVERIFIED", "INCOMPLETE", "BLOCKED", LIMIT_STATUS)
# Only for errored runs, and only short texts: a worker may well write about limits in a real answer.
LIMIT_RE = re.compile(r"usage limit|limit reached|hit your .{0,30}limit|rate[ _]limit|too many requests", re.I)
LIMIT_TEXT_MAX = 1000
RESET_EPOCH_RE = re.compile(r"\|(\d{10})\b")  # "Claude AI usage limit reached|1761580800"
RESET_ISO_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?")
# "resets 3pm (UTC)", "resets at 3:30pm", "resets Oct 9 at 10am (Europe/Moscow)", "resets at 15:00"
RESET_TEXT_RE = re.compile(
    r"resets?(?:\s+at)?\s+(?:([A-Z][a-z]{2})[a-z]*\s+(\d{1,2})(?:,?\s+at)?\s+)?"
    r"(\d{1,2})(?:(:\d{2})\s*(am|pm)?|\s*(am|pm))(?:\s*\(([^)]+)\))?", re.I)
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
RESULT_RE = re.compile(r"^DEV_RESULT: (COMPLETE|COMPLETE_UNVERIFIED|INCOMPLETE|BLOCKED)$")
QUESTION_RE = re.compile(r"^QUESTION: (.+)$", re.MULTILINE)

HEADLESS_INSTRUCTIONS = """\
You are running unattended: nobody can answer questions. Never ask anything and never guess.
Work in this repository on the current branch and commit your changes there when done.
If you cannot finish without an answer, stop and write exactly one line `QUESTION: <one concrete question>`.
End your reply with exactly one final line, plain text, no formatting:
DEV_RESULT: COMPLETE|COMPLETE_UNVERIFIED|INCOMPLETE|BLOCKED
(COMPLETE_UNVERIFIED = done but tests could not be run; BLOCKED = needs the answer to QUESTION.)"""

# Sonnet workers took one refused command for "Bash is off" and gave up.
SHELL_RULES = """\
## Shell rules (from the orchestrator, not from the task)
Bash runs only the command forms listed at the end, checked one command at a time, with this worktree as
the working directory. Pass this section verbatim to every subagent you start.
- One plain command per call: no `cd`, `&&`, `;`, `|`, `2>&1` or other redirects, no heredocs, no
  `python3 -c` or `python3 -`. Read files with Read, Grep and Glob, not with the shell.
- A refused command means that form is not listed, not that Bash is off. Rewrite it as a listed form
  (for example `python3 -m unittest orchestrator.tests.test_runner`) and carry on.
- Never stop the task because a command was refused. If the tests cannot be run in any listed form,
  finish the work and end with DEV_RESULT: COMPLETE_UNVERIFIED, naming the command you would have run.
Allowed Bash forms:"""

# Only when the repo has a table of outside commands in the config. The one exception to "never stop": the worker
# finishes everything else, commits, and asks by name. The lead runs a name from the table, never a command line.
OUTSIDE_RULES = """\
## Outside commands (from the orchestrator, not from the task)
Some commands cannot run in this sandbox (Docker, localhost). You cannot run them, but the lead can, and only these
fixed names. If you need one's result, finish everything else first and commit it, then end your reply with exactly
these two lines, the second one last, plain text:
QUESTION: outside: <name>
DEV_RESULT: BLOCKED
The lead runs the command and starts you again with its result in the task. Ask for a name below, nothing else.
Names:"""
OUTSIDE_AFTER_REVIEW = " (runs this repository's own files: the lead runs it only after review, so do not ask for it: end with DEV_RESULT: COMPLETE_UNVERIFIED and name it in your reply)"

# A headless run cannot write to a path with a `.claude` segment, at any depth (Claude Code 2.1.316, verified live
# 31.10: `.venture-staged/.claude/x.md` is refused, `.venture-staged/dot-claude/x.md` is not). Workers stage
# `.claude/<rest>` as STAGING_DIR/STAGED_CLAUDE/<rest>, `venture commit` applies it back.
STAGING_DIR = ".venture-staged"
STAGED_CLAUDE = "dot-claude"
STAGING_RULES = f"""\
## Staged files (from the orchestrator, not from the task)
A write to any path with a `.claude` segment is refused in this run, wherever that segment is. Pass this
section verbatim to every subagent you start.
- To change a `.claude/docs/*.md` file, write its complete new text to `{STAGING_DIR}/{STAGED_CLAUDE}/<rest>`,
  where `.claude/<rest>` is the file: `.claude/docs/architecture.md` is written to
  `{STAGING_DIR}/{STAGED_CLAUDE}/docs/architecture.md`. The root `CLAUDE.md`, if writing it is refused, is
  written to `{STAGING_DIR}/CLAUDE.md`.
- `venture commit` copies a staged `{STAGED_CLAUDE}/docs/<name>.md` to `.claude/docs/<name>.md` and a staged
  `CLAUDE.md` into place, commits them and deletes `{STAGING_DIR}/`. Any other staged path is not applied and
  is reported for a human.
- Exception, only when the task itself says it is an /inspect run: stage every file you would write under
  `.claude/` (docs, `docs/domain/`, agents, `skills/dev/SKILL.md`, hooks) and `CLAUDE.md` the same way, and
  `venture commit` applies all of them.
- Never commit `{STAGING_DIR}/`: leave it uncommitted."""


class RunnerError(Exception):
    pass


@dataclass
class RunResult:
    status: str  # one of STATUSES
    question: str | None
    has_commits: bool
    uncommitted: bool  # the run left changes it did not commit (saved as uncommitted.patch)
    branch: str
    log_dir: str
    timed_out: bool = False
    cost_usd: float | None = None
    num_turns: int | None = None
    session_id: str | None = None
    is_error: bool | None = None
    result_line: str | None = None
    duration_sec: float | None = None
    resets_at: str | None = None  # RATE_LIMITED: when the limit resets, if the error says
    model: str | None = None
    denials: dict[str, int] = field(default_factory=dict)  # tool name -> refused calls; counts only, never the input


def slugify(title: str, max_len: int = 40) -> str:
    """"VEN-4. Runner: worktree + claude -p + log" -> "runner-worktree-claude-p-log"."""
    title = re.sub(r"^[A-Za-z]+-\d+\.?\s*", "", title)  # drop a leading "VEN-4." style prefix
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return slug[:max_len].rstrip("-") or "task"


def branch_name(ref: str, title: str) -> str:
    return f"task/{ref}-{slugify(title)}"


def build_prompt(repo: Path, title: str, spec: str, dispatcher_review: bool = False) -> str:
    """/dev headless when the repo has the skill, otherwise the spec plus the DEV_RESULT contract.
    dispatcher_review adds [DISPATCHER-REVIEW]: the result goes through `venture review`, so /dev skips its reviewer."""
    if (repo / ".claude" / "skills" / "dev").is_dir():
        marker = " [DISPATCHER-REVIEW]" if dispatcher_review else ""
        return f"/dev [HEADLESS]{marker} {title}\n\n{spec}"
    return f"{title}\n\n{spec}\n\n{HEADLESS_INSTRUCTIONS}"


def shell_rules(allowed_tools: list[str], outside: dict[str, bool] | None = None) -> str:
    """STAGING_RULES, then SHELL_RULES followed by the Bash rules of allowed_tools, one per line, then (when the repo
    has any) OUTSIDE_RULES with the names of its outside commands. `outside` maps a name to whether the command runs
    the repo's own files (those wait for the review)."""
    forms = [tool[len("Bash("):-1] for tool in allowed_tools if tool.startswith("Bash(") and tool.endswith(")")]
    parts = [STAGING_RULES, "", SHELL_RULES, *(f"- `{form}`" for form in forms)]
    if outside:
        parts += ["", OUTSIDE_RULES, *(f"- `{name}`{OUTSIDE_AFTER_REVIEW if files else ''}"
                                       for name, files in sorted(outside.items()))]
    return "\n".join(parts)


def parse_dev_result(text: str) -> tuple[str | None, str | None]:
    """(status, question) from the agent's final text; status is None when the line is missing."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return None, None
    match = RESULT_RE.match(lines[-1])
    if not match:
        return None, None
    status = match.group(1)
    question = None
    if status == "BLOCKED":
        found = QUESTION_RE.findall(text)
        question = found[-1].strip() if found else None
    return status, question


def limit_message(data: dict | None, failure_text: str = "") -> str | None:
    """The usage-limit error of a `claude -p` run, or None.

    `data` is its JSON result; without one, `failure_text` is what a failed process printed.
    """
    if isinstance(data, dict):
        if not data.get("is_error"):
            return None
        text = data.get("result") if isinstance(data.get("result"), str) else ""
        if len(text) <= LIMIT_TEXT_MAX and LIMIT_RE.search(text):
            return text
        return text[:LIMIT_TEXT_MAX] or "API error 429" if data.get("api_error_status") == 429 else None
    tail = failure_text[-LIMIT_TEXT_MAX:]
    return tail if LIMIT_RE.search(tail) else None


def _reset_from_words(match: re.Match, now: datetime) -> datetime | None:
    month, day, hour, minutes, am_pm_a, am_pm_b, zone = match.groups()
    try:
        tz = ZoneInfo(zone.strip()) if zone else now.astimezone().tzinfo
    except (ZoneInfoNotFoundError, ValueError, OSError):
        tz = now.astimezone().tzinfo
    hour, am_pm = int(hour), (am_pm_a or am_pm_b or "").lower()
    if am_pm:
        hour = hour % 12 + (12 if am_pm == "pm" else 0)
    local = now.astimezone(tz)
    try:
        at = local.replace(hour=hour, minute=int(minutes[1:]) if minutes else 0, second=0, microsecond=0)
        if month:
            at = at.replace(month=MONTHS.index(month.lower()) + 1, day=int(day))
            return at if at > now else at.replace(year=at.year + 1)
    except ValueError:  # includes a word that is not a month
        return None
    return at if at > now else at + timedelta(days=1)


def parse_limit_reset(text: str, now: datetime | None = None) -> str | None:
    """Reset time named in a limit error as ISO UTC; None when absent, unreadable or already past."""
    now = now or datetime.now(timezone.utc)
    at = None
    if match := RESET_EPOCH_RE.search(text):
        at = datetime.fromtimestamp(int(match.group(1)), timezone.utc)
    elif match := RESET_ISO_RE.search(text):
        try:
            at = datetime.fromisoformat(match.group(0).replace("Z", "+00:00"))
        except ValueError:
            return None
        at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    elif match := RESET_TEXT_RE.search(text):
        at = _reset_from_words(match, now)
    if at is None or at <= now:
        return None
    return at.astimezone(timezone.utc).isoformat(timespec="seconds")


# --- The confined profile: every `claude` the orchestrator starts gets it ---------------------------------------
# Claude Code's own sandbox and permission rules, so no agent reads or writes outside its project on any OS
# (Linux/WSL2: bubblewrap + socat, macOS: Seatbelt). One function builds the flags, one the settings file.

# Read allowed by the sandbox besides the worktree. Linux: what the probe on 2.1.316 needed (python, git, shell,
# TLS). macOS is not probed: a toolchain outside these goes into [repos_read].
SYSTEM_READ = {
    "linux": ["/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc/ld.so.cache", "/etc/alternatives", "/etc/ssl",
              "/etc/localtime", "/etc/passwd", "/etc/group", "/etc/nsswitch.conf", "/etc/gitconfig", "/dev", "/proc"],
    "darwin": ["/usr", "/bin", "/sbin", "/System", "/Library", "/dev", "/private/etc/ssl", "/private/etc/localtime",
               "/private/etc/passwd", "/private/etc/group", "/private/etc/gitconfig"],
}


def system_read_paths() -> list[str]:
    """[] on a platform whose sandbox is not supported: the canary then fails."""
    return list(SYSTEM_READ.get("linux" if sys.platform.startswith("linux") else sys.platform, []))


def scoped_rule(tool: str, path: Path) -> str:
    """`Tool(/<abs path>/**)`: a leading `//` is an absolute path in a permission rule."""
    return f"{tool}(/{Path(path).resolve()}/**)"


def profile_settings(worktree: Path, allow: list[str], *, read_paths=(), deny=(), bash: bool = True) -> dict:
    """The settings file of a confined run: reads outside the worktree blocked for the file tools and, through the
    sandbox, for every command; no unsandboxed command, no hooks, no auto memory. `allow` holds the permission rules.

    bash=False is for a run with no Bash tool (the reviewer, the planner, the gate): no command runs, so there is
    nothing to sandbox, and `failIfUnavailable` must not stop the run that reports a missing sandbox."""
    root = str(Path(worktree).resolve())
    permissions = {"allow": list(allow), "blockReadsOutsideWorkingDirectories": True}
    if deny:
        permissions["deny"] = list(deny)
    settings = {"permissions": permissions, "disableAllHooks": True, "autoMemoryEnabled": False}
    if bash:
        settings["sandbox"] = {
            "enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
            "autoAllowBashIfSandboxed": False, "network": {"strictAllowlist": True},
            "filesystem": {"denyRead": ["/"],
                           "allowRead": [root, *system_read_paths(), *(str(p) for p in read_paths)]},
        }
    return settings


def write_settings(path: Path, worktree: Path, allow: list[str], **kwargs) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(profile_settings(worktree, allow, **kwargs), indent=2) + "\n", encoding="utf-8")
    return path


def profile_flags(settings: Path, *, sources: str, effort: str | None = None, add_dirs=()) -> list[str]:
    """Workers and the canary: sources "project" (CLAUDE.md, /dev and its agents load) and an effort. The reviewer,
    the planner, the gate and the merge run: sources "" and no slash commands, no effort. The settings file carries
    the allow rules: none of these flags is variadic, so a flag may follow any of them."""
    flags = ["--permission-mode", "dontAsk", "--strict-mcp-config", "--setting-sources", sources,
             "--settings", str(settings)]
    if not sources:
        flags.append("--disable-slash-commands")
    if effort:
        flags += ["--effort", effort]
    for path in add_dirs:
        flags += ["--add-dir", str(path)]
    return flags


# The tools a worker's run has at all (live run, claude 2.1.322: an allow list that omits `Skill` leaves the tool in the
# init event's list; only an explicit --tools list takes it out). What the run may do with each is in the settings.
WORKER_TOOLS = ["Bash", "Read", "Edit", "Write", "NotebookEdit", "Glob", "Grep", "TodoWrite", "Agent"]


def claude_command(claude: str, prompt: str, max_turns: int, model: str, settings: Path,
                   effort: str = DEFAULT_WORKER_EFFORT, add_dirs=()) -> list[str]:
    return [
        claude, "-p", prompt,
        "--model", model,
        "--output-format", "stream-json", "--verbose",
        "--max-turns", str(max_turns),
        *profile_flags(settings, sources="project", effort=effort, add_dirs=add_dirs),
        "--no-session-persistence",
        "--tools", ",".join(WORKER_TOOLS),  # last: the flag takes a list, so no positional argument may follow it
    ]


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Git with the operator's own configuration: refs, fetch, push, anything that reads no worker content."""
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, errors="replace")
    if check and proc.returncode != 0:
        raise RunnerError(f"git {' '.join(args)}: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc


# --- The one Git environment for everything that touches worker content (Revision 5 item 2) -------------------------
# Every GIT_* variable of the lead goes; system and global config, system attributes and the XDG files are off, so the
# only configuration is what is set here and the repository's own. Push and fetch use `_git` and keep the full config.
GIT_KEEP_ENV = ("GIT_EXEC_PATH",)  # where Git finds its own programs: the operator's, not a way to steer a run
GIT_WORKER_FLAGS = ["-c", "core.protectHFS=true", "-c", "core.protectNTFS=true", "-c", "core.fsmonitor=false",
                    "-c", "core.hooksPath=/dev/null", "-c", "core.symlinks=true", "-c", "core.commitGraph=false",
                    "-c", "core.untrackedCache=false"]
_EMPTY_XDG: list[str] = []


def _empty_xdg() -> str:
    """An empty directory for XDG_CONFIG_HOME: Git's default attributes and ignore files live there."""
    if not _EMPTY_XDG or not os.path.isdir(_EMPTY_XDG[0]):
        path = tempfile.mkdtemp(prefix="venture-xdg-")
        _EMPTY_XDG[:] = [path]
        atexit.register(shutil.rmtree, path, True)
    return _EMPTY_XDG[0]


def git_env(index: Path | None = None) -> dict[str, str]:
    env = {name: value for name, value in os.environ.items()
           if not name.startswith("GIT_") or name in GIT_KEEP_ENV}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1",
               GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0",
               XDG_CONFIG_HOME=_empty_xdg())
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    return env


@functools.lru_cache(maxsize=64)
def _identity(repo: str) -> tuple[str, str]:
    """(name, email) Git would commit with in repo, read once from the operator's configuration and environment."""
    proc = subprocess.run(["git", "-C", repo, "var", "GIT_AUTHOR_IDENT"], capture_output=True, text=True,
                          errors="replace")
    match = re.fullmatch(r"(.*) <(.*)> \d+ [+-]\d{4}\s*", proc.stdout) if proc.returncode == 0 else None
    return (match.group(1), match.group(2)) if match else ("Venture", "venture@localhost")


@functools.lru_cache(maxsize=8)
def _excludes(home: str, xdg: str, global_config: str) -> str | None:
    """The operator's global ignore file: core.excludesFile, else Git's default one. Patterns only, nothing runs
    (the arguments only key the cache)."""
    proc = subprocess.run(["git", "config", "--global", "--path", "core.excludesFile"], capture_output=True,
                          text=True, errors="replace", cwd="/")
    path = proc.stdout.strip() if proc.returncode == 0 else ""
    if not path:
        default = Path(xdg or Path(home) / ".config") / "git" / "ignore"
        path = str(default) if default.is_file() else ""
    return path or None


def wgit(repo: Path, *args: str, check: bool = True, git_dir: Path | None = None, work_tree: Path | None = None,
         index: Path | None = None, text: bool = True, input: bytes | None = None,
         timeout: float | None = None) -> subprocess.CompletedProcess:
    """Git over worker content, in the scrubbed environment. `repo` is the directory it runs in (-C); with `git_dir`
    and `work_tree` it runs on that repository's objects over that tree instead (the snapshot), with `work_tree` as the
    working directory. text=False gives bytes."""
    cmd = ["git"]
    cwd = None
    if git_dir is not None:
        cmd += [f"--git-dir={git_dir}", f"--work-tree={work_tree}"]
        cwd = work_tree
    else:
        cmd += ["-C", str(repo)]
    name, email = _identity(str(repo))
    cmd += [*GIT_WORKER_FLAGS, "-c", f"user.name={name}", "-c", f"user.email={email}"]
    excludes = _excludes(os.environ.get("HOME", ""), os.environ.get("XDG_CONFIG_HOME", ""),
                         os.environ.get("GIT_CONFIG_GLOBAL", ""))
    if excludes:
        cmd += ["-c", f"core.excludesFile={excludes}"]
    cmd += list(args)
    try:
        proc = subprocess.run(cmd, capture_output=True, env=git_env(index), cwd=cwd, input=input, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RunnerError(f"git {' '.join(args[:3])}: timed out after {timeout}s") from None
    if text:
        proc = subprocess.CompletedProcess(proc.args, proc.returncode, proc.stdout.decode("utf-8", "replace"),
                                           proc.stderr.decode("utf-8", "replace"))
    if check and proc.returncode != 0:
        err = proc.stderr if text else proc.stderr.decode("utf-8", "replace")
        out = proc.stdout if text else proc.stdout.decode("utf-8", "replace")
        raise RunnerError(f"git {' '.join(args[:4])}: {err.strip() or out.strip()}")
    return proc


def _group_gone(pgid: int, wait: float) -> bool:
    """Whether no process is left in the process group, polling for up to `wait` seconds."""
    deadline = time.monotonic() + wait
    while True:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return True  # the id now belongs to somebody else's group: ours is gone
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _kill_group(proc: subprocess.Popen) -> None:
    """SIGTERM, then SIGKILL, to the whole process group of proc (it leads one). The leader having exited is not
    enough: the group must be empty."""
    for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 10)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            continue
        if _group_gone(proc.pid, wait):
            return


def kill_pgid(pgid: int) -> bool:
    """_kill_group for a group whose leader is not our child (a run `venture finish` finds still alive): SIGTERM,
    then SIGKILL, until the group is empty. True when it is."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return True
        if _group_gone(pgid, 10):
            return True
    return False


SCRUB_VAR = "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"  # forces permission mode default and silently drops the sandbox
# The instance variables name the live state, config and shared dir: no claude process, merge carrier or update
# test run gets them (a test run finds its own state from its own HOME).
NEVER_IN_WORKER_ENV = ("VENTURE_ROLE", SCRUB_VAR, "VENTURE_INSTANCE", "VENTURE_STATE_DIR", "VENTURE_CONFIG",
                       "VENTURE_SHARED_DIR", "VENTURE_LEAD_PIN")
KEEP_CLAUDE_ENV = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN")  # where the login is: a worker needs it
SECRET_NAME_RE = re.compile(r"^(GH_|GITHUB_)|(_TOKEN|_API_KEY)$|SECRET|PASSWORD", re.I)  # C2: a name that holds a secret


def worker_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for a worker: never the lead role, and nothing the lead's own session or herdr set.

    Every CLAUDE* variable goes (the scrub variable above all) except the two that say where the login is, and
    every HERDR_* variable. A variable whose name says it holds a secret (SECRET_NAME_RE) goes too, except the login's
    own: sandboxed test code can read the environment and write what it finds into the clone, so only what the
    worker's `claude` needs stays. Other names stay: this is a denylist, as decided for F17.
    """
    env = dict(os.environ if base is None else base)
    return {name: value for name, value in env.items()
            if name not in NEVER_IN_WORKER_ENV and not name.startswith("HERDR_")
            and (not name.startswith("CLAUDE") or name in KEEP_CLAUDE_ENV)
            and (name in KEEP_CLAUDE_ENV or not SECRET_NAME_RE.search(name))}


# `claude -p` stops background tasks (a subagent) 10 minutes after the last turn and the run ends INCOMPLETE; 0 waits
# for them, and the time limit stays with our own timeouts. Set on top of worker_env(), which drops every CLAUDE*.
BG_WAIT_ENV = {"CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "0"}
CLAUDE_TMPDIR_MAX = 70  # Claude Code falls back to the shared /tmp/claude-<uid> for a longer CLAUDE_CODE_TMPDIR


def run_tmpdir(log_dir: Path) -> Path:
    """The run's own CLAUDE_CODE_TMPDIR, `t` under its log dir; a short one in /tmp when that path is too long.
    The caller removes it after the run."""
    path = Path(log_dir).resolve() / "t"
    if len(str(path)) > CLAUDE_TMPDIR_MAX:
        return Path(tempfile.mkdtemp(prefix="vt-", dir="/tmp"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def is_wip(ref: str, subject: str) -> bool:
    return subject.startswith(f"{ref}: WIP (")


def wip_notes(repo: Path, ref: str, revs: str) -> list[str]:
    """Bodies of the WIP commits in revs, newest first. Subjects only: a body may quote one.

    An empty body still counts as a WIP commit: go by the list's length, not by a note's truth.
    """
    out = wgit(repo, "log", "-z", "--format=%s%n%b", revs).stdout
    records = (record.partition("\n") for record in out.split("\0"))
    return [body.strip() for subject, _, body in records if is_wip(ref, subject)]


def wip_branch(repo: Path, ref: str, base_branch: str = "main") -> str | None:
    """The task's branch that holds a WIP commit (a commit on top of origin/<base_branch>), if any."""
    out = _git(repo, "for-each-ref", "--format=%(refname:short)", f"refs/heads/task/{ref}-*").stdout
    return next((branch for branch in out.splitlines()
                 if wip_notes(repo, ref, f"origin/{base_branch}..{branch}")), None)


# The orchestrator's own repo must stay on main: `venture update` follows origin/main, and a base branch there would
# put what a worker made into the code that runs the lead without a human merge.
ORCHESTRATOR_REPO = Path(__file__).resolve().parents[1]


def is_orchestrator_repo(repo: Path) -> bool:
    """repo is this checkout, or another checkout of the same GitHub repository (the same `owner/name` of origin,
    case-insensitive). A checkout with no GitHub origin is not ours."""
    if Path(repo).expanduser().resolve() == ORCHESTRATOR_REPO:
        return True
    from orchestrator import lead  # call time: lead imports this module
    try:
        ours, theirs = lead._origin_slug(ORCHESTRATOR_REPO), lead._origin_slug(Path(repo).expanduser())
    except (lead.LeadError, RunnerError, OSError):
        return False
    return [part.lower() for part in ours] == [part.lower() for part in theirs]


def ensure_base(repo: Path, base_branch: str = "main") -> str:
    """Fetch origin and return the sha of origin/<base_branch>. A base branch other than main that origin does not
    have yet is created there, from origin/main, by a plain push (it never moves an existing branch).
    Raises RunnerError: for the orchestrator's own repo with a base other than main, or when git fails."""
    if base_branch != "main" and is_orchestrator_repo(repo):
        raise RunnerError(f"{repo}: the orchestrator's own repo must use base main, not {base_branch}")
    _git(repo, "fetch", "origin")
    if base_branch == "main":
        return _git(repo, "rev-parse", "origin/main").stdout.strip()
    tip = f"refs/remotes/origin/{base_branch}^{{commit}}"
    found = _git(repo, "rev-parse", "--verify", "--quiet", tip, check=False)
    if found.returncode == 0:
        return found.stdout.strip()
    try:
        main = _git(repo, "rev-parse", "origin/main").stdout.strip()
        _git(repo, "push", "origin", f"{main}:refs/heads/{base_branch}")
        _git(repo, "fetch", "origin")
        return _git(repo, "rev-parse", tip).stdout.strip()
    except RunnerError as exc:
        raise RunnerError(f"base branch {base_branch} is not on origin and cannot be created from origin/main: "
                          f"{exc}") from None


def make_clone(repo: Path, dest: Path, *, branch: str, commit: str, target: str) -> None:
    """The worker's checkout: a clone of repo (objects copied, not linked; no templates, so no hooks) on `branch` at
    `commit`, with no `origin` and `refs/remotes/origin/main` at `target`: inside the clone `origin/main` is the base
    branch of the task (what the worker diffs and rebases against), whatever the repo's base branch is.
    Git runs in it only here, before the worker exists. Raises RunnerError and leaves nothing behind on failure."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    name, email = _identity(str(repo))
    try:
        wgit(dest.parent, "clone", "-q", "--no-hardlinks", "--template=", "--no-checkout", str(repo), str(dest))
        wgit(dest, "remote", "remove", "origin")  # first: it deletes refs/remotes/origin/*, which target is then put back
        wgit(dest, "config", "user.name", name)
        wgit(dest, "config", "user.email", email)
        wgit(dest, "config", "core.editor", "true")  # a `git rebase --continue` must not wait for an editor
        wgit(dest, "checkout", "-q", "-B", branch, commit)
        wgit(dest, "update-ref", "refs/remotes/origin/main", target)
    except RunnerError:
        _rmtree(dest)
        raise


RMTREE_ONEXC = sys.version_info >= (3, 12)  # shutil.rmtree(onexc=) is new in 3.12; older Pythons have onerror=


def _rmtree(path: Path) -> None:
    """Remove a directory without following a link (shutil.rmtree works on directory fds); a directory the worker made
    unreadable gets its permissions back and one more try."""
    def fix(function, failed, exc):
        if isinstance(exc, PermissionError) or getattr(exc, "errno", None) in (errno.EACCES, errno.EPERM):
            for target in (os.path.dirname(failed) or ".", failed):
                try:
                    if not os.path.islink(target):  # chmod would follow a link out of the tree
                        os.chmod(target, 0o700)
                except OSError:
                    pass
    if os.path.lexists(path):
        if os.path.islink(path):
            os.unlink(path)
            return
        if RMTREE_ONEXC:
            shutil.rmtree(path, onexc=fix)
        else:  # Python 3.10 and 3.11: `onerror` gets (type, value, traceback) where `onexc` gets the exception
            shutil.rmtree(path, onerror=lambda function, failed, info: fix(function, failed, info[1]))
        shutil.rmtree(path, ignore_errors=True)


def remove_clone(clone: Path) -> None:
    _rmtree(Path(clone))


def _wip_rebase(repo: Path, wip: str, base: str, tmp: Path) -> str:
    """Rebase the WIP branch onto base in a temporary linked worktree, with the scrubbed Git environment; the branch
    ref moves with it. Returns the new head. A conflict leaves the branch as it was."""
    wgit(repo, "worktree", "add", str(tmp), wip)
    try:
        if wgit(tmp, "rebase", base, check=False).returncode != 0:
            wgit(tmp, "rebase", "--abort", check=False)
            raise RunnerError(f"branch {wip} holds a stopped run's work, but its rebase onto main conflicted")
    finally:
        remove_worktree(repo, tmp)
    return _git(repo, "rev-parse", wip).stdout.strip()


def prepare_worktree(repo: Path, ref: str, title: str, *, worktree_root: Path | None = None,
                     stamp: str, base_branch: str = "main") -> tuple[str, Path, str, str]:
    """git fetch + a clone outside the repo: of the task's WIP branch rebased on origin/<base_branch> (it keeps its
    slug), else of a new task/<ref>-<slug> branch from origin/<base_branch> (created here, in the repo).

    Returns (branch, clone, base, snap_base): base is origin/<base_branch> now (see `ensure_base`), snap_base the
    commit the clone was made from (base for a new branch, the rebased WIP head otherwise). Raises RunnerError if the
    rebase fails, leaving the branch as it was, or if there is no WIP branch and the new branch already exists.
    """
    repo = Path(repo).expanduser().resolve()
    branch = branch_name(ref, title)
    worktree_root = Path(worktree_root or instance.worktree_root()).expanduser().resolve()
    clone = worktree_root / f"{ref}-{stamp}"
    if clone.is_relative_to(repo):
        raise RunnerError(f"worktree root {worktree_root} must be outside the repo {repo}")
    base = ensure_base(repo, base_branch)
    worktree_root.mkdir(parents=True, exist_ok=True)
    wip = wip_branch(repo, ref, base_branch)
    if wip:
        snap_base = _wip_rebase(repo, wip, base, worktree_root / f"{ref}-{stamp}-wip")
        make_clone(repo, clone, branch=wip, commit=snap_base, target=base)
        return wip, clone, base, snap_base
    if _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0:
        raise RunnerError(f"branch {branch} already exists in {repo}")
    _git(repo, "branch", branch, base)
    try:
        make_clone(repo, clone, branch=branch, commit=base, target=base)
    except RunnerError:
        _git(repo, "branch", "-D", branch, check=False)
        raise
    return branch, clone, base, base


def _start(cmd: list[str], worktree: Path, *, stdin, stdout, stderr,
           env: dict[str, str] | None = None) -> subprocess.Popen:
    """env defaults to worker_env(); one passed in must already be built on it. Whatever it holds, the scrub
    variable and the lead role never reach the process."""
    env = {name: value for name, value in (worker_env() if env is None else env).items()
           if name not in NEVER_IN_WORKER_ENV}
    try:
        return subprocess.Popen(cmd, cwd=worktree, stdin=stdin, stdout=stdout, stderr=stderr,
                                env=env, start_new_session=True)
    except OSError as exc:
        raise RunnerError(f"cannot start {cmd[0]}: {exc}") from None


def _wait_or_kill(proc: subprocess.Popen, timeout_min: float) -> bool:
    try:
        proc.wait(timeout=timeout_min * 60)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        return True
    return False


def run_logged(cmd: list[str], worktree: Path, log_dir: Path, *, timeout_min: int, stdin=subprocess.DEVNULL) -> bool:
    """Run cmd in the worktree as a worker, with stdout.json/stderr.txt in log_dir; True if it timed out."""
    with (log_dir / "stdout.json").open("wb") as out, (log_dir / "stderr.txt").open("wb") as err:
        proc = _start(cmd, worktree, stdin=stdin, stdout=out, stderr=err, env={**worker_env(), **BG_WAIT_ENV})
        return _wait_or_kill(proc, timeout_min)


def _pump(pipe, path: Path, on_line: Callable[[str], None] | None) -> None:
    """Copy the stream to the log line by line, showing each line to on_line; the log always comes first."""
    with pipe, path.open("wb") as log:
        for raw in pipe:
            log.write(raw)
            log.flush()
            if on_line:
                try:
                    on_line(raw.decode("utf-8", "replace"))
                except Exception:  # a gone pane or an odd event must not cost the run its log
                    on_line = None


def run_streamed(cmd: list[str], worktree: Path, log_dir: Path, *, timeout_min: int,
                 on_line: Callable[[str], None] | None = None, status: dict | None = None,
                 env: dict[str, str] | None = None) -> bool:
    """Run cmd as a worker, with stdout in STREAM_LOG, stderr.txt and each line in on_line; True if it timed out."""
    with (log_dir / "stderr.txt").open("wb") as err:
        proc = _start(cmd, worktree, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err, env=env)
    from orchestrator import lead  # call time: lead imports this module
    lead.record_run_group(worktree, proc.pid)  # so `venture finish` can stop this run if its tab is closed (C3)
    pump = threading.Thread(target=_pump, args=(proc.stdout, log_dir / STREAM_LOG, on_line), daemon=True)
    pump.start()
    timed_out = _wait_or_kill(proc, timeout_min)
    _kill_group(proc)  # also after a normal exit: test code may have left a child in the run's group
    survivor = not _group_gone(proc.pid, GROUP_GONE_SEC)  # a process that changed group is out of reach; the copy of
    lead.record_run_group(worktree, None)                 # the clone is safe regardless, so go on and log it
    pump.join(DRAIN_TIMEOUT_SEC)
    if survivor:
        (log_dir / "survivors.txt").write_text(
            f"process group {proc.pid} still had members {GROUP_GONE_SEC}s after the run ended\n", encoding="utf-8")
    if status is not None:
        status["exit_code"] = proc.returncode
    return timed_out


SETTINGS_REFUSED = ("sandbox", "env", "apiKeyHelper")  # top-level keys of origin/main's project settings
PERMISSIONS_REFUSED = ("allow", "additionalDirectories")
SETTINGS_FILES = (".claude/settings.json", ".claude/settings.local.json")
CLAUDE_DIRS = ("agents", "skills", "commands", "hooks")  # under a `.claude` segment
GIT_CONFIG_FILES = (".gitattributes", ".lfsconfig", ".gitmodules", ".mcp.json")  # by name, at any depth


def _config_path(path: str) -> bool:
    """A path that changes what Claude Code or Git does inside a run: project settings, agents, skills, commands,
    hooks, MCP servers, attributes (filters), LFS and submodule config. At any depth, the stricter reading."""
    parts = PurePosixPath(path).parts
    if parts and parts[-1] in GIT_CONFIG_FILES:
        return True
    for index, part in enumerate(parts[:-1]):
        if part == ".claude":
            rest = parts[index + 1:]
            if rest[0] in CLAUDE_DIRS or (len(rest) == 1 and re.fullmatch(r"settings.*\.json", rest[0])):
                return True
    return False


def repo_problem(worktree: Path) -> str | None:
    """Why no run may start in this worktree, or None. Project settings are the one thing a past run could leave
    for the next, and `--setting-sources project` merges them: a repo whose origin/main settings widen
    permissions is refused, and a branch that changes any of the config paths goes to a human."""
    # Git runs in the clone here, before the worker exists (the clone holds only what the orchestrator wrote).
    if wgit(worktree, "rev-parse", "--verify", "--quiet", "origin/main", check=False).returncode != 0:
        return "origin/main is not known here, so what this branch changes cannot be checked"
    for name in SETTINGS_FILES:
        shown = wgit(worktree, "show", f"origin/main:{name}", check=False)
        if shown.returncode != 0:
            continue  # origin/main has no such file
        try:
            data = json.loads(shown.stdout)
        except ValueError:
            return f"origin/main:{name} is not valid JSON"
        data = data if isinstance(data, dict) else {}
        permissions = data.get("permissions") if isinstance(data.get("permissions"), dict) else {}
        found = [key for key in SETTINGS_REFUSED if key in data] \
            + [f"permissions.{key}" for key in PERMISSIONS_REFUSED if key in permissions]
        if found:
            return (f"origin/main:{name} sets {', '.join(found)}: the confined profile cannot take them in. "
                    f"Move the rules to [repos_tools] and [repos_read] of the config")
    changed = wgit(worktree, "diff", "--name-only", "--no-renames", "-z", "origin/main...HEAD").stdout.split("\0")
    touched = sorted(path for path in changed if path and _config_path(path))
    if touched:
        return f"this branch changes {', '.join(touched)}: that goes to a human, not to another run"
    return None


REPO_CONFIG_REFUSED_RE = re.compile(r"^(filter\..+|diff\..+\.textconv|core\.fsmonitor)$", re.I)


def repo_config_problem(repo: Path) -> str | None:
    """One line naming the key, when the repo's own `.git/config` (and what it includes) defines a clean/smudge filter,
    a textconv driver or an fsmonitor, or None. The snapshot's `add` reads that config: with such a key a worker's
    `.gitattributes` could make the orchestrator run that program over worker content. Global and system config
    are off in wgit's environment, so only this file matters."""
    proc = wgit(repo, "config", "--local", "--includes", "--list", "-z", check=False)
    if proc.returncode != 0:  # no repo, or an unreadable config: the snapshot's own git calls fail the same way
        return None
    for entry in proc.stdout.split("\0"):
        key = entry.split("\n", 1)[0]
        if REPO_CONFIG_REFUSED_RE.match(key):
            return f"{repo}/.git/config defines {key}, which the snapshot would run on worker content: remove it"
    return None


def run_claude(worktree: Path, title: str, spec: str, log_dir: Path, *, timeout_min: int, max_turns: int,
               claude: str = "claude", allowed_tools: list[str] | None = None,
               on_line: Callable[[str], None] | None = None, model: str = DEFAULT_MODELS["worker_model"],
               effort: str = DEFAULT_WORKER_EFFORT, read_paths=(), add_dirs=(),
               outside: dict[str, bool] | None = None, dispatcher_review: bool = False) -> dict:
    """Run `claude -p` in the worktree with logs; returns status/stats (see _collect) plus timed_out and model.

    Refused with RunnerError, before anything starts: when the sandbox check has not passed (see sandbox.py) and
    when repo_problem names a reason. read_paths: more places the run's commands may read; add_dirs: places the
    file tools may read too (the /inspect run's skills); outside: the repo's outside commands, name -> whether it
    runs the repo's files (see shell_rules).

    on_line gets every raw stream-json line as it arrives; without it the run prints nothing.
    """
    from orchestrator import sandbox  # call time: sandbox runs the canary through _run_claude
    problem = sandbox.problem(claude, effort) or repo_problem(worktree)
    if problem:
        raise RunnerError(problem)
    return _run_claude(worktree, title, spec, log_dir, timeout_min=timeout_min, max_turns=max_turns, claude=claude,
                       allowed_tools=allowed_tools, on_line=on_line, model=model, effort=effort,
                       read_paths=read_paths, add_dirs=add_dirs, outside=outside, dispatcher_review=dispatcher_review)


def _run_claude(worktree: Path, title: str, spec: str, log_dir: Path, *, timeout_min: int, max_turns: int,
                claude: str, allowed_tools: list[str] | None, on_line: Callable[[str], None] | None, model: str,
                effort: str, read_paths=(), add_dirs=(), outside: dict[str, bool] | None = None,
                dispatcher_review: bool = False) -> dict:
    """run_claude without the checks. Only the canary calls it: it must run before any check can have passed."""
    log_dir.mkdir(parents=True, exist_ok=True)
    tools = allowed_tools or ALLOWED_TOOLS
    prompt = f"{build_prompt(worktree, title, spec, dispatcher_review)}\n\n{shell_rules(tools, outside)}"
    (log_dir / "prompt.txt").write_text(prompt, encoding="utf-8")
    settings = write_settings(log_dir / "settings.json", worktree, [*tools, scoped_rule("Edit", worktree)],
                              read_paths=[*read_paths, *add_dirs])
    cmd = claude_command(claude, prompt, max_turns, model, settings, effort, add_dirs)
    started = time.monotonic()
    status: dict = {}
    tmp = run_tmpdir(log_dir)
    try:
        timed_out = run_streamed(cmd, worktree, log_dir, timeout_min=timeout_min, on_line=on_line, status=status,
                                 env={**worker_env(), **BG_WAIT_ENV, "CLAUDE_CODE_TMPDIR": str(tmp)})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    result = _collect(log_dir, timed_out, status.get("exit_code"))
    (log_dir / "result.txt").write_text((result["result_line"] or "") + "\n", encoding="utf-8")
    result["timed_out"] = timed_out
    result["duration_sec"] = round(time.monotonic() - started, 1)
    result["model"] = model
    return result


def chat_brief(worktree: Path, title: str, spec: str, tools: list[str]) -> str:
    """The brief file of a chat worker: what `claude -p` would get as its prompt, without the /dev prefix."""
    has_dev = (worktree / ".claude" / "skills" / "dev").is_dir()
    parts = [f"{title}\n\n{spec}"] + ([] if has_dev else [HEADLESS_INSTRUCTIONS]) + [shell_rules(tools)]
    return "\n\n".join(parts)


def chat_prompt(worktree: Path, brief: Path) -> str:
    """One line for `herdr agent prompt`: /dev headless when the repo has the skill, else just the pointer."""
    task = f"the task is in the brief file {brief}: read it and carry it out exactly, to its last line"
    if (worktree / ".claude" / "skills" / "dev").is_dir():
        return f"/dev [HEADLESS] [DISPATCHER-REVIEW] {task}"
    return f"Read and execute: {task}"


def chat_start_args(settings: Path, model: str) -> list[str]:
    """Arguments of the interactive claude after `herdr agent start ... --`: the same model and mode.

    The allowlist goes in a settings file, not on the command line: its rules hold parentheses and `*`,
    which a shell between herdr and claude could mangle.
    """
    return ["--model", model, "--permission-mode", "dontAsk", "--settings", str(settings)]


def write_chat_settings(path: Path, tools: list[str]) -> Path:
    path.write_text(json.dumps({"permissions": {"allow": tools}}, indent=2) + "\n", encoding="utf-8")
    return path


def transcripts_dir(worktree: Path) -> Path:
    """Where Claude Code keeps the session JSONL of a cwd: ~/.claude/projects/<path with non-alphanumerics as ->."""
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()
    return config_dir / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(Path(worktree).resolve()))


def find_transcript(worktree: Path) -> Path | None:
    """The newest session transcript of the worktree (a fresh directory: one session, a resumed one at most)."""
    files = sorted(transcripts_dir(worktree).glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None


def _text_blocks(content) -> list[str]:
    if isinstance(content, str):
        return [content]
    return [b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text"] \
        if isinstance(content, list) else []


# USD per million tokens: input, output. Cache writes cost 1.25x input, cache reads 0.1x. An estimate for
# the chat view (a transcript holds tokens, not cost); a model not listed gives no cost.
PRICE_PER_MTOK = {"opus": (5.0, 25.0), "sonnet": (3.0, 15.0), "haiku": (1.0, 5.0)}


def _usage_cost(model: str, usage: dict) -> float:
    price = next((p for family, p in PRICE_PER_MTOK.items() if family in model.lower()), None)
    if price is None:
        return 0.0
    tokens = lambda key: int(usage.get(key) or 0)  # noqa: E731
    return (tokens("input_tokens") * price[0] + tokens("output_tokens") * price[1]
            + tokens("cache_creation_input_tokens") * price[0] * 1.25
            + tokens("cache_read_input_tokens") * price[0] * 0.1) / 1_000_000


def chat_event(path: Path) -> dict | None:
    """A stream-json style `result` event built from a session transcript; None without any assistant turn.

    The final text is the last assistant message's text, the turns are the distinct assistant messages,
    `interventions` counts the prompts typed into the session after the first one. total_cost_usd is
    estimated from the per-message token usage (PRICE_PER_MTOK), sub-agents included; None when no
    message carries usage of a priced model.
    """
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    texts: dict[str, list[str]] = {}
    api_error: dict[str, bool] = {}
    session_id, prompts = None, 0
    costs: dict[str, float] = {}  # per message id: its blocks repeat one usage
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
        if entry.get("type") == "assistant" and isinstance(message.get("usage"), dict):
            costs[str(message.get("id") or entry.get("uuid") or len(costs))] = \
                _usage_cost(str(message.get("model") or ""), message["usage"])
        if entry.get("isSidechain"):
            continue
        session_id = entry.get("sessionId") or session_id
        if entry.get("type") == "assistant":
            key = str(message.get("id") or entry.get("uuid") or len(texts))
            texts.setdefault(key, []).extend(_text_blocks(message.get("content")))
            api_error[key] = bool(entry.get("isApiErrorMessage"))
        elif entry.get("type") == "user" and not entry.get("isMeta"):
            content = message.get("content")
            typed = isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "text" for b in content)
            if typed or isinstance(content, str):
                prompts += 1
    if not texts:
        return None
    last = list(texts)[-1]
    return {"type": "result", "result": "\n".join(t.strip() for t in texts[last] if t.strip()),
            "num_turns": len(texts), "total_cost_usd": round(sum(costs.values()), 4) or None, "session_id": session_id,
            "is_error": api_error[last], "interventions": max(prompts - 1, 0)}


def collect_chat(worktree: Path, log_dir: Path, timed_out: bool) -> dict:
    """Status and stats of a chat worker, as _collect gives them for `claude -p`.

    The transcript's result event is saved as STREAM_LOG, so everything that reads the final text of a
    run (_wip_message, the PR body) works unchanged. `interventions` is added to the stats.
    """
    log_dir.mkdir(parents=True, exist_ok=True)
    path = find_transcript(worktree)
    event = chat_event(path) if path else None
    (log_dir / "stderr.txt").touch()
    (log_dir / STREAM_LOG).write_text(json.dumps(event, ensure_ascii=False) + "\n" if event else "", encoding="utf-8")
    info = _collect(log_dir, timed_out, 0)
    info["interventions"] = event["interventions"] if event else 0
    return info


def branch_has_commits(worktree: Path, base: str) -> bool:
    return int(wgit(worktree, "rev-list", "--count", f"{base}..HEAD").stdout.strip() or 0) > 0


def is_dirty(worktree: Path) -> bool:
    return bool(wgit(worktree, "status", "--porcelain").stdout.strip())


def save_uncommitted(worktree: Path, log_dir: Path,
                     junk: Callable[[list[str]], list[str]] | None = None) -> bool:
    """Keep uncommitted work as uncommitted.patch: removing the worktree would discard it.

    junk picks staged paths to leave out of both the patch and the index, which stay identical.
    """
    if not is_dirty(worktree):
        return False
    wgit(worktree, "add", "-A")
    if junk:
        # Bytes, not text: wgit decodes text as "replace", and a name that is not UTF-8 would no longer match the index.
        staged = wgit(worktree, "diff", "--cached", "--name-only", "--no-renames", "-z", text=False).stdout.split(b"\0")
        left_out = junk([os.fsdecode(path) for path in staged if path])
        if left_out:
            # Literal: as a pathspec a name could also match, and unstage, a file that is not junk.
            wgit(worktree, "--literal-pathspecs", "reset", "-q", "--", *left_out)
    # Bytes: a file that is not UTF-8 (Latin-1 text) must reach the patch as it is, or `git apply` no longer matches it.
    patch = wgit(worktree, "diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", text=False).stdout
    if junk and not patch:
        return False
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "uncommitted.patch").write_bytes(patch)
    return True


def _staged_files(root: Path) -> set[str]:
    """The paths, relative to root, of every file and symlink under it (a link is a path, never followed)."""
    found = set()
    for here, dirs, files in os.walk(root, followlinks=False):
        for name in (*files, *(d for d in dirs if os.path.islink(os.path.join(here, d)))):
            found.add(os.path.relpath(os.path.join(here, name), root))
    return found


def save_staged(worktree: Path, log_dir: Path) -> Path | None:
    """Copy the worker's .venture-staged/ to <log_dir>/venture-staged: removing the worktree would discard it.

    Returns the copy, None when there is nothing staged (a symlink is not followed). An existing copy that holds a file
    or link the staging lacks is left as it is: a truncated staging (an intake that lost a file) must not replace the
    full copy."""
    staging = worktree / STAGING_DIR
    if staging.is_symlink() or not staging.is_dir() or next(staging.iterdir(), None) is None:
        return None
    copy = log_dir / "venture-staged"
    if os.path.lexists(copy) and not copy.is_symlink() and copy.is_dir():
        have = _staged_files(staging)
        # Path sets only, not contents: a run's log dir is made fresh at `prepare`, so a copy found here is this run's
        # own earlier copy, never another run's. It can be an older, fuller staging than the one now in `worktree`
        # (a review fix that staged less: the fix's own take keeps its copy in <log_dir>/review-fix/venture-staged),
        # and then the old copy is the one returned.
        if not _staged_files(copy) <= have:
            return copy
    shutil.rmtree(copy, ignore_errors=True)
    shutil.copytree(staging, copy, symlinks=True)
    return copy


def remove_worktree(repo: Path, worktree: Path) -> None:
    """Remove the worktree directory; the branch stays."""
    _git(repo, "worktree", "remove", "--force", str(worktree), check=False)
    if worktree.exists():
        shutil.rmtree(worktree, ignore_errors=True)
        _git(repo, "worktree", "prune", check=False)


# --- Taking the work: private copy, snapshot, intake ---------------------------------------------------------------
# The clone is data written by a worker that may still have a process running. Nothing here opens it by a path name
# after the first open of its root: every step goes through directory fds, never follows a link, never falls back to
# a path, and writes only into a directory the orchestrator made.

MIB = 1024 * 1024
COPY_FILE_MIN_CAP = 20 * MIB  # per-file cap: this or the biggest blob of snap_base if larger, or [repos_max_file_mib]
COPY_TOTAL_EXTRA = 500 * MIB  # total cap: the size of snap_base's tree plus this
COPY_ENTRIES_EXTRA = 100_000  # entry cap: the entries of snap_base's tree plus this
COPY_MAX_DEPTH = 256
COPY_TIMEOUT_SEC = 600
SNAPSHOT_GIT_TIMEOUT_SEC = 900
SNAPSHOT_IGNORED_MAX = 200  # ignored paths named in snapshot.json; the rest is only counted
LINK_HOPS_MAX = 40
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC  # NONBLOCK: a FIFO opens at once, fstat refuses it
_NEW_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC


class CopyError(RunnerError):
    pass


class TakeError(RunnerError):
    """The work could not be taken. `kept`: a directory with the worker's files (never its .git) left for a human;
    `tree`: the snapshot's tree id when one was built and refused."""

    def __init__(self, message: str, *, kept: Path | None = None, tree: str | None = None):
        super().__init__(message)
        self.kept, self.tree = kept, tree


@dataclass
class Snapshot:
    tree: str
    skipped: list  # [(path, reason)]: not copied, so the snapshot keeps their snap_base version
    staged: Path | None = None  # the worker's .venture-staged/, copied to the log dir
    ignored: list = field(default_factory=list)  # untracked paths an ignore rule kept out of the tree, capped
    ignored_total: int = 0  # how many there were
    ignored_error: str | None = None  # why they could not be listed (then `ignored` is empty and says nothing)


@dataclass
class _Copy:
    max_file: int
    max_total: int
    max_entries: int
    deadline: float
    skipped: list = field(default_factory=list)
    git_entries: int = 0
    entries: int = 0
    total: int = 0

    def tick(self) -> None:
        if time.monotonic() > self.deadline:
            raise CopyError(f"copying took longer than {COPY_TIMEOUT_SEC}s")

    def skip(self, path: str, reason: str) -> None:
        self.skipped.append((path, reason))


def _is_git_name(name: str) -> bool:
    return name.lower() == ".git"


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _copy_file(ctx: _Copy, src_fd: int, dest_fd: int, name: str, path: str, seen: os.stat_result) -> None:
    try:
        fd = os.open(name, _FILE_FLAGS, dir_fd=src_fd)
    except OSError as exc:
        ctx.skip(path, f"could not be opened ({exc.strerror})")
        return
    try:
        info = os.fstat(fd)  # the mode and the link count come from the open file, never from the name
        if (info.st_dev, info.st_ino) != (seen.st_dev, seen.st_ino) or not stat.S_ISREG(info.st_mode):
            ctx.skip(path, "changed while it was copied")
            return
        if info.st_nlink != 1:
            ctx.skip(path, f"hard link ({info.st_nlink} links)")
            return
        if info.st_size > ctx.max_file:
            ctx.skip(path, f"over the size cap ({info.st_size} > {ctx.max_file} bytes)")
            return
        perm = 0o755 if info.st_mode & 0o100 else 0o644
        out = os.open(name, _NEW_FLAGS, perm, dir_fd=dest_fd)
        grew = False
        try:
            os.fchmod(out, perm)
            copied = 0
            while True:
                chunk = os.read(fd, MIB)
                if not chunk:
                    break
                copied += len(chunk)
                ctx.total += len(chunk)
                if copied > ctx.max_file:  # a survivor may keep appending: stop at cap + 1 and refuse
                    grew = True
                    break
                if ctx.total > ctx.max_total:
                    raise CopyError(f"more than {ctx.max_total} bytes of files")
                ctx.tick()
                _write_all(out, chunk)
        finally:
            os.close(out)
        if grew:
            os.unlink(name, dir_fd=dest_fd)
            ctx.skip(path, f"grew over the size cap ({ctx.max_file} bytes) while it was copied")
    finally:
        os.close(fd)


def _copy_dir(ctx: _Copy, src_fd: int, dest_fd: int, rel: str, depth: int) -> None:
    if depth > COPY_MAX_DEPTH:
        raise CopyError(f"directories nested deeper than {COPY_MAX_DEPTH} levels at {_printable(rel)}")
    names = []
    with os.scandir(src_fd) as listing:  # names only: DirEntry.is_dir() and friends follow links
        for entry in listing:
            names.append(entry.name)
            if ctx.entries + len(names) > ctx.max_entries:
                raise CopyError(f"more than {ctx.max_entries} entries")
            ctx.tick()
    for name in sorted(names):
        path = rel + name
        if _is_git_name(name):
            ctx.git_entries += 1
            continue
        ctx.entries += 1
        try:
            seen = os.stat(name, dir_fd=src_fd, follow_symlinks=False)
        except OSError:
            ctx.skip(path, "gone while it was copied")
            continue
        if stat.S_ISLNK(seen.st_mode):
            try:
                target = os.readlink(name, dir_fd=src_fd)
            except OSError:
                ctx.skip(path, "changed while it was copied")
                continue
            os.symlink(target, name, dir_fd=dest_fd)
        elif stat.S_ISDIR(seen.st_mode):
            try:
                child = os.open(name, _DIR_FLAGS, dir_fd=src_fd)
            except OSError as exc:
                ctx.skip(path, f"directory could not be opened ({exc.strerror})")
                continue
            try:
                info = os.fstat(child)
                if (info.st_dev, info.st_ino) != (seen.st_dev, seen.st_ino):
                    ctx.skip(path, "changed while it was copied")
                    continue
                os.mkdir(name, 0o700, dir_fd=dest_fd)
                child_dest = os.open(name, _DIR_FLAGS, dir_fd=dest_fd)
                try:
                    _copy_dir(ctx, child, child_dest, path + "/", depth + 1)
                finally:
                    os.close(child_dest)
            finally:
                os.close(child)
        elif stat.S_ISREG(seen.st_mode):
            _copy_file(ctx, src_fd, dest_fd, name, path, seen)
        else:
            ctx.skip(path, "not a regular file, directory or link")


def copy_clone(src: Path, dest: Path, *, max_file: int, max_total: int, max_entries: int,
               timeout: float = COPY_TIMEOUT_SEC) -> _Copy:
    """Copy the clone at src into the new directory dest (mode 0700): regular files with one link and under max_file,
    directories, and links as links. Entries named .git, in any case, at any level, are left out. Everything else is
    left out and listed in the result's `skipped`. Raises CopyError past a cap, a depth or time limit (dest is then
    partial), OSError when a write fails."""
    ctx = _Copy(max_file, max_total, max_entries, time.monotonic() + timeout)
    src_fd = os.open(src, _DIR_FLAGS)  # the one open by name: src sits in a directory only the orchestrator writes
    try:
        os.mkdir(dest, 0o700)
        dest_fd = os.open(dest, _DIR_FLAGS)
        try:
            _copy_dir(ctx, src_fd, dest_fd, "", 0)
        finally:
            os.close(dest_fd)
    finally:
        os.close(src_fd)
    return ctx


def tree_entries(repo: Path, treeish: str) -> dict[str, tuple[str, str, int]]:
    """{path: (mode, oid, size)} for every blob, link and gitlink under treeish, read from repo's objects."""
    out = wgit(repo, "ls-tree", "-r", "-l", "-z", treeish, text=False).stdout
    entries = {}
    for record in out.split(b"\0"):
        if record:
            meta, _, path = record.partition(b"\t")
            mode, _kind, oid, size = meta.split(None, 3)
            entries[os.fsdecode(path)] = (mode.decode(), oid.decode(), 0 if size == b"-" else int(size))
    return entries


def _link_problem(path: str, links: dict[str, str]) -> str | None:
    """Why the symlink `path` of a snapshot tree is refused, or None. The target is resolved inside the tree itself,
    through the tree's own links (depth LINK_HOPS_MAX): absolute, leaving the tree, or passing .git is refused."""
    def split(target: str) -> list[str]:
        return [part for part in target.split("/") if part not in ("", ".")]

    hops, here, todo = 0, path.split("/")[:-1], None
    if links[path].startswith("/"):
        return "its target is absolute"
    todo = split(links[path])[::-1]
    # a component of the target can itself be a link of the tree: it is replaced by its own target
    while todo:
        part = todo.pop()
        if part == "..":
            if not here:
                return "its target leaves the tree"
            here.pop()
            continue
        if part.lower().rstrip(". ") in (".git", "git~1"):
            return "its target passes a .git component"
        here.append(part)
        joined = "/".join(here)
        if joined in links:
            hops += 1
            if hops > LINK_HOPS_MAX:
                return f"more than {LINK_HOPS_MAX} links in a chain"
            if links[joined].startswith("/"):
                return f"it goes through {_printable(joined)}, whose target is absolute"
            here.pop()
            todo.extend(split(links[joined])[::-1])
    return None


def snapshot_problem(repo: Path, tree: str, snap_base: str, old: dict | None = None) -> str | None:
    """Why the tree must not be taken, or None: a gitlink (an embedded repo) that snap_base does not have, or a new or
    changed symlink that is absolute, leaves the tree or reaches .git (T9). `old` is tree_entries(snap_base) if known."""
    new = tree_entries(repo, tree)
    old = tree_entries(repo, snap_base) if old is None else old
    for path, (mode, oid, _) in sorted(new.items()):
        if mode == "160000" and old.get(path, (None, None))[:2] != (mode, oid):
            return f"{_printable(path)} is an embedded repository (gitlink {oid})"
    links = {path: entry for path, entry in new.items() if entry[0] == "120000"}
    if not links:
        return None
    oids = sorted({entry[1] for entry in links.values()})
    batch = wgit(repo, "cat-file", "--batch", input="".join(f"{oid}\n" for oid in oids).encode(), text=False).stdout
    targets, offset = {}, 0
    for oid in oids:
        header_end = batch.index(b"\n", offset)
        size = int(batch[offset:header_end].split()[2])
        targets[oid] = os.fsdecode(batch[header_end + 1:header_end + 1 + size])
        offset = header_end + 1 + size + 1
    resolved = {path: targets[entry[1]] for path, entry in links.items()}
    for path in sorted(links):
        if old.get(path, (None, None))[:2] != links[path][:2]:
            why = _link_problem(path, resolved)
            if why:
                return f"{_printable(path)} is a symlink to {resolved[path]!r}: {why}"
    return None


def _roots_of(path: bytes, roots: set[bytes]) -> list[bytes]:
    """The members of `roots` that are `path` or a directory above it."""
    found = []
    while True:
        if path in roots:
            found.append(path)
        path, slash, _ = path.rpartition(b"/")
        if not slash:
            return found


def snapshot_tree(repo: Path, copy: Path, snap_base: str, base: dict, index: Path,
                  skipped: list) -> tuple[str, list[str], str | None]:
    """(tree id, ignored paths, why they could not be listed) built from the private copy: `base` is
    tree_entries(repo, snap_base), the index starts at
    snap_base, `add -A` records the copy's changes and deletions, `write-tree`. The copy is the work tree, the repo's
    .git only supplies objects. .venture-staged/ is taken whole whatever the ignore rules say.

    The run's own notes (.venture/) and every path in `skipped` (not copied) are not taken: they are not excluded by a
    pathspec (`add` fails on an exclude pathspec that names a path an ignore rule covers), `add` just sees them as
    deleted, and afterwards each is put back to snap_base's version, or removed from the index when snap_base has
    nothing there. `ignored`: the untracked paths the ignore rules (the copy's .gitignore, the repo's info/exclude, the
    operator's global file) kept out of the tree; when `git ls-files` fails it is [] and the third item says why
    (else None). Raises RunnerError when .venture/ cannot be removed from the copy or a Git step fails."""
    git_dir = Path(wgit(repo, "rev-parse", "--absolute-git-dir").stdout.strip())
    index.unlink(missing_ok=True)
    try:
        where = dict(git_dir=git_dir, work_tree=copy, index=index, timeout=SNAPSHOT_GIT_TIMEOUT_SEC)
        wgit(repo, "read-tree", snap_base, **where)
        notes = copy / METADATA_DIR
        try:
            if notes.is_dir() and not notes.is_symlink():
                _rmtree(notes)
            else:
                notes.unlink(missing_ok=True)
        except OSError as exc:
            raise RunnerError(f"{METADATA_DIR} could not be removed from the copy: {exc}") from None
        if os.path.lexists(notes):
            raise RunnerError(f"{METADATA_DIR} could not be removed from the copy")
        wgit(repo, "add", "-A", "--", ".", **where)
        if os.path.lexists(copy / STAGING_DIR):  # a pathspec that matches nothing makes `add` fail
            wgit(repo, "add", "-A", "-f", "--pathspec-from-file=-", "--pathspec-file-nul",
                 input=os.fsencode(f":(literal){STAGING_DIR}") + b"\0", **where)
        # Put snap_base's version back: the copy lacks these paths, so `add` staged their deletion.
        restore = list(dict.fromkeys(os.fsencode(path) for path in (METADATA_DIR, *(p for p, _ in skipped))))
        roots, hit, kept = set(restore), set(), []
        for path, (mode, oid, _size) in base.items():  # snap_base's entries, read once by the caller
            raw = os.fsencode(path)
            found = _roots_of(raw, roots)
            if found:
                kept.append(f"{mode} {oid}\t".encode() + raw)
                hit.update(found)
        if kept:
            wgit(repo, "update-index", "-z", "--index-info", input=b"".join(r + b"\0" for r in kept), **where)
        gone = [path for path in restore if path not in hit]  # nothing in snap_base: it must not be in the tree
        if gone:
            wgit(repo, "update-index", "--force-remove", "-z", "--stdin",
                 input=b"".join(path + b"\0" for path in gone), **where)
        tree = wgit(repo, "write-tree", **where).stdout.strip()
        try:
            listed = wgit(repo, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory",
                          text=False, check=False, **where)
        except RunnerError as exc:  # a timeout: the tree is written, so it costs only the list
            return tree, [], str(exc)[:200]
        if listed.returncode != 0:
            detail = listed.stderr.decode("utf-8", "replace").strip()[:200]
            return tree, [], f"git ls-files exited {listed.returncode}: {detail}"
        # backslashreplace: a name that is not UTF-8 must not make snapshot.json unwritable (a lone surrogate is not)
        return tree, [path.decode("utf-8", "backslashreplace") for path in listed.stdout.split(b"\0") if path], None
    finally:
        index.unlink(missing_ok=True)


def _printable(path: str) -> str:
    """A path as text that json writes with ensure_ascii=False: the bytes of the name (a lone surrogate comes from a
    name that is not UTF-8), invalid UTF-8 as backslash escapes."""
    try:
        raw = os.fsencode(path)
    except UnicodeEncodeError:  # a surrogate that is not an undecodable byte (U+D800): no bytes to go back to
        raw = path.encode("utf-8", "backslashreplace")
    return raw.decode("utf-8", "backslashreplace")


def snapshot_clone(repo: Path, clone: Path, snap_base: str, log_dir: Path, *,
                   max_file_mib: int | None = None) -> Snapshot:
    """The clone's files as a tree in repo's object store, taken through a private copy in log_dir/snap (removed
    again). Raises TakeError: a failed copy or `add` keeps the copy (files, never .git) for a human, a refused tree
    keeps only its id. The tree is built against snap_base, so a path that was not copied is not a deletion."""
    repo, clone, log_dir = Path(repo), Path(clone), Path(log_dir).resolve()
    log_dir.mkdir(parents=True, exist_ok=True)
    copy = log_dir / "snap"
    _rmtree(copy)
    base = tree_entries(repo, snap_base)
    biggest = max((size for _, _, size in base.values()), default=0)
    ctx_args = dict(
        max_file=max_file_mib * MIB if max_file_mib else max(COPY_FILE_MIN_CAP, biggest),
        max_total=sum(size for _, _, size in base.values()) + COPY_TOTAL_EXTRA,
        max_entries=len(base) + COPY_ENTRIES_EXTRA)
    try:
        ctx = copy_clone(clone, copy, **ctx_args)
    except (RunnerError, OSError) as exc:
        raise TakeError(f"copying the clone failed: {exc}; the files copied so far are in {copy}", kept=copy) from None
    problem = repo_config_problem(repo)
    if problem:  # after the copy, so the worker's files are kept for a human; before any `add`
        raise TakeError(f"the snapshot was not made: {problem}; the files are in {copy}", kept=copy)
    # In the note a name is made printable like `ignored`: a lone surrogate (a name that is not UTF-8) cannot be written
    note = {"skipped": [[_printable(path), reason] for path, reason in ctx.skipped],
            "git_entries_left_out": ctx.git_entries, "entries": ctx.entries, "bytes": ctx.total}
    try:
        tree, ignored, ignored_error = snapshot_tree(repo, copy, snap_base, base,
                                                    log_dir / "snap.index", ctx.skipped)
    except RunnerError as exc:
        (log_dir / "snapshot.json").write_text(json.dumps(note, indent=2) + "\n", encoding="utf-8")
        raise TakeError(f"the snapshot failed: {exc}; the files are in {copy}", kept=copy) from None
    note["tree"] = tree
    ignored_shown = ignored[:SNAPSHOT_IGNORED_MAX]
    if ignored_error:
        note["ignored_error"] = ignored_error
    else:
        note["ignored"], note["ignored_total"] = ignored_shown, len(ignored)
    (log_dir / "snapshot.json").write_text(json.dumps(note, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        problem = snapshot_problem(repo, tree, snap_base, base)
        if problem:
            raise TakeError(f"the snapshot was refused: {problem}; its tree is {tree}", tree=tree)
        try:
            staged = save_staged(copy, log_dir)
        except OSError:  # a failed copy of the staged notes must not cost the work
            staged = None
    finally:
        _rmtree(copy)
    return Snapshot(tree, ctx.skipped, staged, ignored_shown, len(ignored), ignored_error)


def intake_problem(intake: Path) -> str | None:
    """Why a fix may not reuse this intake: it holds changes (they would be mixed with the fix's)."""
    pending = wgit(intake, "status", "--porcelain", "--untracked-files=all").stdout.strip()
    return f"the intake {intake} is not clean:\n{pending[:500]}" if pending else None


def install_intake(repo: Path, intake: Path, branch: str, tree: str, *, existing: bool = False) -> None:
    """Make the worker's files the intake's uncommitted changes against the branch head: a linked worktree of the
    branch (made here unless it exists), then `read-tree -u --reset <tree>` and a mixed reset. Git's checkout writes
    every file and refuses to write through a link."""
    if not existing:
        head = _git(repo, "rev-parse", f"refs/heads/{branch}").stdout.strip()
        wgit(repo, "worktree", "add", "-B", branch, str(intake), head)
    wgit(intake, "read-tree", "-u", "--reset", tree)
    wgit(intake, "reset", "-q")


def rebase_unfinished(clone: Path) -> bool:
    """A hint only (lstat, no Git, and the worker controls the files): the clone still holds an unfinished rebase."""
    return any(os.path.lexists(Path(clone) / ".git" / name) for name in ("rebase-merge", "rebase-apply", "MERGE_HEAD"))


def run_task(
    repo: Path,
    ref: str,
    title: str,
    spec: str,
    *,
    log_root: Path,
    timeout_min: int,
    max_turns: int,
    worktree_root: Path | None = None,
    claude: str = "claude",
    allowed_tools: list[str] | None = None,
    now: datetime | None = None,
    model: str = DEFAULT_MODELS["worker_model"],
    effort: str = DEFAULT_WORKER_EFFORT,
    read_paths=(),
    base_branch: str = "main",
) -> RunResult:
    """Run one task end to end: a clone, `claude -p` in it, the clone's files taken into an intake worktree (what
    `venture worker-run` does), then the patch and staged files saved and the clone and intake removed. A worker's own
    commits are not taken, only its files, so its work comes back as `uncommitted`. Raises RunnerError for setup
    failures (git, existing branch) and for work that could not be taken (the message names the kept directory);
    anything that goes wrong with the agent itself comes back as an INCOMPLETE result.
    """
    from orchestrator import lead  # call time: lead imports this module
    repo = Path(repo).expanduser().resolve()
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    log_dir = Path(log_root).expanduser() / ref / stamp
    branch, clone, base, snap_base = prepare_worktree(repo, ref, title, worktree_root=worktree_root, stamp=stamp,
                                                      base_branch=base_branch)
    intake = clone.with_name(f"{clone.name}-intake")
    lead.register_clone(clone, repo, branch, ref)
    kept = None
    try:
        result = run_claude(clone, title, spec, log_dir, timeout_min=timeout_min, max_turns=max_turns,
                            claude=claude, allowed_tools=allowed_tools, model=model, effort=effort,
                            read_paths=read_paths)
        try:
            snapshot = snapshot_clone(repo, clone, snap_base, log_dir)
        except TakeError as exc:
            kept = exc.kept
            raise
        install_intake(repo, intake, branch, snapshot.tree)
        has_commits = branch_has_commits(intake, base)
        uncommitted = save_uncommitted(intake, log_dir)
        save_staged(intake, log_dir)
    finally:
        lead.release_clone(clone, kept=kept)
        remove_worktree(repo, intake)

    run = RunResult(has_commits=has_commits, uncommitted=uncommitted, branch=branch, log_dir=str(log_dir), **result)
    (log_dir / "run.json").write_text(json.dumps(asdict(run), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return run


def final_result_event(path: Path) -> dict | None:
    """The last `result` event of a saved stream-json log; None if the run never got that far."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            return event
    return None


def _denial_counts(data: dict) -> dict:
    """tool name -> count over the result event's `permission_denials`; the entries' inputs are never kept."""
    denials = data.get("permission_denials")
    counts: dict[str, int] = {}
    for entry in denials if isinstance(denials, list) else []:
        name = entry.get("tool_name") if isinstance(entry, dict) else None
        if isinstance(name, str) and name:
            name = report.safe_tool_name(name)  # worker output: a short key of plain characters
            counts[name] = counts.get(name, 0) + 1
    return counts


def _collect(log_dir: Path, timed_out: bool, exit_code: int | None = 0) -> dict:
    """Status and stats from the saved stream; a usage-limit refusal is RATE_LIMITED."""
    info = {"status": "INCOMPLETE", "question": None, "cost_usd": None, "num_turns": None,
            "session_id": None, "is_error": None, "result_line": None, "resets_at": None, "denials": {}}
    data = final_result_event(log_dir / STREAM_LOG)
    if isinstance(data, dict):
        info.update(cost_usd=data.get("total_cost_usd"), num_turns=data.get("num_turns"),
                    session_id=data.get("session_id"), is_error=data.get("is_error"),
                    denials=_denial_counts(data))
        text = data.get("result") if isinstance(data.get("result"), str) else ""
        status, question = parse_dev_result(text)
        if status:
            info["result_line"] = f"DEV_RESULT: {status}"
            # An errored run (e.g. max turns) cannot be trusted to have finished.
            if not timed_out and not data.get("is_error"):
                info.update(status=status, question=question)
    failure = ""
    if not isinstance(data, dict) and exit_code and not timed_out:
        failure = (log_dir / "stderr.txt").read_text(encoding="utf-8", errors="replace")
    message = None if timed_out else limit_message(data if isinstance(data, dict) else None, failure)
    if message:
        info.update(status=LIMIT_STATUS, resets_at=parse_limit_reset(message))
    return info
