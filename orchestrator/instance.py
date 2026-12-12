"""The instance: one lead with its own state, config, worktrees, logs, herdr workspace and systemd unit.

The name is VENTURE_INSTANCE (default `venture`: every path and name is then what it always was). Everything per
instance derives from the name and nothing else, so two instances in one HOME share no file except the ones in
the shared dir (the usage-limit pause, the instance registry, the update lock). This module imports nothing from
the orchestrator: the shell scripts and `venture paths` rely on it being cheap and cycle-free.
"""

import json
import os
import re
from pathlib import Path

DEFAULT = "venture"
RESERVED = {"shared", "orchestrator"}  # `orchestrator` would make config_path() the legacy orchestrator.toml
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
LEGACY_STATE = "~/.local/state/venture"
LEGACY_CONFIG = "~/.config/venture/orchestrator.toml"
SHARED_NAME = "venture-shared"


class InstanceError(ValueError):
    pass


def sanitize(raw: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "_", raw.lower())


def name() -> str:
    raw = os.environ.get("VENTURE_INSTANCE") or DEFAULT
    value = sanitize(raw)
    if not NAME_RE.match(value):
        raise InstanceError(f"VENTURE_INSTANCE {raw!r}: the name must start with a letter or digit and hold only "
                            "letters, digits, - and _")
    if value in RESERVED:
        raise InstanceError(f"VENTURE_INSTANCE {raw!r}: the name is reserved")
    return value


def _default_state(n: str) -> Path:
    return Path(LEGACY_STATE if n == DEFAULT else f"~/.local/state/venture-{n}").expanduser()


def state_dir() -> Path:
    """Not created and not resolved: callers that need the directory make it."""
    if os.environ.get("VENTURE_STATE_DIR"):
        return Path(os.environ["VENTURE_STATE_DIR"]).expanduser()
    return _default_state(name())


def config_path() -> Path:
    if os.environ.get("VENTURE_CONFIG"):
        return Path(os.environ["VENTURE_CONFIG"]).expanduser()
    n = name()
    return Path(LEGACY_CONFIG if n == DEFAULT else f"~/.config/venture/{n}.toml").expanduser()


def _registered(cfg: Path) -> tuple[str, Path] | None:
    """(name, state dir) of the first entry of the instance registry whose `config` is the file `cfg`; none when the
    registry is missing, unreadable or has no such entry (the registry's own errors are `lead`'s to report)."""
    try:
        data = json.loads((shared_dir() / "instances.json").read_text(encoding="utf-8"))
        target = cfg.resolve()
        for n, entry in sorted(data.items()):
            if (isinstance(entry, dict) and entry.get("config") and entry.get("state")
                    and Path(str(entry["config"])).expanduser().resolve() == target):
                return n, Path(str(entry["state"])).expanduser()
    except (OSError, ValueError, AttributeError, RuntimeError):
        pass
    return None


def for_config(cfg_file) -> tuple[str, Path]:
    """(name, state dir) of the instance that the config file `cfg_file` belongs to. The environment's instance when
    there is no file or it is this instance's config; otherwise the registry's entry whose `config` is that file (the
    name the instance registered under, whatever the file is called); otherwise the name comes from the file's stem
    (`orchestrator` is the default instance) and the state dir is that name's default. A stem that is no valid
    instance name gives the environment's instance."""
    if cfg_file is not None:
        cfg = Path(cfg_file).expanduser()
        try:
            same = cfg.resolve() == config_path().resolve()
        except (OSError, RuntimeError):
            same = False
        if not same:
            registered = _registered(cfg)
            if registered:
                return registered
            n = DEFAULT if cfg.stem == "orchestrator" else sanitize(cfg.stem)
            if NAME_RE.match(n) and n not in RESERVED:
                return n, _default_state(n)
    return name(), state_dir()


def worktree_root() -> Path:
    return state_dir() / "worktrees"


def log_dir() -> Path:
    return state_dir() / "logs"


def shared_dir() -> Path:
    """What every instance of this machine reads and writes: next to the state dir, so a state dir that a test puts
    in a temp directory keeps the shared dir there too."""
    if os.environ.get("VENTURE_SHARED_DIR"):
        return Path(os.environ["VENTURE_SHARED_DIR"]).expanduser()
    return state_dir().parent / SHARED_NAME


def workspace() -> str:
    n = name()
    return "venture" if n == DEFAULT else f"venture_{n}"


def lead_label() -> str:
    n = name()
    return "lead" if n == DEFAULT else f"lead_{n}"


def unit() -> str:
    n = name()
    return "venture-lead" if n == DEFAULT else f"venture-lead@{n}"


def permission_root(path: Path, home: Path) -> str:
    """A path in Claude Code permission syntax: `~/x` under home, otherwise `//abs/path`."""
    path, home = Path(path), Path(home)
    try:
        return "~/" + path.relative_to(home).as_posix()
    except ValueError:
        return "/" + path.as_posix()


def paths() -> dict[str, str]:
    state = state_dir()
    return {
        "instance": name(),
        "state": str(state),
        "config": str(config_path()),
        "worktrees": str(worktree_root()),
        "shared": str(shared_dir()),
        "journal": str(state / "lead-journal.md"),
        "pr": str(state / "pr"),
        "comments": str(state / "comments"),
        "findings": str(state / "findings"),
        "prs_json": str(state / "prs.json"),
        "workspace": workspace(),
        "lead_label": lead_label(),
        "unit": unit(),
        "state_rule": permission_root(state, Path.home()),
    }


def pin() -> str:
    """The four values the lead wrapper exports (VENTURE_INSTANCE, _STATE_DIR, _CONFIG, _SHARED_DIR) as one string. The
    wrapper exports it as VENTURE_LEAD_PIN; `venture` under VENTURE_ROLE=lead refuses a run whose own values differ."""
    return "|".join([name(), str(state_dir()), str(config_path()), str(shared_dir())])


def overlaps(me: str, mine: dict, others: dict[str, dict]) -> list[str]:
    """What stops instance `me` from starting next to `others`: pure, entries are
    {"repos": {slug: resolved path}, "board": str, "config": str}. Every problem names the other instance."""
    problems = []
    my_repos = mine.get("repos", {})

    def short(slug: str) -> str:
        return sanitize(slug.rsplit("/", 1)[-1])

    for other, entry in sorted(others.items()):
        where = f"instance {other!r} ({entry.get('config', '?')})"
        their_repos = entry.get("repos", {})
        for slug, path in my_repos.items():
            if slug in their_repos:
                problems.append(f"repo {slug!r} is also in {where}")
            elif path in their_repos.values():
                problems.append(f"repo {slug!r} ({path}) is also in {where} under another name")
            else:
                for theirs in their_repos:
                    if short(theirs) == short(slug):
                        problems.append(f"repo {slug!r} has the short name of {theirs!r} in {where}")
        if mine.get("board") and mine.get("board") == entry.get("board"):
            problems.append(f"the board {mine['board']!r} is also in {where}")
    return problems
