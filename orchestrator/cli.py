"""Command-line entry point: python3 -m orchestrator <command> (also installed as orchestrator/bin/venture)."""

import argparse
import json
import os
import sys
from pathlib import Path

from orchestrator import (__version__, board, instance, lead, merge, planner, repos, report, sandbox,
                          selfupdate)
from orchestrator.config import Config, ConfigError, config_path, load_config
from orchestrator.runner import ALLOWED_TOOLS, LIMIT_STATUS, RunnerError, run_task


def describe(config: Config) -> list[str]:
    lines = [
        f"config:      {config.source or '(none, defaults)'}",
        f"board:       files ({board.board_dir()})",
        f"repos:       {len(config.repos)} mapped",
    ]
    lines += [f"  {name} -> {path}" for name, path in sorted(config.repos.items())]
    lines += [f"  {name} extra tools: {', '.join(rules)}" for name, rules in sorted(config.repos_tools.items())]
    limits = config.limits
    lines += [
        f"limits:      max_parallel={limits.max_parallel} task_timeout_min={limits.task_timeout_min} "
        f"max_turns={limits.max_turns} max_runs_per_day={limits.max_runs_per_day} "
        f"lead_context_limit={limits.lead_context_limit} "
        f"worker_model={limits.worker_model} review_model={limits.review_model} "
        f"worker_effort={limits.worker_effort} planner_effort={limits.planner_effort}",
        f"automerge:   {'on' if config.automerge.enabled else 'off'}",
        f"log_dir:     {config.log_dir}",
    ]
    return lines


def cmd_report(config: Config, args: argparse.Namespace) -> int:
    if args.days < 1:
        print("report: --days must be positive", file=sys.stderr)
        return 2
    for line in report.format_summary(report.summarize(config.log_dir, args.days)):
        print(line)
    return 0


def cmd_status(config: Config, args: argparse.Namespace) -> int:
    for line in lead.status_lines():
        print(line)
    print(sandbox.status_line(config))
    return 0


def cmd_sandbox_check(config: Config, args: argparse.Namespace) -> int:
    """One line, exit 0 when the sandbox check passed (cached or run now), 1 when it failed, never ran or is unknown.
    The lead's pane wrapper relies on exactly this."""
    passed, line = sandbox.check(config)
    print(line)
    return 0 if passed else 1


def cmd_agent_settings(config: Config, args: argparse.Namespace) -> int:
    try:
        lines = sandbox.agent_settings(config, args.dir, args.bash)
    except (sandbox.SandboxError, OSError) as exc:
        print(f"agent-settings: {exc}", file=sys.stderr)
        return 1
    for line in lines:
        print(line)
    return 0


def cmd_dry_run(config: Config, args: argparse.Namespace) -> int:
    for line in describe(config):
        print(line)
    return _dry_run_files(config)


def _dry_run_files(config: Config) -> int:
    if not (board.board_dir() / "meta.json").is_file():
        print("would take: nothing (there is no board: venture board init)")
        return 0
    try:
        ready = board.plan_rows()[0]
        task = board.cmd_show(config, ready[0]["ref"], full=True) if ready else None
    except lead.LeadError as exc:
        print(f"board error: {exc}", file=sys.stderr)
        return 1
    if task is None:
        print("would take: nothing (no Ready task for Claude Code with all dependencies Done)")
        return 0
    print(f"would take: {task['ref']} {task['title']}")
    print(f"  priority:  {task['priority']}")
    print(f"  repo:      {task['repo'] or '(not set)'}")
    print(f"  file:      {task['file']}")
    print("  spec:")
    for line in task["body"].splitlines():
        print(f"    {line}")
    return 0


