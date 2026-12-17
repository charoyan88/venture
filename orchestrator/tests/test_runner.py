import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from orchestrator import runner
from orchestrator.config import DEFAULT_WORKER_EFFORT
from orchestrator.runner import (
    RunnerError,
    branch_name,
    build_prompt,
    parse_dev_result,
    run_claude,
    run_task,
    shell_rules,
    slugify,
    worker_env,
)

# Fake `claude`: behaviour picked by FAKE_MODE; records its argv and cwd to FAKE_RECORD.
FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time
if os.path.isdir(os.path.join(os.getcwd(), "orchestrator", "tests")):  # the real worktree: a test forgot its cwd
    sys.exit("fake claude started in the repository's own worktree")
if sys.argv[1:] == ["--version"]:  # the sandbox check asks before every run; it is no run
    print("2.1.0 (Claude Code, fake)")
    sys.exit(0)
mode = os.environ["FAKE_MODE"]
with open(os.environ["FAKE_RECORD"], "w") as fh:
    json.dump({"argv": sys.argv[1:], "cwd": os.getcwd(), "role": os.environ.get("VENTURE_ROLE"),
               "env": dict(os.environ)}, fh)
print("some progress on stderr", file=sys.stderr)

def event(**fields):
    print(json.dumps(fields), flush=True)

def say(text):
    event(type="assistant", message={"content": [{"type": "text", "text": text}]})

def emit(result, is_error=False, subtype="success"):
    event(type="result", subtype=subtype, is_error=is_error, result=result,
          total_cost_usd=0.42, num_turns=7, session_id="sess-1")

event(type="system", subtype="init", session_id="sess-1")

if mode == "commit":
    open("hello.txt", "w").write("hi\n")
    subprocess.run(["git", "add", "hello.txt"], check=True)
    subprocess.run(["git", "commit", "-qm", "add hello"], check=True)
    emit("Done.\n\nDEV_RESULT: COMPLETE")
elif mode == "blocked":
    emit("Summary...\nQUESTION: Use A or B?\nDEV_RESULT: BLOCKED")
elif mode == "no-result":
    emit("I did something but forgot the line")
elif mode == "staged":
    os.makedirs(".venture-staged/dot-claude/docs")
    open(".venture-staged/dot-claude/docs/x.md", "w").write("doc\n")
    emit("DEV_RESULT: INCOMPLETE")
elif mode == "dirty":
    open("draft.txt", "w").write("wip\n")
    emit("DEV_RESULT: INCOMPLETE")
elif mode == "max-turns":
    emit("DEV_RESULT: COMPLETE", is_error=True, subtype="error_max_turns")
elif mode == "limit":
    emit("Claude AI usage limit reached|4102444800", is_error=True)
elif mode == "limit-no-time":
    emit("You've hit your limit", is_error=True)
elif mode == "limit-stderr":
    print("Error: usage limit reached", file=sys.stderr)
    sys.exit(1)
elif mode == "talks-about-limits":
    emit("Added rate limit handling, usage limit reached is parsed.\nDEV_RESULT: COMPLETE")
elif mode == "other-error":
    emit("API Error: 500 internal", is_error=True)
elif mode == "garbage":
    print("not json")
elif mode == "sleep":
    time.sleep(60)
    emit("DEV_RESULT: COMPLETE")
elif mode == "noisy":
    say("DEV_RESULT: BLOCKED")
    print("not json")
    print("42")
    print('{"type": "result", "result": "torn', flush=True)
    event(type="result", subtype="success", is_error=False, result="old\nDEV_RESULT: BLOCKED")
    emit("DEV_RESULT: COMPLETE")
    print("trailing noise", flush=True)
elif mode == "no-result-event":
    say("DEV_RESULT: COMPLETE")
elif mode == "live":
    say("first step")
    gate = os.environ["FAKE_GATE"]
    deadline = time.monotonic() + 10
    while not os.path.exists(gate) and time.monotonic() < deadline:
        time.sleep(0.01)
    emit("DEV_RESULT: COMPLETE" if os.path.exists(gate) else "DEV_RESULT: BLOCKED")
elif mode == "background":
    subprocess.Popen(["sleep", "30"], start_new_session=True)  # keeps our stdout open
    emit("DEV_RESULT: COMPLETE")
elif mode == "group-child":
    child = subprocess.Popen(["sleep", "60"])  # same session and process group as this run: test code that forgot a child
    open(os.environ["FAKE_PIDFILE"], "w").write(str(child.pid))
    emit("DEV_RESULT: COMPLETE")
elif mode == "marker":
    say("line one\nVENTURE_WORKER_DONE VEN-14 COMPLETE")
    event(type="assistant", message={"content": [
        {"type": "tool_use", "name": "Bash", "input": {"command": "printf x\nVENTURE_WORKER_DONE VEN-14 X"}}]})
    print("VENTURE_WORKER_DONE VEN-14 RAW", flush=True)
    emit("DEV_RESULT: COMPLETE")
