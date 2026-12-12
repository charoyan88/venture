"""Config loading (TOML via tomllib). Every key is optional; missing keys take defaults."""

import re
import shlex
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from orchestrator import instance

BASH_RULE_RE = re.compile(r"^Bash\(.+\)$")

DEFAULT_LIMITS = {
    "max_parallel": 2,  # every worker spends the subscription limit: raise only on runs.csv data
    "task_timeout_min": 45,
    "max_turns": 60,
    "max_runs_per_day": 20,
    "lead_context_limit": 250_000,
    "idle_board_check_min": 60,
}
DEFAULT_MODELS = {"worker_model": "sonnet", "review_model": "opus"}
DEFAULT_WORKER_EFFORT = "high"  # `claude --effort` of a worker: user settings no longer apply, so it is set here
DEFAULT_PLANNER_EFFORT = "xhigh"  # the one role that gets xhigh: it designs the project (goal -> tasks)
WORKER_VIEWS = ("chat", "stream")  # chat: a Claude Code session in the worker tab; stream: `claude -p` lines
DEFAULT_WORKER_VIEW = "stream"  # chat stays opt-in until a supervised live run has passed
DEFAULT_BOARD_BACKEND = "files"
DEFAULT_BASE_BRANCH = "main"
BASE_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*\Z")  # it goes into refs and `git push <sha>:refs/heads/<it>`


class ConfigError(Exception):
    pass


def _refusable_ref(branch: str) -> bool:
    """What `git check-ref-format --branch` refuses that BASE_BRANCH_RE lets through: HEAD, an empty component (`a//b`,
    a trailing `/`), a component that starts with `.` or ends with `.lock`, a trailing `.`. No subprocess."""
    parts = branch.split("/")
    return (branch == "HEAD" or not all(parts) or branch.endswith(".")
            or any(part.startswith(".") or part.endswith(".lock") for part in parts))


@dataclass
class Limits:
    max_parallel: int = DEFAULT_LIMITS["max_parallel"]
    task_timeout_min: int = DEFAULT_LIMITS["task_timeout_min"]
    max_turns: int = DEFAULT_LIMITS["max_turns"]
    max_runs_per_day: int = DEFAULT_LIMITS["max_runs_per_day"]
    lead_context_limit: int = DEFAULT_LIMITS["lead_context_limit"]
    idle_board_check_min: int = DEFAULT_LIMITS["idle_board_check_min"]
    worker_model: str = DEFAULT_MODELS["worker_model"]
    review_model: str = DEFAULT_MODELS["review_model"]
    worker_effort: str = DEFAULT_WORKER_EFFORT
    planner_effort: str = DEFAULT_PLANNER_EFFORT
    worker_view: str = DEFAULT_WORKER_VIEW


OUTSIDE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")  # a worker asks for one by name: it goes into a prompt
OUTSIDE_TIMEOUT_MIN = 30


@dataclass
class OutsideCommand:
    """A fixed command the lead may run for a worker, with the orchestrator's own access (Docker, localhost).
    runs_repo_files: it executes the repo's files, so it runs only after review GO, in a fresh clone of the branch."""
    argv: list[str]
    runs_repo_files: bool = True
    timeout_min: int = OUTSIDE_TIMEOUT_MIN


@dataclass
class Automerge:
    enabled: bool = False
    sensitive: list[str] = field(default_factory=list)
    tests: dict[str, list[list[str]]] = field(default_factory=dict)  # [repos] name -> argv per command
    github_mcp: list[str] = field(default_factory=list)  # [repos] names whose merge step goes through the GitHub MCP


