"""worker_view = "chat": the worker is a Claude Code session in its herdr tab (ORC-28)."""

import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest import mock

from orchestrator import lead, runner
from orchestrator.tests.test_lead import LeadTestBase

# Fake herdr for chat workers: argv to HERDR_LOG; the agent's state is HERDR_STATE (default done).
FAKE_HERDR_CHAT = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["HERDR_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\n")
alive_path = os.environ["HERDR_ALIVE"]
alive = open(alive_path).read().split() if os.path.exists(alive_path) else []
def ok(result): print(json.dumps({"id": "cli", "result": result})); sys.exit(0)
def err(code): print(json.dumps({"error": {"code": code, "message": code}}), file=sys.stderr); sys.exit(1)
if args[:2] == ["tab", "create"]:
    open(alive_path, "a").write("w9:p7\n")
    ok({"root_pane": {"pane_id": "w9:p7"}, "tab": {"tab_id": "w9:t7"}, "type": "tab_created"})
if args[:2] == ["pane", "get"]:
    ok({"pane": {"pane_id": args[2]}}) if args[2] in alive else err("pane_not_found")
if args[:2] == ["tab", "close"]:
    open(alive_path, "w").write("")
    ok({"type": "ok"})
if args[:2] == ["agent", "start"] and os.environ.get("HERDR_START") == "fail":
    err("agent_not_ready")
if args[:2] in (["agent", "start"], ["agent", "prompt"]):
    ok({"type": "ok"})
if args[:2] == ["agent", "wait"]:
    ok({"agent": {"status": "done"}}) if os.environ.get("HERDR_WAIT") != "timeout" else err("timeout")
if args[:2] == ["agent", "get"]:
    if os.environ.get("HERDR_STATE") == "gone":
        err("agent_not_found")
    ok({"agent": {"name": args[2], "agent_status": os.environ.get("HERDR_STATE", "done")}})
if args[:2] == ["agent", "read"]:
    ok({"text": "Allow this tool?\n1. Yes\n2. No"})