def cmd_run_task(config: Config, args: argparse.Namespace) -> int:
    """Manual single run without the board: worktree -> claude -p -> logs."""
    try:
        spec = args.spec_file.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"cannot read spec: {exc}", file=sys.stderr)
        return 2
    try:
        result = run_task(
            args.repo, args.ref, args.title, spec,
            log_root=config.log_dir,
            timeout_min=config.limits.task_timeout_min,
            max_turns=args.max_turns or config.limits.max_turns,
            allowed_tools=[*ALLOWED_TOOLS, *config.extra_tools(args.repo)],
            model=config.limits.worker_model,
            effort=config.limits.worker_effort,
            read_paths=config.extra_read(args.repo),
            base_branch=config.base_branch(args.repo),
        )
    except RunnerError as exc:
        print(f"runner error: {exc}", file=sys.stderr)
        return 1
    report.append_run(config.log_dir, args.ref, "dev", result.duration_sec, result.num_turns, result.cost_usd,
                      result.status, model=result.model)
    if result.status == LIMIT_STATUS:
        print(f"paused:      until {lead.set_pause(result.resets_at, f'run-task {args.ref}')['until']}")
    print(f"status:      {result.status}{' (timed out)' if result.timed_out else ''}")
    if result.question:
        print(f"question:    {result.question}")
    print(f"branch:      {result.branch} ({'has commits' if result.has_commits else 'no commits'})")
    if result.uncommitted:
        print("uncommitted: changes saved to uncommitted.patch")
    print(f"turns/cost:  {result.num_turns} / {result.cost_usd}")
    print(f"logs:        {result.log_dir}")
    return 0


def cmd_repo(config: Config, args: argparse.Namespace) -> int:
    root = args.root or config.projects_root or Path(repos.PROJECTS_ROOT)
    try:
        lines = repos.add(config, args.slug, args.config or config_path(), root)
    except (repos.RepoError, lead.LeadError, OSError) as exc:
        print(f"repo add: {exc}", file=sys.stderr)
        return 1
    for line in lines:
        print(line)
    return 0


def cmd_paths(args: argparse.Namespace) -> int:
    """Everything the shell scripts and the lead's settings derive from the instance name; needs no loadable config
    (log_dir is null then)."""
    paths = instance.paths()
    try:
        paths["log_dir"] = str(load_config(args.config).log_dir)
    except ConfigError:
        paths["log_dir"] = None
    if not args.get:
        print(json.dumps(paths, indent=2, ensure_ascii=False))
        return 0
    if paths.get(args.get) is None:
        print(f"paths: no value for {args.get!r} (keys: {', '.join(paths)})", file=sys.stderr)
        return 2
    print(paths[args.get])
    return 0