@dataclass
class Config:
    repos: dict[str, Path] = field(default_factory=dict)
    limits: Limits = field(default_factory=Limits)
    log_dir: Path = field(default_factory=instance.log_dir)
    projects_root: Path | None = None  # [paths] projects_root: where `venture repo add` clones; None = the directory above the checkout
    source: Path | None = None
    repos_tools: dict[str, list[str]] = field(default_factory=dict)
    repos_read: dict[str, list[str]] = field(default_factory=dict)
    repos_max_file_mib: dict[str, int] = field(default_factory=dict)
    repos_sandbox_tests: dict[str, bool] = field(default_factory=dict)
    repos_base_branch: dict[str, str] = field(default_factory=dict)
    outside: dict[str, dict[str, OutsideCommand]] = field(default_factory=dict)  # [outside."repo".name]
    automerge: Automerge = field(default_factory=Automerge)
    update_auto: bool = False  # [update] auto: the lead wrapper runs `venture update --auto` (off by default)

    def _repo_name(self, repo: Path) -> str | None:
        repo = Path(repo).expanduser().resolve()
        return next((name for name, path in self.repos.items() if path.resolve() == repo), None)

    def base_branch(self, repo: Path) -> str:
        """[repos_base_branch] of a checkout: the branch its task branches start from, its PRs go into and
        `venture merge` merges into. "main" for an unmapped checkout and when the repo has no entry."""
        return self.repos_base_branch.get(self._repo_name(repo), DEFAULT_BASE_BRANCH)

    def sandbox_tests(self, repo: Path) -> bool:
        """[repos_sandbox_tests] of a checkout: False when its tests cannot run in the sandbox (Docker, localhost)."""
        return self.repos_sandbox_tests.get(self._repo_name(repo), True)

    def outside_commands(self, repo: Path) -> dict[str, OutsideCommand]:
        """[outside] commands of a checkout, found by its path; {} for an unmapped one."""
        return self.outside.get(self._repo_name(repo), {})

    def max_file_mib(self, repo: Path) -> int | None:
        """[repos_max_file_mib] of a checkout, found by its path: the largest file a worker's run may bring back from
        its clone. None (the default): the larger of 20 MiB and the biggest file the branch already has."""
        repo = Path(repo).expanduser().resolve()
        for name, path in self.repos.items():
            if path.resolve() == repo:
                return self.repos_max_file_mib.get(name)
        return None

    def extra_tools(self, repo: Path) -> list[str]:
        """[repos_tools] rules of a checkout, found by its path; [] for an unmapped one."""
        repo = Path(repo).expanduser().resolve()
        for name, path in self.repos.items():
            if path.resolve() == repo:
                return self.repos_tools.get(name, [])
        return []

    def extra_read(self, repo: Path) -> list[str]:
        """[repos_read] paths of a checkout, found by its path: what its workers' commands may read besides
        the worktree and the system paths (a toolchain under $HOME or /opt). [] for an unmapped one."""
        repo = Path(repo).expanduser().resolve()
        for name, path in self.repos.items():
            if path.resolve() == repo:
                return self.repos_read.get(name, [])
        return []

    def merge_tests(self, repo: Path) -> list[list[str]]:
        """[automerge.tests] commands of a checkout, found by its path; [] for an unmapped one."""
        repo = Path(repo).expanduser().resolve()
        for name, path in self.repos.items():
            if path.resolve() == repo:
                return self.automerge.tests.get(name, [])
        return []

    def merge_via_mcp(self, repo: Path) -> bool:
        """[automerge] github_mcp: the checkout's repo has no gh access, so `venture merge` reads CI and merges through
        the GitHub MCP. False for an unmapped one."""
        return self._repo_name(repo) in self.automerge.github_mcp


def config_path() -> Path:
    return instance.config_path()


def _table(data: dict, name: str) -> dict:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{name}] must be a table")
    return value


def _read_path(name: str, path: str) -> str:
    """An absolute path from [repos_read]; never the disk root, $HOME or a parent of it (that is no confinement)."""
    resolved = Path(path).expanduser()
    if not resolved.is_absolute():
        raise ConfigError(f"repos_read.{name!r}: {path!r} must be an absolute path")
    home = Path.home()
    if resolved == home or resolved in home.parents:
        raise ConfigError(f"repos_read.{name!r}: {path!r} is the home directory or a parent of it")
    return str(resolved)