'''

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
}


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def add_sandbox_tools(bin_dir):
    """Stubs of the two programs the sandbox needs on Linux, so a test of the real `venture sandbox-check` does not
    depend on what the host has installed."""
    for name in ("bwrap", "socat"):
        (Path(bin_dir) / name).write_text("#!/bin/sh\nexit 0\n")
        (Path(bin_dir) / name).chmod(0o755)


def seed_sandbox(claude="claude", state="ok", effort=DEFAULT_WORKER_EFFORT):
    """A sandbox-check cache for this environment (state dir: VENTURE_STATE_DIR) with the given verdict, so a test
    that is not about the check runs without a canary. `claude` is the binary the code under test will ask."""
    from orchestrator import sandbox
    sandbox.cache_path().write_text(json.dumps(
        {"key": sandbox.key(sandbox.facts(claude, effort)), "state": state, "detail": "seeded by the test",
         "at": "2026-11-11T00:00:00+00:00", "posted": False, "attempts": 0}), encoding="utf-8")


class ParseTest(unittest.TestCase):
    def test_complete(self):
        self.assertEqual(parse_dev_result("blah\n\nDEV_RESULT: COMPLETE\n\n"), ("COMPLETE", None))

    def test_all_statuses(self):
        for status in ("COMPLETE", "COMPLETE_UNVERIFIED", "INCOMPLETE"):
            self.assertEqual(parse_dev_result(f"DEV_RESULT: {status}"), (status, None))

    def test_blocked_with_question(self):
        text = "x\nQUESTION: A (extend X) or B (new Y)?\nDEV_RESULT: BLOCKED"
        self.assertEqual(parse_dev_result(text), ("BLOCKED", "A (extend X) or B (new Y)?"))

    def test_blocked_without_question(self):
        self.assertEqual(parse_dev_result("DEV_RESULT: BLOCKED"), ("BLOCKED", None))

    def test_must_be_last_line_and_plain(self):
        self.assertEqual(parse_dev_result("DEV_RESULT: COMPLETE\nmore text"), (None, None))
        self.assertEqual(parse_dev_result("**DEV_RESULT: COMPLETE**"), (None, None))
        self.assertEqual(parse_dev_result("DEV_RESULT: COMPLETE."), (None, None))
        self.assertEqual(parse_dev_result("DEV_RESULT: DONE"), (None, None))
        self.assertEqual(parse_dev_result(""), (None, None))

    def test_question_ignored_unless_blocked(self):
        self.assertEqual(parse_dev_result("QUESTION: x?\nDEV_RESULT: COMPLETE"), ("COMPLETE", None))


class NamingTest(unittest.TestCase):
    def test_slug(self):
        self.assertEqual(slugify("ORC-4. Runner: worktree + claude -p + log"), "runner-worktree-claude-p-log")
        self.assertEqual(slugify("Café überblick for dispatcher"), "caf-berblick-for-dispatcher")  # non-ASCII letters become "-", runs collapse
        self.assertEqual(slugify("漢字"), "task")
        self.assertEqual(slugify("!!!"), "task")
        self.assertLessEqual(len(slugify("a" * 100)), 40)

    def test_branch(self):
        self.assertEqual(branch_name("VEN-5", "ORC-4. Runner"), "task/VEN-5-runner")

    def test_prompt_uses_dev_skill_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            plain = build_prompt(repo, "Title", "Spec body")
            self.assertTrue(plain.startswith("Title\n\nSpec body\n\n"))
            self.assertIn("DEV_RESULT: COMPLETE|COMPLETE_UNVERIFIED|INCOMPLETE|BLOCKED", plain)
            (repo / ".claude" / "skills" / "dev").mkdir(parents=True)
            self.assertEqual(build_prompt(repo, "Title", "Spec body"), "/dev [HEADLESS] Title\n\nSpec body")
            self.assertEqual(build_prompt(repo, "Title", "Spec body", dispatcher_review=True),
                             "/dev [HEADLESS] [DISPATCHER-REVIEW] Title\n\nSpec body")

    def test_shell_rules_list_the_bash_forms(self):
        rules = shell_rules(["Read", "Bash(git diff:*)", "Bash(python3 -m unittest:*)", "Edit"])
        self.assertIn("not that Bash is off", rules)
        self.assertIn("COMPLETE_UNVERIFIED", rules)
        self.assertTrue(rules.endswith("Allowed Bash forms:\n- `git diff:*`\n- `python3 -m unittest:*`"), rules)
        self.assertNotIn("`Read`", rules)

    def test_prompt_has_the_staging_section(self):
        rules = shell_rules(["Bash(git diff:*)"])
        self.assertIn("## Staged files", rules)
        self.assertIn(".venture-staged/dot-claude/docs/architecture.md", rules)
        self.assertNotIn(".venture-staged/.claude", rules)
        self.assertNotIn("<the same path>", rules)
        self.assertLess(rules.index("## Staged files"), rules.index("## Shell rules"))
        self.assertIn("/inspect run", rules)
        self.assertIn("agents", rules)


class RunTaskTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        patcher = mock.patch.dict(os.environ, {**GIT_ENV, "VENTURE_STATE_DIR": str(self.dir / "state")})
        patcher.start()
        self.addCleanup(patcher.stop)

        origin = self.dir / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        seed = self.dir / "seed"
        subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True, capture_output=True)
        (seed / "README").write_text("seed\n")
        git(seed, "add", "README")
        git(seed, "commit", "-qm", "seed")
        git(seed, "push", "-q", "origin", "HEAD:main")
        self.repo = self.dir / "repo"
        subprocess.run(["git", "clone", "-q", str(origin), str(self.repo)], check=True, capture_output=True)
        # origin/main moves after the clone: the run must branch from the fetched tip.
        (seed / "NEW").write_text("new\n")
        git(seed, "add", "NEW")
        git(seed, "commit", "-qm", "new on main")
        git(seed, "push", "-q", "origin", "HEAD:main")
        self.origin_tip = git(seed, "rev-parse", "HEAD")

        self.fake = self.dir / "fake-claude"
        self.fake.write_text(FAKE_CLAUDE)
        self.fake.chmod(0o755)
        seed_sandbox(str(self.fake))
        self.record = self.dir / "record.json"
        self.logs = self.dir / "logs"
        self.worktrees = self.dir / "worktrees"

    def run_mode(self, mode, timeout_min=1, ref="VEN-5", **kwargs):
        with mock.patch.dict(os.environ, {"FAKE_MODE": mode, "FAKE_RECORD": str(self.record)}):
            return run_task(self.repo, ref, "ORC-4. Runner", "Do the thing.", log_root=self.logs,
                            timeout_min=timeout_min, max_turns=12, worktree_root=self.worktrees,
                            claude=str(self.fake), now=datetime(2026, 10, 27, 12, 0, tzinfo=timezone.utc),
                            **kwargs)

    def assert_worktree_cleaned(self):
        self.assertEqual(list(self.worktrees.iterdir()), [])
        listed = git(self.repo, "worktree", "list", "--porcelain")
        self.assertEqual(listed.count("worktree "), 1, listed)

    def test_complete_with_commit(self):
        result = self.run_mode("commit")
        self.assertEqual(result.status, "COMPLETE")
        # The worker's own commit is not taken, its files are: they come back as uncommitted work in the intake.
        self.assertFalse(result.has_commits)
        self.assertTrue(result.uncommitted)
        self.assertEqual(result.branch, "task/VEN-5-runner")
        self.assertEqual((result.cost_usd, result.num_turns, result.session_id, result.is_error),
                         (0.42, 7, "sess-1", False))
        # Branch kept, at the fetched origin/main it was made from; the work is in the patch.
        self.assertEqual(git(self.repo, "rev-parse", "task/VEN-5-runner"), self.origin_tip)
        self.assertIn("+hi", (Path(result.log_dir) / "uncommitted.patch").read_text())
        self.assert_worktree_cleaned()

        log_dir = Path(result.log_dir)
        self.assertEqual(log_dir, self.logs / "VEN-5" / "20261027T120000Z")
        for name in ("prompt.txt", "stdout.jsonl", "stderr.txt", "result.txt", "run.json"):
            self.assertTrue((log_dir / name).is_file(), name)
        self.assertEqual((log_dir / "result.txt").read_text(), "DEV_RESULT: COMPLETE\n")
        self.assertIn("progress", (log_dir / "stderr.txt").read_text())
        self.assertEqual(json.loads((log_dir / "run.json").read_text())["status"], "COMPLETE")

        call = json.loads(self.record.read_text())
        argv = call["argv"]
        self.assertEqual(argv[0], "-p")
        self.assertTrue(argv[1].startswith("ORC-4. Runner\n\nDo the thing."))
        self.assertIn("## Shell rules", argv[1])
        self.assertTrue(argv[1].endswith("- `make test:*`"), argv[1][-200:])
        self.assertEqual((log_dir / "prompt.txt").read_text(), argv[1])
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        self.assertIn("--verbose", argv)
        self.assertEqual(argv[argv.index("--max-turns") + 1], "12")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertEqual(Path(call["cwd"]).parent, self.worktrees.resolve())

    def push_dev(self):
        """origin/dev: one commit on top of origin/main; returns its sha."""
        seed = self.dir / "seed"
        git(seed, "fetch", "-q", "origin")
        git(seed, "switch", "-q", "--detach", "origin/main")
        (seed / "DEV").write_text("dev\n")
        git(seed, "add", "DEV")
        git(seed, "commit", "-qm", "on dev")
        git(seed, "push", "-q", "origin", "HEAD:refs/heads/dev")
        return git(seed, "rev-parse", "HEAD")

    def test_a_base_branch_other_than_main_is_where_the_task_branch_starts(self):
        dev = self.push_dev()
        self.assertNotEqual(dev, self.origin_tip)
        with mock.patch.object(runner, "ORCHESTRATOR_REPO", self.dir / "not-ours"):
            result = self.run_mode("commit", base_branch="dev")
        self.assertEqual(result.status, "COMPLETE")
        self.assertEqual(git(self.repo, "rev-parse", "task/VEN-5-runner"), dev)  # not origin/main's tip
        self.assertEqual(git(self.repo, "rev-parse", "refs/remotes/origin/dev"), dev)
        self.assert_worktree_cleaned()

    def test_without_a_base_branch_the_task_branch_still_starts_at_main(self):
        self.push_dev()
        result = self.run_mode("commit")
        self.assertEqual(result.status, "COMPLETE")
        self.assertEqual(git(self.repo, "rev-parse", "task/VEN-5-runner"), self.origin_tip)

    def test_run_task_never_asks_for_the_dispatcher_review(self):
        # `venture run-task` opens no PR and has no `venture review` after it: /dev must keep its own reviewer.
        seed = self.dir / "seed"
        (seed / ".claude" / "skills" / "dev").mkdir(parents=True)
        (seed / ".claude" / "skills" / "dev" / "SKILL.md").write_text("dev\n")
        git(seed, "add", ".claude")
        git(seed, "commit", "-qm", "dev skill")
        git(seed, "push", "-q", "origin", "HEAD:main")
        self.run_mode("no-result")
        prompt = json.loads(self.record.read_text())["argv"][1]
        self.assertTrue(prompt.startswith("/dev [HEADLESS] ORC-4. Runner\n\nDo the thing."), prompt[:80])
        self.assertNotIn("[DISPATCHER-REVIEW]", prompt)

    def test_worker_never_inherits_lead_role(self):
        with mock.patch.dict(os.environ, {"VENTURE_ROLE": "lead"}):
            self.run_mode("commit")
        self.assertIsNone(json.loads(self.record.read_text())["role"])

    def test_worker_env_drops_role_and_the_instance_variables(self):
        base = {"VENTURE_ROLE": "lead", "VENTURE_INSTANCE": "a", "VENTURE_STATE_DIR": "/st", "VENTURE_CONFIG": "/c",
                "VENTURE_SHARED_DIR": "/sh", "VENTURE_LEAD_PIN": "a|/st|/c|/sh", "PATH": "/bin"}
        self.assertEqual(worker_env(base), {"PATH": "/bin"})

    def test_blocked_returns_question_and_no_commits(self):
        result = self.run_mode("blocked")
        self.assertEqual(result.status, "BLOCKED")
        self.assertEqual(result.question, "Use A or B?")
        self.assertFalse(result.has_commits)
        self.assertFalse(result.uncommitted)
        self.assert_worktree_cleaned()

    def test_missing_dev_result_is_incomplete(self):
        result = self.run_mode("no-result")
        self.assertEqual(result.status, "INCOMPLETE")
        self.assertIsNone(result.result_line)
        self.assertFalse(result.has_commits)

    def test_errored_run_is_incomplete_even_with_result_line(self):
        result = self.run_mode("max-turns")
        self.assertEqual(result.status, "INCOMPLETE")
        self.assertTrue(result.is_error)

    def test_unparseable_output_is_incomplete(self):
        result = self.run_mode("garbage")
        self.assertEqual(result.status, "INCOMPLETE")
        self.assertIsNone(result.cost_usd)
        self.assert_worktree_cleaned()

    def test_stream_logged_whole_and_summary_from_last_result_event(self):
        result = self.run_mode("noisy")
        self.assertEqual(result.status, "COMPLETE")
        self.assertEqual((result.cost_usd, result.num_turns, result.session_id), (0.42, 7, "sess-1"))
        lines = (Path(result.log_dir) / "stdout.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(lines[0])["subtype"], "init")
        self.assertEqual(lines[-1], "trailing noise")
        self.assertEqual(len(lines), 8)

    def test_run_json_keeps_its_fields(self):
        result = self.run_mode("commit")
        self.assertEqual(set(json.loads((Path(result.log_dir) / "run.json").read_text())),
                         {"status", "question", "has_commits", "uncommitted", "branch", "log_dir", "timed_out",
                          "cost_usd", "num_turns", "session_id", "is_error", "result_line",
                          "resets_at", "duration_sec", "model", "denials"})

    def assert_model_in_argv(self, model):
        argv = json.loads(self.record.read_text())["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], model)

    def test_model_defaults_to_sonnet(self):
        result = self.run_mode("commit")
        self.assert_model_in_argv("sonnet")
        self.assertEqual(result.model, "sonnet")

    def test_model_override_reaches_argv_result_and_run_json(self):
        result = self.run_mode("commit", model="haiku")
        self.assert_model_in_argv("haiku")
        self.assertEqual(result.model, "haiku")
        self.assertEqual(json.loads((Path(result.log_dir) / "run.json").read_text())["model"], "haiku")

    def test_stream_without_result_event_is_incomplete(self):
        result = self.run_mode("no-result-event")
        self.assertEqual(result.status, "INCOMPLETE")
        self.assertIsNone(result.result_line)
        self.assertIsNone(result.cost_usd)

    def run_stream(self, mode, on_line=None):
        log_dir = self.dir / "stream-logs"
        env = {"FAKE_MODE": mode, "FAKE_RECORD": str(self.record), "FAKE_GATE": str(self.dir / "gate")}
        with mock.patch.dict(os.environ, env):
            return run_claude(self.repo, "T", "S", log_dir, timeout_min=1, max_turns=1, claude=str(self.fake),
                              on_line=on_line)

    def test_lines_reach_the_callback_while_the_agent_runs(self):
        # The fake reports BLOCKED unless the gate opens, and only the callback opens it, mid-run.
        seen = []

        def on_line(line):
            seen.append(json.loads(line)["type"])
            if "first step" in line:
                (self.dir / "gate").touch()

        self.assertEqual(self.run_stream("live", on_line)["status"], "COMPLETE")
        self.assertEqual(seen, ["system", "assistant", "result"])

    def test_failing_callback_does_not_lose_the_log(self):
        def on_line(line):
            raise BrokenPipeError

        result = self.run_stream("noisy", on_line)
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(len((self.dir / "stream-logs" / "stdout.jsonl").read_text().splitlines()), 8)

    def test_the_prompt_carries_the_dispatcher_review_marker_when_asked(self):
        (self.repo / ".claude" / "skills" / "dev").mkdir(parents=True)
        for asked, head in ((True, "/dev [HEADLESS] [DISPATCHER-REVIEW] T\n\nS"), (False, "/dev [HEADLESS] T\n\nS")):
            with self.subTest(dispatcher_review=asked):
                with mock.patch.dict(os.environ, {"FAKE_MODE": "no-result", "FAKE_RECORD": str(self.record)}):
                    run_claude(self.repo, "T", "S", self.dir / f"marker-{asked}", timeout_min=1, max_turns=1,
                               claude=str(self.fake), dispatcher_review=asked)
                self.assertTrue(json.loads(self.record.read_text())["argv"][1].startswith(head))

    def test_background_child_holding_stdout_does_not_hang_the_run(self):
        with mock.patch("orchestrator.runner.DRAIN_TIMEOUT_SEC", 0.2):
            started = time.monotonic()
            result = self.run_stream("background")
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(result["status"], "COMPLETE")

    @staticmethod
    def running(pid):
        """Alive and not a zombie (a child of a dead run waits for init to reap it)."""
        try:
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError:
            return False

    def test_a_child_left_in_the_runs_group_is_killed_after_every_run(self):
        pidfile = self.dir / "child.pid"
        with mock.patch.dict(os.environ, {"FAKE_PIDFILE": str(pidfile)}), \
                mock.patch("orchestrator.runner.GROUP_GONE_SEC", 0.5):
            result = self.run_stream("group-child")
        self.assertEqual(result["status"], "COMPLETE")
        self.assertFalse(self.running(int(pidfile.read_text())))
        self.assertFalse((self.dir / "stream-logs" / "survivors.txt").exists())

    def test_a_survivor_of_the_group_is_logged_and_the_run_goes_on(self):
        with mock.patch("orchestrator.runner._group_gone", return_value=False), \
                mock.patch("orchestrator.runner.GROUP_GONE_SEC", 0.5):
            result = self.run_stream("blocked")
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("still had members", (self.dir / "stream-logs" / "survivors.txt").read_text())

    def test_uncommitted_changes_saved_as_patch(self):
        result = self.run_mode("dirty")
        self.assertFalse(result.has_commits)
        self.assertTrue(result.uncommitted)
        patch = (Path(result.log_dir) / "uncommitted.patch").read_text()
        self.assertIn("draft.txt", patch)
        self.assert_worktree_cleaned()

    def test_staged_files_are_copied_to_the_log_dir_before_the_worktree_goes(self):
        result = self.run_mode("staged")
        self.assertEqual((Path(result.log_dir) / "venture-staged/dot-claude/docs/x.md").read_text(), "doc\n")
        self.assert_worktree_cleaned()

    def test_timeout_kills_and_is_incomplete(self):
        with mock.patch("orchestrator.runner.subprocess.Popen.wait",
                        autospec=True, side_effect=self._short_wait):
            started = time.monotonic()
            result = self.run_mode("sleep", timeout_min=1)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(result.status, "INCOMPLETE")
        self.assertTrue(result.timed_out)
        self.assert_worktree_cleaned()

    @staticmethod
    def _short_wait(proc, timeout=None):
        # Shrink the 60 s task timeout to 1 s, keep kill waits as they are.
        if timeout == 60:
            timeout = 1
        return _REAL_WAIT(proc, timeout=timeout)

    def test_existing_branch_is_an_error(self):
        git(self.repo, "branch", "task/VEN-5-runner")
        with self.assertRaises(RunnerError):
            self.run_mode("commit")

    def test_worktree_inside_repo_rejected(self):
        with self.assertRaises(RunnerError):
            run_task(self.repo, "VEN-6", "T", "S", log_root=self.logs, timeout_min=1, max_turns=1,
                     worktree_root=self.repo / "wt", claude=str(self.fake))
        self.assertEqual(git(self.repo, "branch", "--list", "task/VEN-6-*"), "")


class BaseBranchTest(unittest.TestCase):
    """VEN-51: ensure_base, is_orchestrator_repo and the base branch of prepare_worktree / wip_branch."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        patcher = mock.patch.dict(os.environ, {**GIT_ENV, "VENTURE_STATE_DIR": str(self.dir / "state")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.origin = self.dir / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        self.seed = self.dir / "seed"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.seed)], check=True, capture_output=True)
        (self.seed / "README").write_text("seed\n")
        git(self.seed, "add", "README")
        git(self.seed, "commit", "-qm", "seed")
        git(self.seed, "push", "-q", "origin", "HEAD:main")
        self.repo = self.dir / "repo"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.repo)], check=True, capture_output=True)
        # The orchestrator's own checkout is somewhere else, with no origin: no repo here is "ours" unless a test says so.
        self.ours = self.dir / "ours"
        subprocess.run(["git", "init", "-q", str(self.ours)], check=True)
        patcher = mock.patch.object(runner, "ORCHESTRATOR_REPO", self.ours)
        patcher.start()
        self.addCleanup(patcher.stop)

    def push(self, branch, message, *, parent=None):
        """A commit on top of `parent` (default: the seed's HEAD) pushed to origin as `branch`; returns its sha."""
        git(self.seed, "switch", "-q", "--detach", parent or "origin/main")
        git(self.seed, "commit", "-q", "--allow-empty", "-m", message)
        sha = git(self.seed, "rev-parse", "HEAD")
        git(self.seed, "push", "-q", "origin", f"{sha}:refs/heads/{branch}")
        git(self.seed, "fetch", "-q", "origin")
        return sha

    def origin_head(self, branch):
        proc = subprocess.run(["git", "-C", str(self.origin), "rev-parse", "--verify", "--quiet",
                               f"refs/heads/{branch}"], capture_output=True, text=True)
        return proc.stdout.strip() or None

    def test_main_only_fetches_and_resolves_the_fresh_tip(self):
        tip = self.push("main", "new on main")  # origin/main moves after the clone
        self.assertEqual(runner.ensure_base(self.repo, "main"), tip)
        self.assertEqual(runner.ensure_base(self.repo), tip)  # the default is main
        self.assertEqual(git(self.origin, "branch", "--list").replace("*", "").split(), ["main"])  # nothing created

    def test_an_existing_base_returns_its_own_tip_and_stays_where_it_is(self):
        dev = self.push("dev", "on dev")
        self.assertNotEqual(dev, self.origin_head("main"))
        self.assertEqual(runner.ensure_base(self.repo, "dev"), dev)
        self.push("main", "main moves on")
        self.assertEqual(runner.ensure_base(self.repo, "dev"), dev)  # never moved to the new main
        self.assertEqual(self.origin_head("dev"), dev)

    def test_a_missing_base_is_created_on_origin_from_main(self):
        main = self.push("main", "tip of main")  # the clone does not know this commit yet
        self.assertIsNone(self.origin_head("venture-integration"))
        got = runner.ensure_base(self.repo, "venture-integration")
        self.assertEqual(got, main)
        self.assertEqual(self.origin_head("venture-integration"), main)
        self.assertEqual(git(self.repo, "rev-parse", "refs/remotes/origin/venture-integration"), main)
        self.assertEqual(self.origin_head("main"), main)  # main itself is untouched

    def test_a_base_with_a_slash_is_created_and_a_second_call_finds_it(self):
        main = self.origin_head("main")
        self.assertEqual(runner.ensure_base(self.repo, "release/1.x"), main)
        self.assertEqual(self.origin_head("release/1.x"), main)
        self.push("main", "later")
        self.assertEqual(runner.ensure_base(self.repo, "release/1.x"), main)  # found, not re-created from the new main

    def test_a_failing_push_is_a_clear_runner_error(self):
        hook = self.origin / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\necho no-branches-for-you >&2\nexit 1\n")
        hook.chmod(0o755)
        with self.assertRaisesRegex(RunnerError, "base branch dev is not on origin and cannot be created from origin/main"):
            runner.ensure_base(self.repo, "dev")
        self.assertIsNone(self.origin_head("dev"))

    def test_the_orchestrators_own_repo_refuses_a_base_other_than_main(self):
        with mock.patch.object(runner, "ORCHESTRATOR_REPO", self.repo):
            with self.assertRaisesRegex(RunnerError, "own repo must use base main"):
                runner.ensure_base(self.repo, "dev")
            self.assertIsNone(self.origin_head("dev"))  # refused before anything was pushed
            self.assertEqual(runner.ensure_base(self.repo, "main"), self.origin_head("main"))  # main is fine

    def test_another_checkout_of_the_orchestrators_repo_refuses_a_base_other_than_main(self):
        # refused before any fetch. Origin is a local path that `_origin_slug` still reads as `github.com/O/X.git`, so
        # on a regression the fetch fails at once on a missing directory: no network, no login prompt on a tty.
        git(self.ours, "remote", "add", "origin", str(self.dir / "o" / "github.com" / "o" / "x.git"))
        git(self.repo, "remote", "set-url", "origin", str(self.dir / "r" / "github.com" / "O" / "X.git"))
        with self.assertRaisesRegex(RunnerError, "own repo must use base main"):
            runner.ensure_base(self.repo, "dev")

    def test_is_orchestrator_repo_by_resolved_path(self):
        link = self.dir / "link"
        link.symlink_to(self.ours)
        self.assertTrue(runner.is_orchestrator_repo(self.ours))
        self.assertTrue(runner.is_orchestrator_repo(link))
        self.assertFalse(runner.is_orchestrator_repo(self.repo))

    def test_is_orchestrator_repo_by_the_slug_of_origin_ignoring_case(self):
        git(self.ours, "remote", "add", "origin", "https://github.com/o/x.git")
        git(self.repo, "remote", "set-url", "origin", "git@github.com:O/X.git")
        self.assertTrue(runner.is_orchestrator_repo(self.repo))

    def test_is_orchestrator_repo_is_false_for_another_slug_no_origin_or_a_non_github_origin(self):
        git(self.ours, "remote", "add", "origin", "https://github.com/o/x.git")
        git(self.repo, "remote", "set-url", "origin", "git@github.com:o/y.git")
        self.assertFalse(runner.is_orchestrator_repo(self.repo))
        git(self.repo, "remote", "set-url", "origin", "git@github.com:p/x.git")
        self.assertFalse(runner.is_orchestrator_repo(self.repo))
        git(self.repo, "remote", "set-url", "origin", str(self.origin))  # a local path, not GitHub
        self.assertFalse(runner.is_orchestrator_repo(self.repo))
        git(self.repo, "remote", "remove", "origin")
        self.assertFalse(runner.is_orchestrator_repo(self.repo))

    def test_is_orchestrator_repo_is_false_when_ours_has_no_origin(self):
        git(self.repo, "remote", "set-url", "origin", "https://github.com/o/x.git")
        self.assertFalse(runner.is_orchestrator_repo(self.repo))  # no origin of ours to compare with

    def prepare(self, base_branch, ref="VEN-1"):
        return runner.prepare_worktree(self.repo, ref, "A task", worktree_root=self.dir / "wt", stamp="s1",
                                       base_branch=base_branch)

    def test_prepare_worktree_branches_from_the_base_branch(self):
        dev = self.push("dev", "on dev")
        main = self.origin_head("main")
        branch, clone, base, snap_base = self.prepare("dev")
        self.assertEqual(branch, "task/VEN-1-a-task")
        self.assertEqual((base, snap_base), (dev, dev))
        self.assertNotEqual(dev, main)
        self.assertEqual(git(self.repo, "rev-parse", branch), dev)  # the new branch starts at the base
        self.assertEqual(git(clone, "rev-parse", "HEAD"), dev)
        # inside the clone, origin/main is the name of the task's base
        self.assertEqual(git(clone, "rev-parse", "refs/remotes/origin/main"), dev)

    def test_prepare_worktree_creates_a_missing_base_from_main(self):
        main = self.push("main", "main tip")
        _, clone, base, _ = self.prepare("venture-integration")
        self.assertEqual(base, main)
        self.assertEqual(self.origin_head("venture-integration"), main)
        self.assertEqual(git(clone, "rev-parse", "refs/remotes/origin/main"), main)

    def test_prepare_worktree_default_is_main(self):
        self.push("dev", "on dev")
        main = self.push("main", "main tip")
        branch, clone, base, _ = self.prepare("main")
        self.assertEqual((base, git(self.repo, "rev-parse", branch)), (main, main))
        self.assertEqual(git(clone, "rev-parse", "refs/remotes/origin/main"), main)

    def wip_on_top_of(self, base_branch, ref="VEN-1"):
        git(self.repo, "fetch", "-q", "origin")
        branch = f"task/{ref}-a-task"
        git(self.repo, "branch", branch, f"origin/{base_branch}")
        git(self.repo, "switch", "-q", branch)
        git(self.repo, "commit", "-q", "--allow-empty", "-m", f"{ref}: WIP (timeout)", "-m", "stopped")
        git(self.repo, "switch", "-q", "main")
        return branch

    def test_wip_branch_is_found_against_the_base_branch(self):
        self.push("dev", "on dev, not WIP")
        branch = self.wip_on_top_of("dev")
        self.assertEqual(runner.wip_branch(self.repo, "VEN-1", "dev"), branch)

    def test_wip_notes_read_the_commit_bodies_through_wgit(self):
        # the bodies are text a worker wrote: they go through the scrubbed Git, not the operator's own
        self.push("dev", "on dev, not WIP")
        branch = self.wip_on_top_of("dev")
        with mock.patch.object(runner, "wgit", wraps=runner.wgit) as wgit:
            notes = runner.wip_notes(self.repo, "VEN-1", f"origin/dev..{branch}")
        self.assertEqual(notes, ["stopped"])
        wgit.assert_called_once()
        self.assertIn("log", wgit.call_args.args)  # the log call itself, not _git

    def test_wip_branch_does_not_count_what_the_base_branch_already_has(self):
        # a WIP-looking commit that is part of dev is not the task's: against dev the branch has none, against main it would
        self.push("dev", "VEN-1: WIP (timeout)")
        git(self.repo, "fetch", "-q", "origin")
        git(self.repo, "branch", "task/VEN-1-a-task", "origin/dev")
        self.assertIsNone(runner.wip_branch(self.repo, "VEN-1", "dev"))
        self.assertEqual(runner.wip_branch(self.repo, "VEN-1", "main"), "task/VEN-1-a-task")  # the old, main-only view

    def test_prepare_worktree_continues_a_wip_branch_of_a_non_main_base(self):
        dev = self.push("dev", "on dev")
        wip = self.wip_on_top_of("dev")
        branch, clone, base, snap_base = self.prepare("dev")
        self.assertEqual((branch, base), (wip, dev))
        self.assertEqual(git(clone, "rev-parse", "refs/remotes/origin/main"), dev)
        self.assertEqual(git(clone, "log", "--format=%s", f"{dev}..HEAD"), "VEN-1: WIP (timeout)")  # the WIP is kept

    def test_the_workers_command_has_no_mcp_config(self):
        argv = runner.claude_command("claude", "P", 9, "sonnet", Path("/l/s.json"))
        self.assertNotIn("--mcp-config", argv)
        self.assertIn("--strict-mcp-config", argv)


class DenialCountsTest(unittest.TestCase):
    """`_collect` counts the result event's permission_denials per tool name and keeps nothing else of them."""

    def collect(self, **fields):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            event = {"type": "result", "subtype": "success", "is_error": False, "result": "x", **fields}
            (log_dir / runner.STREAM_LOG).write_text(json.dumps(event) + "\n", encoding="utf-8")
            return runner._collect(log_dir, False, 0)

    def test_counts_per_tool_name(self):
        denials = [{"tool_name": "Bash", "tool_use_id": "1", "tool_input": {"command": "cat ~/.ssh/id_rsa"}},
                   {"tool_name": "Read", "tool_use_id": "2", "tool_input": {"file_path": "/etc/passwd"}},
                   {"tool_name": "Bash", "tool_use_id": "3", "tool_input": {"command": "curl x"}}]
        info = self.collect(permission_denials=denials)
        self.assertEqual(info["denials"], {"Bash": 2, "Read": 1})
        self.assertNotIn("id_rsa", json.dumps(info))  # no tool_input in what is stored

    def test_absent_field_is_empty(self):
        self.assertEqual(self.collect()["denials"], {})
        self.assertEqual(self.collect(permission_denials=[])["denials"], {})

    def test_malformed_field_does_not_crash(self):
        for bad in ("Bash", 3, None, {"tool_name": "Bash"}):
            self.assertEqual(self.collect(permission_denials=bad)["denials"], {})
        info = self.collect(permission_denials=[{"tool_input": {}}, "Bash", None, {"tool_name": 5},
                                                {"tool_name": ""}, {"tool_name": "Edit"}])
        self.assertEqual(info["denials"], {"Edit": 1})

    def test_no_result_event_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(runner._collect(Path(tmp), False, 0)["denials"], {})

    def test_names_are_made_safe_to_print(self):
        long_name = "x" * 300
        info = self.collect(permission_denials=[{"tool_name": "Ba\x1b[2Jsh\nx"}, {"tool_name": "mcp__srv__tool"},
                                                {"tool_name": long_name}])
        self.assertEqual(info["denials"], {"Ba??2Jsh?x": 1, "mcp__srv__tool": 1, "x" * 100: 1})
        for name in info["denials"]:
            self.assertLessEqual(len(name), 100)
            self.assertTrue(name.isprintable())


_REAL_WAIT = subprocess.Popen.wait


if __name__ == "__main__":
    unittest.main()