def _lead(fn):
    """Adapter for the lead toolkit: JSON on stdout; LeadError/RunnerError -> {"error"} and exit 1."""
    def handler(config: Config, args: argparse.Namespace) -> int:
        try:
            result = fn(config, args)
        except (lead.LeadError, RunnerError, OSError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
            return 1
        if result is not None:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        # A refused commit (junk / nothing to commit) is a distinct outcome the lead acts on.
        return 3 if isinstance(result, dict) and result.get("ok") is False else 0
    return handler


def _board(config: Config, args: argparse.Namespace) -> dict:
    """`venture board <action>`: the files board."""
    action = args.action
    if action == "list":
        return board.cmd_list(config, args.kind, args.status, args.executor, args.repo, args.epic)
    if action == "show":
        return board.cmd_show(config, args.ref, args.full)
    if action == "spec":
        return board.cmd_spec(config, args.ref)
    if action == "set":
        return board.cmd_set(config, args.ref, args.status, args.executor, args.pr, args.comment, args.comment_file,
                             args.title, args.body_file, args.priority, args.zone, args.depends_on, args.repo,
                             args.phase)
    if action == "close-goals":
        return board.cmd_close_goals(config)
    if action == "new":
        return board.cmd_new(config, args.kind, args.repo, args.title, args.body_file, args.priority, args.phase)
    if action == "task":
        return board.cmd_task(config, args.epic, args.title, args.body_file, args.repo, args.priority, args.zone,
                              args.depends_on, args.status)
    if action == "zones":
        return board.cmd_zones(config, args.set)
    return board.cmd_init(config, args.next_id)


def cmd_lead_hook(config: Config, args: argparse.Namespace) -> int:
    # Hooks must never break the lead: any failure is silent.
    try:
        out = lead.cmd_lead_hook(config, sys.stdin.read())
    except Exception:  # noqa: BLE001
        return 0
    if out:
        print(out)
    return 0


def cmd_lead_log(config: Config, args: argparse.Namespace) -> int:
    lead.cmd_lead_log()
    return 0


LEAD_COMMANDS = {
    "branch": (_lead(lambda c, a: lead.cmd_branch(c, a.ref, a.title, a.repo, a.page, a.zone, a.depends_on, a.prs_file)),
               "venture-branch: worktree + task/<ref>-<slug> branch from origin/<base branch> (main by default)"),
    "board": (_lead(_board), "the task board (Markdown files): list show spec set close-goals new task zones init; "
                             "exit 3 if refused"),
    "plan": (_lead(lambda c, a: lead.cmd_plan(c, a.board_file, a.prs_file)),
             "which Ready tasks start now, by the conflict rule; the rest wait with the reason"),
    "wait-any": (_lead(lambda c, a: lead.cmd_wait_any(c, a.timeout_min)),
                 "block until any running worker is done; print only its summary"),
    "conflicts": (_lead(lambda c, a: lead.cmd_conflicts(c, a.prs_file)),
                  "open task PRs that conflict with their base branch, main by default (exit 3 on errors)"),
    "rebase": (_lead(lambda c, a: lead.cmd_rebase(c, a.ref, a.repo, a.branch)),
               "venture-rebase: a worker moves a PR branch onto its fresh base branch (main by default), then push; "
               "block until done"),
    "planner": (_lead(lambda c, a: planner.cmd_planner(c, a.ref, reset=a.reset)),
                "goal -> tasks: planner, independent plan check, board writes; block until done "
                "(--reset drops a stale run entry)"),
    "finding": (_lead(lambda c, a: planner.cmd_finding(c, a.repo, a.title, a.body_file)),
                "file a 'Finding:' row (Backlog, for the planner) from a note worth doing later"),
    "merge": (_lead(lambda c, a: merge.cmd_merge(c, a.ref)),
              "squash-merge a PR with review GO, tests and CI green; block until done (exit 3 if refused)"),
    "run-outside": (_lead(lambda c, a: merge.cmd_run_outside(c, a.ref, a.name)),
                    "run a named command of the repo's [outside] table for a task and save its result for the "
                    "task's next run (exit 3 if refused; one that runs the repo's files needs review GO)"),
    "spawn": (_lead(lambda c, a: lead.cmd_spawn(c, a.ref, a.spec_file, a.workspace)),
              "start the worker for a prepared task in a new herdr tab"),
    "worker-run": (_lead(lambda c, a: lead.cmd_worker_run(c, a.ref) and None),
                   "(runs inside the worker pane) claude -p in the worktree"),
    "wait": (_lead(lambda c, a: lead.cmd_wait(c, a.ref, a.timeout_min)),
             "block until the worker is done; print only its summary"),
    "commit": (_lead(lambda c, a: lead.cmd_commit(c, a.ref, a.message)),
               "venture-commit: junk check + commit leftovers (exit 3 if refused)"),
    "pr": (_lead(lambda c, a: lead.cmd_pr(c, a.ref, a.title, a.body_file)),
           "venture-pr: push and open the PR into the base branch, main by default (gh, else hand off to GitHub "
           "MCP)"),
    "set-pr": (_lead(lambda c, a: lead.cmd_set_pr(c, a.ref, a.url)), "record a PR opened via GitHub MCP"),
    "review": (_lead(lambda c, a: lead.cmd_review(c, a.ref)),
               "independent review of the PR, one fix iteration on BLOCK; block until done"),
    "finish": (_lead(lambda c, a: lead.cmd_finish(c, a.ref, a.outcome, a.stage)),
               "close the worker tab, keep a stopped run's work, remove the worktree, drop the entry, log the run"),
    "workers": (_lead(lambda c, a: lead.cmd_workers(c)), "registry reconciled with herdr"),
    "gate": (_lead(lambda c, a: lead.cmd_gate(c)), "should a lead start? prints start or wait with the reason"),
    "update": (_lead(lambda c, a: selfupdate.cmd_update(c, auto=a.auto)),
               "move this checkout onto a newer origin/main when nothing runs; --auto (pane wrapper): only when "
               "[update] auto = true"),
    "paths": (lambda config, args: cmd_paths(args), "the instance's paths and names as JSON, or one with --get KEY"),
    "instance-register": (_lead(lambda c, a: lead.cmd_instance_register(c)),
                          "(pane wrapper) register this instance; exit 3 if its repos or board overlap another's"),
    "prune": (_lead(lambda c, a: lead.cmd_prune(c, a.dry_run, a.prs_file)),
              "delete task/* branches of merged or closed PRs, on origin and locally (exit 3 on errors)"),
    "lead-hook": (cmd_lead_hook, "(PostToolUse hook) lead context limit check"),
    "lead-start": (_lead(lambda c, a: lead.cmd_lead_start(c)), "(pane wrapper) a lead session starts"),
    "lead-end": (_lead(lambda c, a: lead.cmd_lead_end(c, a.exit_code)), "(pane wrapper) a lead session ended"),
    "lead-idle": (_lead(lambda c, a: lead.cmd_lead_idle(c)), "no tasks, no workers: wrapper sleeps"),
    "lead-log": (cmd_lead_log, "(pane wrapper) readable lines from stream-json"),
}


COMMANDS = {
    "status": (cmd_status, "is herdr up, is the lead alive, when was its last cycle, did the sandbox check pass"),
    "sandbox-check": (cmd_sandbox_check, "does Claude Code's sandbox confine a run here? canary per claude version; "
                                         "exit 0 = passed, 1 = failed, never ran or unknown"),
    "agent-settings": (cmd_agent_settings, "<dir> [--bash]: the confined profile for a lead's package in a project; "
                                           "prints the settings file path and the flags"),
    "dry-run": (cmd_dry_run, "show the effective config and which task the lead would take next, without running it"),
    "run-task": (cmd_run_task, "run one task by hand (no board): worktree -> claude -p -> logs"),
    "report": (cmd_report, "summary of <logs>/runs.csv: tasks closed, Blocked share, median cost and duration, denied calls by tool (dev run.json)"),
    "repo": (cmd_repo, "repo add <owner/repo>: clone, add to [repos], /inspect task; prints what is left by hand"),
    **LEAD_COMMANDS,
}


def _board_arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="action", required=True, metavar="ACTION")
    actions = {name: sub.add_parser(name, help=text) for name, text in (
        ("list", "rows, best first; each filter is an exact match"),
        ("show", "one row; --full adds the body and the comments"),
        ("spec", "write <state>/specs/<ref>.md for a worker; prints its path"),
        ("set", "change a row's status, executor, pr or comment (the operator also: title, body, priority, zone, ...)"),
        ("close-goals", "goals and features whose tasks are all Done become Done"),
        ("new", "(operator) a goal or feature"),
        ("task", "(operator) a task in an epic"),
        ("zones", "the zone names; --set replaces them (operator)"),
        ("init", "(operator) create an empty board"))}
    for name in ("show", "spec", "set"):
        actions[name].add_argument("--ref", required=True, help="e.g. VEN-61")
    actions["list"].add_argument("--kind", help="task, goal, finding or feature")
    actions["list"].add_argument("--status")
    actions["list"].add_argument("--executor")
    actions["list"].add_argument("--repo")
    actions["list"].add_argument("--epic", help="the ref of the epic whose rows to list")
    actions["show"].add_argument("--full", action="store_true", help="add the body and the comments")
    for name, text in (("status", "Backlog, Ready, In progress, Review, Blocked or Done"),
                       ("executor", "Claude Code, Human or Orchestrator"), ("pr", "the pull request URL ('' clears it)"),
                       ("comment", "a comment"), ("title", "(operator)"), ("priority", "(operator) P0, P1, P2 or ''"),
                       ("zone", "(operator) 'a, b'"), ("depends-on", "(operator) 'VEN-1, VEN-2'"),
                       ("repo", "(operator) owner/name"), ("phase", "(operator) epics only")):
        actions["set"].add_argument(f"--{name}", help=text)
    actions["set"].add_argument("--comment-file", type=Path, help="a file with the comment")
    actions["set"].add_argument("--body-file", type=Path, help="(operator) a file with the new body")
    for name in ("new", "task"):
        actions[name].add_argument("--title", required=True)
        actions[name].add_argument("--body-file", type=Path, required=True)
        actions[name].add_argument("--priority", default="", help="P0, P1, P2 or empty")
    actions["new"].add_argument("--kind", required=True, help="goal or feature")
    actions["new"].add_argument("--repo", required=True, help="owner/name")
    actions["new"].add_argument("--phase", default="")
    actions["task"].add_argument("--epic", required=True, help="the ref of its goal, finding or feature")
    actions["task"].add_argument("--repo", help="owner/name (default: the epic's)")
    actions["task"].add_argument("--zone", default="", help="'a, b'")
    actions["task"].add_argument("--depends-on", default="", help="'VEN-1, VEN-2'")
    actions["task"].add_argument("--status", default="Ready", help="Ready or Backlog")
    actions["zones"].add_argument("--set", help="'a, b, c': all the zone names (a zone in use stays)")
    actions["init"].add_argument("--next-id", type=int, required=True, help="the number of the first ref")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m orchestrator",
        description="Venture dispatcher: task board (Markdown files) -> Claude Code -> PR.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--config",
        type=Path,
        help="config TOML (default: $VENTURE_CONFIG, else the instance's: ~/.config/venture/orchestrator.toml, "
             "or ~/.config/venture/<instance>.toml when $VENTURE_INSTANCE is set)",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    parsers = {name: sub.add_parser(name, help=help_text) for name, (_, help_text) in COMMANDS.items()}
    run = parsers["run-task"]
    run.add_argument("--repo", type=Path, required=True, help="local checkout with an `origin` remote")
    run.add_argument("--ref", required=True, help="task ID, e.g. VEN-5 (branch task/<ref>-<slug>)")
    run.add_argument("--title", required=True, help="task title")
    run.add_argument("--spec-file", type=Path, required=True, help="file with the task specification")
    run.add_argument("--max-turns", type=int, help="override limits.max_turns")
    for name in ("branch", "spawn", "worker-run", "wait", "commit", "pr", "set-pr", "review", "finish", "rebase",
                 "merge", "planner", "run-outside"):
        parsers[name].add_argument("--ref", required=True, help="task ID, e.g. VEN-6")
    parsers["run-outside"].add_argument("--name", required=True,
                                        help="a key of the repo's [outside] table; nothing else is ever run")
    for name in ("branch", "rebase", "finding"):
        parsers[name].add_argument("--repo", required=True, help="board repo name (config [repos]) or a path")
    parsers["planner"].add_argument("--reset", action="store_true",
                                    help="drop this ref's stale planner entry and write nothing; prints its tasks")
    parsers["finding"].add_argument("--title", required=True, help="the essence in one line")
    parsers["finding"].add_argument("--body-file", type=Path, required=True,
                                    help="the essence and a link to the PR or log")
    parsers["branch"].add_argument("--title", required=True, help="task title (branch slug)")
    parsers["branch"].add_argument("--page", default="", help="URL of the task's page (kept in the registry)")
    parsers["branch"].add_argument("--zone", default="", help="board \"Zone\"; none conflicts with the whole repo")
    parsers["branch"].add_argument("--depends-on", default="", help="board \"Depends on\"")
    parsers["plan"].add_argument("--board-file", type=Path,
                                 help='{"ready": [row], "review": [row]} from the board, best task first; '
                                      '"review" holds every task with a PR in any status but Done '
                                      "(default: read the files board)")
    parsers["rebase"].add_argument("--branch", required=True, help="the PR's task/* branch")
    parsers["wait-any"].add_argument("--timeout-min", type=float, help="default: task_timeout_min + 5")
    for name in ("plan", "conflicts", "branch"):
        parsers[name].add_argument("--prs-file", type=Path,
                                   help="PR list from GitHub MCP, for when gh is not authenticated")
    parsers["spawn"].add_argument("--spec-file", type=Path, required=True, help="task spec (page text)")
    parsers["spawn"].add_argument("--workspace", help="herdr workspace (default: $HERDR_WORKSPACE_ID)")
    parsers["wait"].add_argument("--timeout-min", type=float, help="default: task_timeout_min + 5")
    parsers["commit"].add_argument("--message", required=True, help="commit message")
    parsers["pr"].add_argument("--title", required=True, help="PR title")
    parsers["pr"].add_argument("--body-file", type=Path, required=True, help="PR description")
    parsers["set-pr"].add_argument("--url", required=True, help="PR URL")
    parsers["finish"].add_argument("--outcome", required=True,
                                   help="Review / Blocked / Ready (logged to runs.csv; all but Review save a patch "
                                        "and a WIP commit)")
    parsers["finish"].add_argument("--stage", choices=report.STAGES, default="dev", help="stage for runs.csv")
    parsers["report"].add_argument("--days", type=int, default=7, help="window in days (default: 7)")
    parsers["prune"].add_argument("--dry-run", action="store_true", help="show the list, delete nothing")
    parsers["prune"].add_argument("--prs-file", type=Path,
                                  help="PR list from GitHub MCP, for when gh is not authenticated")
    parsers["update"].add_argument("--auto", action="store_true",
                                   help="(pane wrapper) do nothing unless [update] auto = true")
    parsers["paths"].add_argument("--get", metavar="KEY", help="print one value, raw (exit 2 for an unknown key)")
    parsers["lead-end"].add_argument("--exit-code", type=int, default=0)
    parsers["agent-settings"].add_argument("dir", type=Path, help="the package's project directory")
    parsers["agent-settings"].add_argument("--bash", action="store_true",
                                           help="the package may run commands (inside the sandbox)")
    _board_arguments(parsers["board"])
    parsers["repo"].add_argument("action", choices=["add"])
    parsers["repo"].add_argument("slug", help="GitHub owner/repo, the value of the board's \"Repo\" option")
    parsers["repo"].add_argument("--root", type=Path, default=None,
                                 help="where checkouts live (default: [paths] projects_root of the config, else "
                                      f"the directory that holds the venture checkout: {repos.PROJECTS_ROOT})")
    return parser