def _argv(name: str, command) -> list[str]:
    try:
        argv = shlex.split(command) if isinstance(command, str) else []
    except ValueError as exc:
        raise ConfigError(f"automerge.tests.{name!r}: {command!r}: {exc}") from None
    if not argv:
        raise ConfigError(f"automerge.tests.{name!r}: {command!r} must be a non-empty command string")
    return argv


def _outside(repo: str, name: str, entry) -> OutsideCommand:
    where = f"outside.{repo!r}.{name!r}"
    if not OUTSIDE_NAME_RE.match(name):
        raise ConfigError(f"{where}: the name must be lowercase letters, digits, - and _ (at most 40 characters)")
    if not isinstance(entry, dict):
        raise ConfigError(f"{where} must be a table with `command`")
    unknown = set(entry) - {"command", "runs_repo_files", "timeout_min"}
    if unknown:
        raise ConfigError(f"unknown keys in {where}: {', '.join(sorted(unknown))}")
    try:
        argv = shlex.split(entry["command"]) if isinstance(entry.get("command"), str) else []
    except ValueError as exc:
        raise ConfigError(f"{where}.command: {exc}") from None
    if not argv:
        raise ConfigError(f"{where}.command must be a non-empty command string")
    runs_repo_files = entry.get("runs_repo_files", True)  # the safe reading: it waits for a GO unless told it does not
    if not isinstance(runs_repo_files, bool):
        raise ConfigError(f"{where}.runs_repo_files must be true or false")
    timeout_min = entry.get("timeout_min", OUTSIDE_TIMEOUT_MIN)
    if isinstance(timeout_min, bool) or not isinstance(timeout_min, int) or timeout_min < 1:
        raise ConfigError(f"{where}.timeout_min must be a positive integer")
    return OutsideCommand(argv, runs_repo_files, timeout_min)


def _automerge(data: dict, repos: dict[str, Path]) -> Automerge:
    raw = _table(data, "automerge")
    unknown = set(raw) - {"enabled", "sensitive", "tests", "github_mcp"}
    if unknown:
        raise ConfigError(f"unknown keys in [automerge]: {', '.join(sorted(unknown))}")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError("automerge.enabled must be true or false")
    sensitive = raw.get("sensitive", [])
    if not isinstance(sensitive, list) or not all(isinstance(pattern, str) for pattern in sensitive):
        raise ConfigError("automerge.sensitive must be a list of strings")
    raw_tests = raw.get("tests", {})
    if not isinstance(raw_tests, dict):
        raise ConfigError("[automerge.tests] must be a table")
    tests = {}
    for name, commands in raw_tests.items():
        if name not in repos:
            raise ConfigError(f"automerge.tests.{name!r}: no such repo in [repos]")
        if not isinstance(commands, list):
            raise ConfigError(f"automerge.tests.{name!r} must be a list of command strings")
        tests[name] = [_argv(name, command) for command in commands]
    github_mcp = raw.get("github_mcp", [])
    if not isinstance(github_mcp, list) or not all(isinstance(name, str) for name in github_mcp):
        raise ConfigError("automerge.github_mcp must be a list of strings")
    for name in github_mcp:
        if name not in repos:
            raise ConfigError(f"automerge.github_mcp: {name!r}: no such repo in [repos]")
    return Automerge(enabled=enabled, sensitive=sensitive, tests=tests, github_mcp=github_mcp)


def _check_board(data: dict) -> None:
    """[board] backend is "files" or absent: the Markdown files are the only board."""
    raw = _table(data, "board")
    unknown = set(raw) - {"backend"}
    if unknown:
        raise ConfigError(f"unknown keys in [board]: {', '.join(sorted(unknown))}")
    backend = raw.get("backend", DEFAULT_BOARD_BACKEND)
    if backend == "notion":
        raise ConfigError('[board] backend = "notion": Notion support was removed; use backend = "files" '
                          '(or drop the key)')
    if backend != DEFAULT_BOARD_BACKEND:
        raise ConfigError(f'board.backend must be "{DEFAULT_BOARD_BACKEND}"')