err("unknown_command")
'''


def write_transcript(worktree: Path, entries: list[dict]) -> Path:
    directory = runner.transcripts_dir(worktree)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "s1.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    return path


def assistant(text: str, mid: str, **extra) -> dict:
    return {"type": "assistant", "sessionId": "s1", "message": {"id": mid, "content": [{"type": "text", "text": text}]},
            **extra}


def user(text: str, **extra) -> dict:
    return {"type": "user", "sessionId": "s1", "message": {"content": text}, **extra}


class TranscriptTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        patcher = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.dir / "claude")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.worktree = self.dir / "work.tree" / "VEN-1"
        self.worktree.mkdir(parents=True)

    def test_directory_is_the_path_with_non_alphanumerics_as_dashes(self):
        self.assertEqual(runner.transcripts_dir(self.worktree).name,
                         re.sub(r"[^A-Za-z0-9]", "-", str(self.worktree.resolve())))

    def test_event_has_final_text_turns_and_session(self):
        path = write_transcript(self.worktree, [
            user("/dev [HEADLESS] x"),
            assistant("working", "m1"), assistant("more", "m1"),
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
            assistant("done\nDEV_RESULT: COMPLETE", "m2"),
        ])
        event = runner.chat_event(path)
        self.assertEqual(event["result"], "done\nDEV_RESULT: COMPLETE")
        self.assertEqual((event["num_turns"], event["session_id"], event["interventions"]), (2, "s1", 0))
        self.assertIsNone(event["total_cost_usd"])  # no usage in these messages
        self.assertFalse(event["is_error"])

    def test_cost_is_estimated_from_transcript_usage(self):
        usage = {"input_tokens": 1000, "output_tokens": 2000, "cache_creation_input_tokens": 4000,
                 "cache_read_input_tokens": 10000}

        def message(mid, text, model="claude-sonnet-5-5", **extra):
            return {"type": "assistant", "sessionId": "s1", **extra, "message": {
                "id": mid, "model": model, "usage": usage, "content": [{"type": "text", "text": text}]}}

        event = runner.chat_event(write_transcript(self.worktree, [
            user("x"), message("m1", "a"), message("m1", "b"), message("m2", "c"),
            message("m3", "sub agent", isSidechain=True), message("m4", "other", model="gpt-x")]))
        # per message: (1000*3 + 2000*15 + 4000*3.75 + 10000*0.3) / 1e6 = 0.051; m1 counted once, sub-agent included
        self.assertEqual(event["total_cost_usd"], 0.153)
        self.assertEqual(event["num_turns"], 3)

    def test_typed_prompts_after_the_first_are_interventions(self):
        path = write_transcript(self.worktree, [
            user("/dev [HEADLESS] x"), assistant("a", "m1"),
            user("stop, use B"), user("skill body", isMeta=True), assistant("ok\nDEV_RESULT: COMPLETE", "m2"),
            assistant("sub agent chatter", "m3", isSidechain=True),
        ])
        event = runner.chat_event(path)
        self.assertEqual(event["interventions"], 1)
        self.assertEqual(event["result"], "ok\nDEV_RESULT: COMPLETE")

    def test_no_assistant_turn_gives_no_event(self):
        self.assertIsNone(runner.chat_event(write_transcript(self.worktree, [user("hi")])))
        self.assertIsNone(runner.chat_event(self.dir / "missing.jsonl"))

    def test_collect_reads_dev_result_question_and_saves_the_stream_event(self):
        write_transcript(self.worktree, [user("x"), assistant("QUESTION: A or B?\nDEV_RESULT: BLOCKED", "m1")])
        info = runner.collect_chat(self.worktree, self.dir / "log", False)
        self.assertEqual((info["status"], info["question"], info["num_turns"]), ("BLOCKED", "A or B?", 1))
        self.assertEqual(runner.final_result_event(self.dir / "log" / runner.STREAM_LOG)["session_id"], "s1")

    def test_collect_without_transcript_is_incomplete(self):
        info = runner.collect_chat(self.worktree, self.dir / "log", False)
        self.assertEqual((info["status"], info["num_turns"]), ("INCOMPLETE", None))

    def test_collect_api_error_with_limit_text_is_rate_limited(self):
        write_transcript(self.worktree, [user("x"), assistant("Claude AI usage limit reached|1999999999", "m1",
                                                              isApiErrorMessage=True)])
        info = runner.collect_chat(self.worktree, self.dir / "log", False)
        self.assertEqual(info["status"], runner.LIMIT_STATUS)

    def test_timed_out_run_is_never_complete(self):
        write_transcript(self.worktree, [user("x"), assistant("DEV_RESULT: COMPLETE", "m1")])
        self.assertEqual(runner.collect_chat(self.worktree, self.dir / "log", True)["status"], "INCOMPLETE")


class BriefTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.worktree = Path(tmp.name)

    def test_prompt_is_dev_headless_when_the_repo_has_the_skill(self):
        (self.worktree / ".claude" / "skills" / "dev").mkdir(parents=True)
        self.assertTrue(runner.chat_prompt(self.worktree, Path("/b/brief.md")).startswith("/dev [HEADLESS] [DISPATCHER-REVIEW] "))
        self.assertNotIn("unattended", runner.chat_brief(self.worktree, "T", "S", ["Read", "Bash(ls:*)"]))

    def test_prompt_without_the_skill_points_at_the_brief_that_carries_the_contract(self):
        self.assertFalse(runner.chat_prompt(self.worktree, Path("/b/brief.md")).startswith("/dev"))
        brief = runner.chat_brief(self.worktree, "T", "S", ["Read", "Bash(ls:*)"])
        self.assertIn("unattended", brief)
        self.assertIn("- `ls:*`", brief)

    def test_start_args_take_model_mode_and_allowlist_file(self):
        args = runner.chat_start_args(Path("/l/settings.json"), "sonnet")
        self.assertEqual(args, ["--model", "sonnet", "--permission-mode", "dontAsk", "--settings", "/l/settings.json"])
        path = runner.write_chat_settings(Path(tempfile.mkdtemp()) / "s.json", ["Read", "Bash(ls:*)"])
        self.assertEqual(json.loads(path.read_text())["permissions"]["allow"], ["Read", "Bash(ls:*)"])


class ChatWorkerTest(LeadTestBase):
    def setUp(self):
        super().setUp()
        herdr = Path(self.dir / "bin" / "herdr")
        herdr.write_text(FAKE_HERDR_CHAT)
        patcher = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.dir / "claude")})
        patcher.start()
        self.addCleanup(patcher.stop)
        # The chat code stays for the later `venture chat-exec`; spawn refuses it while confinement is on, so
        # these tests, which are about that code, turn the refusal off (see ChatRefusedTest for the refusal).
        refused = mock.patch.object(lead, "CHAT_REFUSED", False)
        refused.start()
        self.addCleanup(refused.stop)
        self.config = replace(self.config, limits=replace(self.config.limits, worker_view="chat"))

    def spawn_chat(self):
        return self.spawned()

    def env(self, **extra):
        return mock.patch.dict(os.environ, extra)

    def test_spawn_starts_an_agent_in_the_tab_and_prompts_it_with_the_brief(self):
        worker = self.spawn_chat()
        self.assertEqual((worker["status"], worker["agent"], worker["model"]), ("running", "ven-14", "sonnet"))
        create, start, prompt = self.herdr_calls()
        self.assertIn("VENTURE_ROLE=worker", create)
        self.assertEqual(start[:7], ["agent", "start", "ven-14", "--kind", "claude", "--pane", "w9:p7"])
        self.assertEqual(start[7], "--")
        self.assertEqual(start[start.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(start[start.index("--model") + 1], "sonnet")
        settings = json.loads(Path(start[start.index("--settings") + 1]).read_text())
        self.assertEqual(settings["permissions"]["allow"], runner.ALLOWED_TOOLS)
        self.assertEqual(prompt[:3], ["agent", "prompt", "ven-14"])
        self.assertIn("/dev [HEADLESS]", prompt[3]) if (Path(worker["clone"]) / ".claude/skills/dev").is_dir() \
            else self.assertIn("brief.md", prompt[3])
        brief = Path(worker["log_dir"], "brief.md").read_text()
        self.assertIn("Do the thing.", brief)
        self.assertIn("Allowed Bash forms:", brief)
        self.assertNotIn("worker-run", json.dumps(self.herdr_calls()))

    def test_failed_start_closes_the_tab_and_registers_nothing_running(self):
        self.prepared()
        with self.env(HERDR_START="fail"), self.assertRaises(lead.LeadError):
            lead.cmd_spawn(self.config, "VEN-14", self.spec)
        self.assertIn(["tab", "close", "w9:t7"], self.herdr_calls())
        self.assertEqual(lead.get_worker("VEN-14")["status"], "prepared")

    def finish(self, entries, age_min=None, wait_any=False, **env):
        """Wait for the chat worker; age_min moves its start that far back (the task limit counts from it)."""
        worker = self.spawn_chat()
        if age_min is not None:
            started = lead.iso(lead.now_utc() - timedelta(minutes=age_min))
            worker = lead.update_worker("VEN-14", started=started)
        write_transcript(Path(worker["clone"]), entries)
        with self.env(**env), mock.patch.object(lead, "CHAT_SETTLE_SEC", 0), \
                mock.patch.object(lead, "WAIT_GRACE_SEC", 5):
            if wait_any:
                return lead.cmd_wait_any(self.config, None), worker
            return lead.cmd_wait(self.config, "VEN-14", 1), worker

    def test_wait_takes_the_result_from_the_transcript_and_writes_run_json(self):
        result, worker = self.finish([user("x"), assistant("all good\nDEV_RESULT: COMPLETE", "m1")])
        self.assertEqual((result["status"], result["num_turns"], result["timed_out"]), ("COMPLETE", 1, False))
        wait = next(c for c in self.herdr_calls() if c[:2] == ["agent", "wait"])
        self.assertAlmostEqual(int(wait[wait.index("--timeout") + 1]), 60_000, delta=3000)  # the caller's minute
        run = json.loads(Path(worker["log_dir"], "run.json").read_text())
        self.assertEqual((run["status"], run["model"], run["result_line"]), ("COMPLETE", "sonnet",
                                                                           "DEV_RESULT: COMPLETE"))
        self.assertEqual(lead.summary(lead.get_worker("VEN-14"))["status"], "COMPLETE")

    def test_blocked_question_comes_from_the_transcript(self):
        result, _ = self.finish([user("x"), assistant("QUESTION: A or B?\nDEV_RESULT: BLOCKED", "m1")])
        self.assertEqual((result["status"], result["question"]), ("BLOCKED", "A or B?"))

    def test_blocked_on_a_dialog_is_blocked_with_the_screen_text(self):
        result, _ = self.finish([user("x"), assistant("let me edit", "m1")], HERDR_STATE="blocked")
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("Allow this tool?", result["question"])
        self.assertNotIn(["agent", "send-keys"], [c[:2] for c in self.herdr_calls()])

    def test_ended_turn_without_result_line_is_incomplete(self):
        result, _ = self.finish([user("x"), assistant("I am done I think", "m1")])
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertIn("DEV_RESULT", result["error"])

    def test_timeout_closes_the_tab_and_keeps_the_work_as_a_stopped_run(self):
        limit = self.config.limits.task_timeout_min
        result, worker = self.finish([user("x"), assistant("still at it", "m1")], age_min=limit + 1,
                                     HERDR_WAIT="timeout", HERDR_STATE="working")
        self.assertEqual((result["status"], result["timed_out"]), ("INCOMPLETE", True))
        self.assertIn(["tab", "close", "w9:t7"], self.herdr_calls())
        message = lead._wip_message(lead.get_worker("VEN-14"))
        self.assertIn("stop reason: timeout", message)
        self.assertIn("still at it", message)

    def test_wait_any_fires_the_timeout_too(self):
        limit = self.config.limits.task_timeout_min
        with mock.patch.object(lead.time, "sleep"):  # the fake herdr's wait ends at once, the poll loop is real
            result, _ = self.finish([user("x"), assistant("still at it", "m1")], age_min=limit + 1, wait_any=True,
                                    HERDR_WAIT="timeout", HERDR_STATE="working")
        self.assertEqual((result["status"], result["timed_out"]), ("INCOMPLETE", True))
        self.assertIn(["tab", "close", "w9:t7"], self.herdr_calls())

    def test_wait_timeout_counts_from_the_worker_start(self):
        limit = self.config.limits.task_timeout_min
        result, _ = self.finish([user("x"), assistant("a", "m1")], age_min=limit - 10,
                                HERDR_WAIT="timeout", HERDR_STATE="working")
        wait = next(c for c in self.herdr_calls() if c[:2] == ["agent", "wait"])
        self.assertLessEqual(int(wait[wait.index("--timeout") + 1]), 60_000)  # the caller's 1 minute, not the limit
        self.assertEqual(result["status"], "running")  # shorter than the limit: keep waiting, tab stays
        self.assertNotIn(["tab", "close", "w9:t7"], self.herdr_calls())
        self.assertFalse(Path(lead.get_worker("VEN-14")["log_dir"], "run.json").exists())

    def test_wait_is_capped_by_what_is_left_of_the_limit(self):
        worker = self.spawn_chat()
        lead.update_worker("VEN-14", started=lead.iso(lead.now_utc() - timedelta(
            minutes=self.config.limits.task_timeout_min - 2)))
        minutes = lead._wait_min(self.config, lead.get_worker("VEN-14"), None)
        self.assertAlmostEqual(minutes, 2, delta=0.1)
        self.assertAlmostEqual(lead._wait_min(self.config, worker, 1), 1, delta=0.1)


    def test_gone_agent_without_result_is_incomplete(self):
        result, _ = self.finish([], HERDR_STATE="gone")
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertIn("gone", result["error"])

    def test_usage_limit_pauses_the_lead(self):
        result, _ = self.finish([user("x"), assistant("Claude AI usage limit reached|1999999999", "m1",
                                                      isApiErrorMessage=True)])
        self.assertEqual(result["status"], runner.LIMIT_STATUS)
        self.assertIsNotNone(lead.active_pause())

    def test_typed_prompt_is_reported_as_an_intervention(self):
        result, _ = self.finish([user("x"), assistant("a", "m1"), user("use B"),
                                 assistant("ok\nDEV_RESULT: COMPLETE", "m2")])
        self.assertEqual((result["status"], result["interventions"]), ("COMPLETE", 1))

    def test_wait_any_finishes_a_chat_worker(self):
        worker = self.spawn_chat()
        write_transcript(Path(worker["clone"]), [user("x"), assistant("DEV_RESULT: COMPLETE", "m1")])
        with mock.patch.object(lead, "CHAT_SETTLE_SEC", 0):
            result = lead.cmd_wait_any(self.config, 1)
        self.assertEqual((result["ref"], result["status"]), ("VEN-14", "COMPLETE"))

    def test_finish_closes_the_tab(self):
        self.finish([user("x"), assistant("DEV_RESULT: COMPLETE", "m1")])
        lead.cmd_finish(self.config, "VEN-14", "Review")
        self.assertIn(["tab", "close", "w9:t7"], self.herdr_calls())


class ChatRefusedTest(LeadTestBase):
    """ORC-38: a chat session does not run under the confined profile, so worker_view = chat is refused."""

    def setUp(self):
        super().setUp()
        self.config = replace(self.config, limits=replace(self.config.limits, worker_view="chat"))

    def test_spawn_says_why_in_one_line_and_runs_the_worker_in_stream_view(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            worker = self.spawned()
        lines = err.getvalue().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("worker_view", lines[0])
        self.assertIn("refused", lines[0])
        self.assertIn("confined", lines[0])
        self.assertNotIn("agent", worker)
        calls = self.herdr_calls()
        self.assertEqual([call[:2] for call in calls], [["tab", "create"], ["pane", "run"]])
        self.assertIn("worker-run --ref VEN-14", calls[1][3])

    def test_stream_view_prints_nothing(self):
        config = replace(self.config, limits=replace(self.config.limits, worker_view="stream"))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(lead._worker_view(config), "stream")
        self.assertEqual(err.getvalue(), "")

    def test_the_chat_start_itself_refuses(self):
        worker = self.prepared()
        with self.assertRaises(lead.LeadError):
            lead._start_chat(self.config, worker, Path(worker["log_dir"]), "w9:p7", "w9:t7")
        self.assertEqual(self.herdr_calls(), [])


if __name__ == "__main__":
    unittest.main()