def lead_refusal(args: argparse.Namespace) -> str | None:
    """Why the lead (VENTURE_ROLE=lead) may not run this: it can write a file (`comments/x.toml`) and run `venture`, so
    a config it picks (`[automerge] sensitive = []`, `[outside]` without the sandbox) would lift the protections the
    operator's config sets. The same for a command that rewrites the config and for instance variables that differ from
    the ones the wrapper pinned (VENTURE_LEAD_PIN). None when it may."""
    if os.environ.get("VENTURE_ROLE") != "lead":
        return None
    if args.config is not None:
        return "--config is not for the lead: the config is the operator's (the instance's, set by the wrapper)"
    if args.command == "repo":
        return "`repo` rewrites the config: only the operator runs it"
    pinned = os.environ.get("VENTURE_LEAD_PIN")
    if pinned is not None and pinned != instance.pin():
        return ("VENTURE_INSTANCE, VENTURE_STATE_DIR, VENTURE_CONFIG or VENTURE_SHARED_DIR differ from what the lead "
                "wrapper set for this instance")
    return None


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        instance.name()
    except instance.InstanceError as exc:
        print(f"instance error: {exc}", file=sys.stderr)
        return 2
    refusal = lead_refusal(args)
    if refusal:
        print(json.dumps({"ok": False, "reason": "lead_refused", "detail": refusal}, ensure_ascii=False),
              file=sys.stderr)
        return 3
    if args.command == "paths":  # the shell scripts ask it before there is a config they could load
        return cmd_paths(args)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    handler, _ = COMMANDS[args.command]
    return handler(config, args)