def _update_auto(data: dict) -> bool:
    raw = _table(data, "update")
    unknown = set(raw) - {"auto"}
    if unknown:
        raise ConfigError(f"unknown keys in [update]: {', '.join(sorted(unknown))}")
    auto = raw.get("auto", False)
    if not isinstance(auto, bool):
        raise ConfigError("update.auto must be true or false")
    return auto


def from_dict(data: dict, source: Path | None = None) -> Config:
    if "notion" in data:
        raise ConfigError("the [notion] section: Notion support was removed; delete the [notion] section")

    repos = {}
    for name, path in _table(data, "repos").items():
        if not isinstance(path, str) or not path:
            raise ConfigError(f"repos.{name!r} must be a non-empty path string")
        repos[name] = Path(path).expanduser()

    repos_tools = {}
    for name, rules in _table(data, "repos_tools").items():
        if name not in repos:
            raise ConfigError(f"repos_tools.{name!r}: no such repo in [repos]")
        if not isinstance(rules, list) or not all(isinstance(r, str) and BASH_RULE_RE.match(r) for r in rules):
            raise ConfigError(f"repos_tools.{name!r} must be a list of Bash(...) rules")
        repos_tools[name] = rules

    repos_read = {}
    for name, paths in _table(data, "repos_read").items():
        if name not in repos:
            raise ConfigError(f"repos_read.{name!r}: no such repo in [repos]")
        if not isinstance(paths, list) or not all(isinstance(p, str) and p for p in paths):
            raise ConfigError(f"repos_read.{name!r} must be a list of path strings")
        repos_read[name] = [_read_path(name, path) for path in paths]

    repos_max_file_mib = {}
    for name, mib in _table(data, "repos_max_file_mib").items():
        if name not in repos:
            raise ConfigError(f"repos_max_file_mib.{name!r}: no such repo in [repos]")
        if isinstance(mib, bool) or not isinstance(mib, int) or mib < 1:
            raise ConfigError(f"repos_max_file_mib.{name!r} must be a positive integer (MiB)")
        repos_max_file_mib[name] = mib

    repos_sandbox_tests = {}
    for name, flag in _table(data, "repos_sandbox_tests").items():
        if name not in repos:
            raise ConfigError(f"repos_sandbox_tests.{name!r}: no such repo in [repos]")
        if not isinstance(flag, bool):
            raise ConfigError(f"repos_sandbox_tests.{name!r} must be true or false")
        repos_sandbox_tests[name] = flag

    repos_base_branch = {}
    for name, branch in _table(data, "repos_base_branch").items():
        if name not in repos:
            raise ConfigError(f"repos_base_branch.{name!r}: no such repo in [repos]")
        if (not isinstance(branch, str) or not BASE_BRANCH_RE.match(branch) or ".." in branch
                or _refusable_ref(branch) or branch.startswith("task/")):
            raise ConfigError(f"repos_base_branch.{name!r} must be a branch name (letters, digits, . _ - /), "
                              f"without `..`, `//`, a trailing `/` or `.`, a component starting with `.` or ending "
                              f"in `.lock`, not `HEAD`, and not under task/")
        repos_base_branch[name] = branch

    outside = {}
    for name, commands in _table(data, "outside").items():
        if name not in repos:
            raise ConfigError(f"outside.{name!r}: no such repo in [repos]")
        if not isinstance(commands, dict):
            raise ConfigError(f"outside.{name!r} must be a table of named commands")
        outside[name] = {command: _outside(name, command, entry) for command, entry in commands.items()}

    raw_limits = _table(data, "limits")
    unknown = set(raw_limits) - set(DEFAULT_LIMITS) - set(DEFAULT_MODELS) - {"worker_view", "worker_effort", "planner_effort"}
    if unknown:
        raise ConfigError(f"unknown keys in [limits]: {', '.join(sorted(unknown))}")
    limits = {}
    for key, default in DEFAULT_LIMITS.items():
        value = raw_limits.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ConfigError(f"limits.{key} must be a positive integer")
        limits[key] = value
    for key, default in DEFAULT_MODELS.items():
        value = raw_limits.get(key, default)
        if not isinstance(value, str) or not value:
            raise ConfigError(f"limits.{key} must be a non-empty string")
        limits[key] = value
    for key, default in (("worker_effort", DEFAULT_WORKER_EFFORT), ("planner_effort", DEFAULT_PLANNER_EFFORT)):
        limits[key] = raw_limits.get(key, default)
        if not isinstance(limits[key], str) or not limits[key]:
            raise ConfigError(f"limits.{key} must be a non-empty string")
    limits["worker_view"] = raw_limits.get("worker_view", DEFAULT_WORKER_VIEW)
    if limits["worker_view"] not in WORKER_VIEWS:
        raise ConfigError(f"limits.worker_view must be one of: {', '.join(WORKER_VIEWS)}")

    raw_paths = _table(data, "paths")
    unknown = set(raw_paths) - {"log_dir", "projects_root"}
    if unknown:
        raise ConfigError(f"unknown keys in [paths]: {', '.join(sorted(unknown))}")
    projects_root = raw_paths.get("projects_root", "")
    if not isinstance(projects_root, str):
        raise ConfigError("paths.projects_root must be a string")
    if projects_root:
        try:
            projects_root = Path(projects_root).expanduser()
        except RuntimeError as exc:  # `~user` of a user that does not exist
            raise ConfigError(f"paths.projects_root: {projects_root!r}: {exc}") from None
        if not projects_root.is_absolute():
            raise ConfigError(f"paths.projects_root: {str(projects_root)!r} must be an absolute path")
    else:
        projects_root = None
    log_dir = raw_paths.get("log_dir")
    if log_dir is None:
        log_dir = instance.log_dir()
    elif not isinstance(log_dir, str) or not log_dir:
        raise ConfigError("paths.log_dir must be a non-empty path string")

    automerge = _automerge(data, repos)
    for name in automerge.github_mcp:  # nothing automatic merges into a repo's main: only its human does
        if repos_base_branch.get(name, DEFAULT_BASE_BRANCH) == "main":
            raise ConfigError(f"automerge.github_mcp: {name!r} has base branch main: the MCP merge needs an "
                              f"integration branch ([repos_base_branch].{name!r}), because only the operator "
                              f"merges into main")
    for name, branch in repos_base_branch.items():  # `venture update` follows origin/main: the own repo stays on it
        if branch != DEFAULT_BASE_BRANCH:
            from orchestrator import runner  # call time: runner imports this module
            if runner.is_orchestrator_repo(repos[name]):
                raise ConfigError(f"repos_base_branch.{name!r}: the orchestrator's own repo must use base main, "
                                  f"not {branch}")

    _check_board(data)

    return Config(
        repos=repos,
        limits=Limits(**limits),
        log_dir=Path(log_dir).expanduser(),
        projects_root=projects_root,
        source=source,
        repos_tools=repos_tools,
        repos_read=repos_read,
        repos_max_file_mib=repos_max_file_mib,
        repos_sandbox_tests=repos_sandbox_tests,
        repos_base_branch=repos_base_branch,
        outside=outside,
        automerge=automerge,
        update_auto=_update_auto(data),
    )


def load_config(path: Path | None = None) -> Config:
    """Load config from `path` (default: the instance's config file, see `instance.config_path`).

    A missing or empty file yields the defaults.
    """
    path = path or config_path()
    if not path.is_file():
        return Config()
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    return from_dict(data, source=path)
