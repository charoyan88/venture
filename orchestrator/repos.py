"""`venture repo add <owner/repo>`: connect a repository to the orchestrator with one command.

It clones the repository if it is not there yet, adds it to [repos] of the live config, and prints what is
left for a human: as a proposal only, test commands for [repos_tools] and [automerge.tests].
Nothing is ever removed or renamed in the config.

A repository without `.claude/skills/dev` also gets an /inspect task: a spec file and an entry in
onboarding.json. The lead runs it like a board task under the ref INSPECT-<NAME>
(`venture branch`, `spawn`, ... `pr`). Until the PR is merged, `venture branch` and `venture plan`
leave the repository's own tasks alone (lead.onboarding_hold).
"""

import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

from orchestrator import instance, lead, runner
from orchestrator.config import Config, ConfigError, from_dict

PROJECTS_ROOT = str(Path(__file__).resolve().parent.parent.parent)  # the directory that holds this checkout
SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
CLONE_TIMEOUT_SEC = 600
INSPECT_SPEC = f"""\
This repository has no `.claude/skills/dev` yet. Connect it to the Venture orchestrator by running the
`inspect` skill, in headless mode, in this repository:

1. There is no Skill tool in this run. Read `{runner.SKILLS_DIR}/inspect/SKILL.md` with the Read tool and follow it
   with args `[HEADLESS]`, in its Non-interactive mode section: nobody can answer, so it takes defaults and reports
   them. Read its sibling files, and `{runner.SKILLS_DIR}/_shared/secret-paths.md`, by absolute path under
   `{runner.SKILLS_DIR}`; run its two scripts as `bash {runner.SKILLS_DIR}/inspect/render-read-only-hook.sh` and
   `python3 {runner.SKILLS_DIR}/inspect/build-rule-brief.py`, and write every brief that second one builds under
   `.venture/` (for example `.venture/rule-brief.md`: a path outside this repository is not writable).
   Never commit `.venture/`.
2. This is an /inspect run. A write to a path with a `.claude` segment is refused in headless mode, so write
   every file the skill produces under `.claude/` (docs, `docs/domain/`, agents, `skills/dev/SKILL.md`,
   hooks) to `{runner.STAGING_DIR}/{runner.STAGED_CLAUDE}/<rest>`, where `.claude/<rest>` is the file
   (`.claude/skills/dev/SKILL.md` goes to `{runner.STAGING_DIR}/{runner.STAGED_CLAUDE}/skills/dev/SKILL.md`),
   and the root `CLAUDE.md` to `{runner.STAGING_DIR}/CLAUDE.md`. Do not `git add` or commit them:
   leave `{runner.STAGING_DIR}/` uncommitted, the orchestrator applies and commits it. Commit only files
   outside `.claude/` that the skill wrote. Do not push.
3. Put its final report in your answer, with every `QUESTION:` line it lists under "Questions for the human"
   and every default it took. Domain invariants stay "Not confirmed by a human" until a human confirms them
   in the PR.
"""

# (marker file, command, Bash rule that lets a worker run it). A rule already in runner.ALLOWED_TOOLS is not proposed.
STACKS = [
    ("package.json", "npm test", "Bash(npm test:*)"),
    ("pyproject.toml", "python3 -m pytest", "Bash(python3 -m pytest:*)"),
    ("go.mod", "go test ./...", "Bash(go test:*)"),
    ("Cargo.toml", "cargo test", "Bash(cargo test:*)"),
    ("composer.json", "composer test", "Bash(composer test:*)"),
    ("Gemfile", "bundle exec rake test", "Bash(bundle exec rake test:*)"),
    ("pom.xml", "mvn test", "Bash(mvn test:*)"),
    ("build.gradle", "./gradlew test", "Bash(./gradlew test:*)"),
    ("build.gradle.kts", "./gradlew test", "Bash(./gradlew test:*)"),
    ("Makefile", "make test", "Bash(make test:*)"),
]


class RepoError(Exception):
    pass


def split_slug(slug: str) -> tuple[str, str]:
    if not SLUG_RE.match(slug) or slug.split("/")[1] in (".", ".."):
        raise RepoError(f"{slug!r} must look like owner/repo")
    owner, name = slug.split("/")
    return owner, name


def inspect_ref(name: str) -> str:
    return lead.INSPECT_PREFIX + (re.sub(r"[^A-Z0-9]", "", name.upper())[:20] or "REPO")


def clone_repo(slug: str, path: Path) -> None:
    cmd = ["gh", "repo", "clone", slug, str(path)] if lead._gh_ready() \
        else ["git", "clone", f"https://github.com/{slug}.git", str(path)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=CLONE_TIMEOUT_SEC,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RepoError(f"cannot clone {slug}: {exc}") from None
    if proc.returncode != 0:
        raise RepoError(f"cannot clone {slug}: {proc.stderr.strip() or proc.stdout.strip()}")


def with_repo(text: str, key: str, path: str) -> str:
    """`text` with `"key" = "path"` as the first line of [repos]; the rest stays byte for byte."""
    entry = f"{json.dumps(key)} = {json.dumps(path)}\n"
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.strip() == "[repos]":
            if not line.endswith("\n"):
                lines[index] = line + "\n"
            lines.insert(index + 1, entry)
            return "".join(lines)
    gap = "" if not text else ("\n" if text.endswith("\n") else "\n\n")
    return f"{text}{gap}[repos]\n{entry}"


def write_config(file: Path, key: str, path: str) -> None:
    """Add the repo to the config file; the result must still load, otherwise nothing is written."""
    text = file.read_text(encoding="utf-8") if file.is_file() else ""
    new = with_repo(text, key, path)
    try:
        from_dict(tomllib.loads(new))
    except (tomllib.TOMLDecodeError, ConfigError) as exc:
        raise RepoError(f"{file}: adding {key!r} would break the config ({exc}); add it by hand") from None
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = file.with_name(f"{file.name}.{os.getpid()}.tmp")
    tmp.write_text(new, encoding="utf-8")
    if file.is_file():
        tmp.chmod(file.stat().st_mode & 0o7777)
    tmp.replace(file)


def has_dev(path: Path) -> bool:
    """The same test runner.build_prompt uses to pick /dev."""
    return (path / ".claude" / "skills" / "dev").is_dir()


def _npm_has_test(path: Path) -> bool:
    try:
        scripts = json.loads((path / "package.json").read_text(encoding="utf-8")).get("scripts", {})
        return isinstance(scripts, dict) and "test" in scripts
    except (OSError, ValueError, AttributeError):
        return False


def _make_has_test(path: Path) -> bool:
    try:
        return re.search(r"^test\s*:", (path / "Makefile").read_text(encoding="utf-8", errors="replace"),
                         re.MULTILINE) is not None
    except OSError:
        return False


def suggest_tests(path: Path) -> list[tuple[str, str]]:
    """(command, Bash rule) per stack found in the checkout, by marker files only; a proposal, never written."""
    found = []
    for marker, command, rule in STACKS:
        if not (path / marker).is_file():
            continue
        if marker == "package.json" and not _npm_has_test(path):
            continue
        if marker == "Makefile" and not _make_has_test(path):
            continue
        if (command, rule) not in found:
            found.append((command, rule))
    return found


def add(config: Config, slug: str, config_file: Path, root: Path) -> list[str]:
    """Connect `slug`; returns the lines to print. Safe to run again: it adds nothing that is already there."""
    _, name = split_slug(slug)
    path = root / name
    # The /inspect spec and onboarding.json go to the state dir of this process's instance (lead.state_dir()), so a
    # config of another instance would put the hold on the wrong lead: the operator names the instance explicitly.
    config_owner, _ = instance.for_config(config_file)
    if config_owner != instance.name():
        raise RepoError(f"{config_file} belongs to instance {config_owner!r}, but this run is instance "
                        f"{instance.name()!r}: run it with VENTURE_INSTANCE={config_owner} (for an instance that is "
                        f"not registered yet: with VENTURE_CONFIG={config_file}, or register it first), "
                        "nothing was added")
    if slug not in config.repos:  # before the clone and the config write: a refused repo leaves nothing behind
        problems = lead.repo_overlaps(slug, path, config_file)
        if problems:
            raise RepoError(f"{slug} overlaps another instance, nothing was added: {'; '.join(problems)}")
    lines = []
    if (path / ".git").exists():
        lines.append(f"checkout:    {path} (already there)")
    elif path.exists():
        raise RepoError(f"{path} exists and is not a git checkout")
    else:
        root.mkdir(parents=True, exist_ok=True)
        clone_repo(slug, path)
        lines.append(f"checkout:    {path} (cloned)")

    if slug in config.repos:
        lines.append(f"config:      {slug} is already in [repos] -> {config.repos[slug]}; {config_file} unchanged")
    else:
        write_config(config_file, slug, str(path))
        lines.append(f"config:      added {slug} to [repos] of {config_file}")

    if has_dev(path):
        lines.append("inspect:     .claude/skills/dev is there, nothing to do")
    else:
        ref = inspect_ref(name)
        spec = lead.state_dir() / "inspect" / f"{ref}.md"
        spec.parent.mkdir(parents=True, exist_ok=True)
        spec.write_text(INSPECT_SPEC, encoding="utf-8")
        if slug not in lead.load_onboarding():  # a rerun keeps the entry: its "added" time stays the first one
            lead.set_onboarding(slug, {"ref": ref, "spec": str(spec), "added": lead.iso()})
        lines += [
            f"inspect:     no .claude/skills/dev: the lead takes {slug} tasks only after the /inspect PR is merged.",
            "             Give the lead this task (it runs like a board task, with no board row):",
            f'               venture branch --ref {ref} --title "Inspect {slug}" --repo {slug}',
            f"               venture spawn --ref {ref} --spec-file {spec}",
            "             then wait, commit, pr and review as usual; skip the board update.",
        ]

    lines += ["", "Left for you (nothing of this is written):",
              "  Test commands, proposed from the stack found in the checkout:"]
    proposals = suggest_tests(path)
    if not proposals:
        lines.append("       no known stack found: set [automerge.tests] by hand, or no PR of this repo is auto-merged")
    else:
        extra = [rule for _, rule in proposals if rule not in runner.ALLOWED_TOOLS]
        lines += ["       [repos_tools]  (what a worker may run beyond runner.ALLOWED_TOOLS)"]
        lines += [f'       "{slug}" = {json.dumps(extra)}' if extra
                  else "       (nothing: the worker already may run these)"]
        lines += ["       [automerge.tests]  (run by `venture merge`)",
                  f'       "{slug}" = {json.dumps([command for command, _ in proposals])}']
    return lines
