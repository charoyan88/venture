import contextlib
import csv
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from orchestrator import lead, report, runner
from orchestrator.cli import main
from orchestrator.config import ConfigError, from_dict
from orchestrator.tests.test_gate import GatePatchedBase
from orchestrator.tests.test_lead import LeadTestBase
from orchestrator.tests.test_runner import git

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)
FAR = "2100-01-01T00:00:00+00:00"  # the fake's epoch 4102444800


class LimitMessageTest(unittest.TestCase):
    def test_errored_results_with_limit_text(self):
        for text in ("Claude AI usage limit reached|1761580800", "You've hit your limit · resets 3pm",
                     "5-hour limit reached ∙ resets 8pm", "API Error: 429 rate_limit_error"):
            self.assertEqual(runner.limit_message({"is_error": True, "result": text}), text)

    def test_status_429_without_text(self):
        self.assertEqual(runner.limit_message({"is_error": True, "api_error_status": 429}), "API error 429")

    def test_successful_or_other_errors_are_not_limits(self):
        self.assertIsNone(runner.limit_message({"is_error": False, "result": "usage limit reached"}))
        self.assertIsNone(runner.limit_message({"is_error": True, "result": "API Error: 500"}))
        self.assertIsNone(runner.limit_message({"is_error": True, "result": "usage limit reached " + "x" * 2000}))

    def test_process_failure_text(self):
        self.assertEqual(runner.limit_message(None, "usage limit reached"), "usage limit reached")
        self.assertIsNone(runner.limit_message(None, "segfault"))
        self.assertIsNone(runner.limit_message(None, ""))


class ParseResetTest(unittest.TestCase):
    def parsed(self, text):
        return runner.parse_limit_reset(text, NOW)

    def test_epoch(self):
        self.assertEqual(self.parsed("usage limit reached|4102444800"), FAR)

    def test_iso(self):
        self.assertEqual(self.parsed("resets 2026-10-30T15:00:00Z"), "2026-10-30T15:00:00+00:00")
        self.assertEqual(self.parsed("resets 2026-10-30T18:00:00+03:00"), "2026-10-30T15:00:00+00:00")

    def test_clock_time_today_tomorrow_and_zone(self):
        self.assertEqual(self.parsed("limit reached ∙ resets 3pm (UTC)"), "2026-10-30T15:00:00+00:00")
        self.assertEqual(self.parsed("resets at 3:30pm (UTC)"), "2026-10-30T15:30:00+00:00")
        self.assertEqual(self.parsed("resets at 15:00 (UTC)"), "2026-10-30T15:00:00+00:00")
        self.assertEqual(self.parsed("resets 9am (UTC)"), "2026-10-31T09:00:00+00:00")
        self.assertEqual(self.parsed("resets 12am (UTC)"), "2026-10-31T00:00:00+00:00")
        self.assertEqual(self.parsed("resets 4pm (Europe/Moscow)"), "2026-10-30T13:00:00+00:00")
        self.assertEqual(self.parsed("resets 3pm (No/Such)"), self.parsed("resets 3pm"))  # local time

    def test_date(self):
        self.assertEqual(self.parsed("Weekly limit reached ∙ resets Nov 2 at 10am (UTC)"), "2026-11-02T10:00:00+00:00")
        self.assertEqual(self.parsed("resets Jan 2 at 10am (UTC)"), "2027-01-02T10:00:00+00:00")

    def test_absent_unreadable_or_past_is_none(self):
        for text in ("You've hit your limit", "resets soon", "resets Foo 2 at 10am", "resets Feb 31 at 10am (UTC)",
                     "resets 2026-10-30T11:00:00Z", "usage limit reached|1000000000", "resets 25:00 (UTC)"):
            self.assertIsNone(self.parsed(text), text)


class WorkerLimitTest(LeadTestBase):
    def test_limit_returns_rate_limited_and_writes_pause(self):
        self.worker_ran(mode="limit")
        result = lead.cmd_wait(self.config, "VEN-14")
        self.assertEqual((result["status"], result["resets_at"]), ("RATE_LIMITED", FAR))
        pause = json.loads(lead.pause_path().read_text())
        self.assertEqual((pause["until"], pause["source"]), (FAR, "worker VEN-14"))

    def test_no_reset_time_pauses_for_an_hour(self):
        self.worker_ran(mode="limit-no-time")
        until = datetime.fromisoformat(lead.active_pause()["until"])
        self.assertAlmostEqual((until - lead.now_utc()).total_seconds(), 3600, delta=30)

    def test_limit_on_stderr_of_a_failed_process(self):
        self.worker_ran(mode="limit-stderr")
        self.assertEqual(lead.cmd_wait(self.config, "VEN-14")["status"], "RATE_LIMITED")

    def test_worker_writing_about_limits_is_not_a_limit(self):
        self.worker_ran(mode="talks-about-limits")
        self.assertEqual(lead.cmd_wait(self.config, "VEN-14")["status"], "COMPLETE")
        self.assertIsNone(lead.active_pause())

    def test_other_error_is_incomplete_without_pause(self):
        self.worker_ran(mode="other-error")
        self.assertEqual(lead.cmd_wait(self.config, "VEN-14")["status"], "INCOMPLETE")
        self.assertIsNone(lead.active_pause())

    def test_later_pause_is_not_shortened(self):
        lead.set_pause(FAR, "worker VEN-1")
        lead.set_pause(None, "worker VEN-2")
        self.assertEqual(lead.active_pause()["source"], "worker VEN-1")

    def test_ready_outcome_lets_the_task_start_again(self):
        self.worker_ran(mode="limit")
        out = lead.cmd_finish(self.config, "VEN-14", "Ready")
        self.assertIsNone(out["branch"])
        self.assertEqual(git(self.repo, "branch", "--list", "task/VEN-14-*"), "")
        lead.pause_path().unlink()
        self.assertEqual(self.prepared()["status"], "prepared")

    def test_ready_outcome_keeps_commits_and_uncommitted_work(self):
        self.prepared()
        worker = lead.get_worker("VEN-14")
        wt = Path(worker["clone"])  # a worker's own commits are not taken, its files are
        (wt / "done.txt").write_text("x\n")
        git(wt, "add", "done.txt")
        git(wt, "commit", "-qm", "partial")
        (wt / "wip.txt").write_text("y\n")
        out = lead.cmd_finish(self.config, "VEN-14", "Ready")
        self.assertEqual(out["branch"], "task/VEN-14-smoke-add-line")
        self.assertEqual(git(self.repo, "show", f"{out['branch']}:done.txt"), "x")
        self.assertEqual(git(self.repo, "show", f"{out['branch']}:wip.txt"), "y")
        self.assertIn("wip.txt", (Path(worker["log_dir"]) / "uncommitted.patch").read_text())
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s", out["branch"]), "VEN-14: WIP (crash)")

    def test_lead_log_records_the_leads_own_limit(self):
        line = json.dumps({"type": "result", "is_error": True, "result": "usage limit reached|4102444800"})
        with contextlib.redirect_stdout(io.StringIO()):
            lead.cmd_lead_log(iter(["not json\n", json.dumps({"type": "user"}) + "\n", line + "\n"]))
        self.assertEqual(lead.active_pause()["source"], "lead")


class PauseHoldTest(LeadTestBase):
    def test_branch_refuses_during_pause_and_leaves_nothing(self):
        lead.set_pause(FAR, "test")
        out = self.prepared()
        self.assertEqual((out["ok"], out["reason"], out["until"]), (False, "paused", FAR))
        self.assertEqual(lead.load_registry()["workers"], {})
        self.assertEqual(git(self.repo, "branch", "--list", "task/*"), "")

    def test_spawn_refuses_during_pause(self):
        self.prepared()
        lead.set_pause(FAR, "test")
        out = lead.cmd_spawn(self.config, "VEN-14", self.spec)
        self.assertEqual((out["ok"], out["reason"]), (False, "paused"))
        self.assertEqual(self.herdr_calls(), [])

    def test_workers_reports_no_slots_during_pause(self):
        lead.set_pause(FAR, "test")
        out = lead.cmd_workers(self.config)
        self.assertEqual((out["free_slots"], out["hold"]["reason"]), (0, "paused"))

    def test_expired_pause_holds_nothing(self):
        lead._write_json(lead.pause_path(), {"until": lead.iso(lead.now_utc() - timedelta(seconds=1))})
        self.assertIsNone(lead.hold(self.config))
        self.assertEqual(self.prepared()["status"], "prepared")

    def test_broken_pause_file_holds_nothing(self):
        lead.pause_path().write_text("{oops")
        self.assertIsNone(lead.active_pause())


class DayLimitTest(LeadTestBase):
    def setUp(self):
        super().setUp()
        self.config.limits.max_runs_per_day = 2

    def log(self, count, at=None):
        for n in range(count):
            report.append_run(self.config.log_dir, f"VEN-{n}", "dev", 1, 1, 1, "Review", at=at)

    def test_below_limit_runs(self):
        self.log(1)
        self.assertEqual(self.prepared()["status"], "prepared")

    def test_at_limit_refuses(self):
        self.log(2)
        out = self.prepared()
        self.assertEqual((out["ok"], out["reason"], out["runs_today"]), (False, "day_limit", 2))
        self.assertEqual(lead.cmd_workers(self.config)["free_slots"], 0)

    def test_running_worker_counts_before_it_has_a_row(self):
        self.config.limits.max_parallel = 5
        self.log(1)
        self.prepared("VEN-14")
        out = lead.cmd_branch(self.config, "VEN-15", "Other", "venture/ii")
        self.assertEqual(out["reason"], "day_limit")

    def test_yesterday_does_not_count(self):
        self.log(2, at=lead.now_utc() - timedelta(days=1))
        self.assertEqual(self.prepared()["status"], "prepared")

    def test_finished_runs_add_up_to_the_limit(self):
        for ref in ("VEN-14", "VEN-15"):
            self.worker_ran(ref)
            lead.cmd_finish(self.config, ref, "Review")
        self.assertEqual(self.prepared("VEN-16")["reason"], "day_limit")

    def test_max_parallel(self):
        self.config.limits.max_parallel = 1
        self.prepared("VEN-14")
        out = lead.cmd_branch(self.config, "VEN-15", "Other", "venture/ii")
        self.assertEqual((out["ok"], out["reason"]), (False, "no_slot"))
        self.assertNotIn("VEN-15", lead.load_registry()["workers"])


class GateHoldTest(GatePatchedBase):
    def test_pause_beats_every_signal_and_spends_nothing(self):
        lead.set_pause(FAR, "test")
        lead.update_worker("VEN-14", status="running")
        (self.state / "WAKE").touch()
        self.board_due()
        result = lead.cmd_gate(self.config)
        self.assertEqual(result["decision"], "wait")
        self.assertIn("paused until", result["reason"])
        self.assertEqual(self.claude_calls(), [])

    def test_expired_pause_checks_the_board_at_once(self):
        lead._write_json(lead.pause_path(), {"until": lead.iso(lead.now_utc() - timedelta(seconds=1))})
        lead.save_gate({**lead.load_gate(), "board_checked": lead.iso()})  # just checked: not due by the timer
        self.answer("READY: VEN-1 REVIEW: - GOALS: - FINDINGS: -")
        self.assertEqual(lead.cmd_gate(self.config)["signal"], "board")
        self.assertEqual(lead.load_gate()["pause_seen"], json.loads(lead.pause_path().read_text())["until"])
        self.assertTrue(lead.pause_path().exists())  # shared with the other instances: never deleted here

    def test_day_limit_waits_and_spends_nothing(self):
        self.config.limits.max_runs_per_day = 1
        report.append_run(self.config.log_dir, "VEN-1", "dev", 1, 1, 1, "Review")
        self.board_due()
        self.merge_to_main()
        self.assertIn("max_runs_per_day", lead.cmd_gate(self.config)["reason"])
        self.assertEqual(self.claude_calls(), [])

    def test_day_limit_still_lets_a_running_worker_be_handled(self):
        self.config.limits.max_runs_per_day = 1
        lead.update_worker("VEN-14", status="running")
        self.assertEqual(lead.cmd_gate(self.config)["signal"], "workers")


class RunsCsvTest(LeadTestBase):
    def rows(self):
        return list(csv.DictReader((self.config.log_dir / "runs.csv").read_text().splitlines()))

    def test_finish_writes_a_row(self):
        self.worker_ran()
        lead.cmd_finish(self.config, "VEN-14", "Review")
        row = self.rows()[0]
        self.assertEqual(list(row), report.FIELDS)
        self.assertEqual((row["ref"], row["stage"], row["turns"], row["cost_usd"], row["outcome"]),
                         ("VEN-14", "dev", "7", "0.42", "Review"))
        self.assertGreaterEqual(float(row["duration_sec"]), 0)
        self.assertTrue(datetime.fromisoformat(row["date"]).tzinfo)

    def test_finish_takes_the_model_from_run_json_not_from_the_config(self):
        self.config.limits.worker_model = "w-model"
        self.worker_ran()
        self.config.limits.worker_model = "changed-later"
        lead.cmd_finish(self.config, "VEN-14", "Review")
        self.assertEqual(self.rows()[0]["model"], "w-model")

    def test_worker_pane_run_uses_the_worker_model(self):
        self.config.limits.worker_model = "w-model"
        self.worker_ran()
        argv = json.loads(self.record.read_text())["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "w-model")

    def test_stage_is_recorded(self):
        self.worker_ran()
        lead.cmd_finish(self.config, "VEN-14", "Review", "fix")
        self.assertEqual(self.rows()[0]["stage"], "fix")

    def test_crashed_worker_has_a_row_with_blanks(self):
        self.spawned()
        lead.cmd_finish(self.config, "VEN-14", "Blocked")
        row = self.rows()[0]
        self.assertEqual((row["duration_sec"], row["turns"], row["cost_usd"], row["outcome"]), ("", "", "", "Blocked"))

    def test_task_never_spawned_is_not_a_run(self):
        self.prepared()
        lead.cmd_finish(self.config, "VEN-14", "Ready")
        self.assertFalse((self.config.log_dir / "runs.csv").exists())


class ReportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.logs = Path(tmp.name)

    def add(self, ref, duration, cost, outcome, stage="dev", at=NOW):
        report.append_run(self.logs, ref, stage, duration, 5, cost, outcome, at=at)

    def test_summary(self):
        self.add("VEN-1", 600, 1.0, "Review")
        self.add("VEN-1", 300, 0.5, "Review", stage="fix")  # one task: 900 s, $1.50
        self.add("VEN-2", 60, 3.0, "Blocked")
        self.add("VEN-3", 120, 0.1, "Ready")  # back in the queue: not decided
        self.add("VEN-4", 1200, 2.0, "Review", at=NOW - timedelta(days=8))  # outside the window
        stats = report.summarize(self.logs, 7, NOW)
        self.assertEqual((stats["runs"], stats["tasks_closed"]), (4, 1))
        self.assertAlmostEqual(stats["blocked_share"], 1 / 3)
        self.assertEqual(stats["median_cost_usd"], 1.5)
        self.assertEqual(stats["median_duration_sec"], 120)

    def test_merge_row_closes_a_task_and_is_not_a_run(self):
        self.add("VEN-1", 60, 1.0, "Blocked")
        self.add("VEN-1", None, None, "Done", stage="merge")
        self.add("VEN-2", None, None, "Blocked", stage="merge")  # the stage decides, whatever the outcome
        stats = report.summarize(self.logs, 7, NOW)
        self.assertEqual(stats["tasks_closed"], 1)
        self.assertEqual((stats["runs"], stats["decided_runs"], stats["blocked_runs"]), (1, 1, 1))
        self.assertEqual(stats["blocked_share"], 1)
        self.assertEqual(report.runs_today(self.logs, NOW), 1)

    def test_review_rows_are_not_runs_but_their_cost_counts(self):
        self.add("VEN-1", 600, 1.0, "Review")
        self.add("VEN-1", 30, 0.25, "BLOCK", stage="review")
        self.add("VEN-1", 30, 0.25, "NO_VERDICT", stage="review")
        stats = report.summarize(self.logs, 7, NOW)
        self.assertEqual((stats["runs"], stats["decided_runs"], stats["blocked_runs"]), (1, 1, 0))
        self.assertEqual(stats["median_cost_usd"], 1.5)
        self.assertEqual(report.runs_today(self.logs, NOW), 1)

    def test_plan_rows_are_not_runs_but_their_cost_counts(self):
        self.add("VEN-1", 600, 1.0, "Review")
        self.add("VEN-9", 100, 2.0, "planned", stage="plan")
        self.add("VEN-9", 200, 1.0, "Blocked", stage="plan")
        stats = report.summarize(self.logs, 7, NOW)
        self.assertEqual((stats["runs"], stats["decided_runs"], stats["blocked_runs"]), (1, 1, 0))
        self.assertEqual(report.runs_today(self.logs, NOW), 1)
        self.assertEqual(stats["median_cost_usd"], 2.0)  # tasks cost 1.0 and 3.0
        self.assertEqual(stats["median_duration_sec"], 450)  # 600 s and 300 s

    def test_plan_stage_is_a_known_stage_of_finish(self):
        from orchestrator.cli import build_parser
        args = build_parser().parse_args(["finish", "--ref", "VEN-1", "--outcome", "Review", "--stage", "plan"])
        self.assertEqual(args.stage, "plan")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            build_parser().parse_args(["finish", "--ref", "VEN-1", "--outcome", "Review", "--stage", "bogus"])

    def test_fixed_row_does_not_close_a_task(self):
        self.add("VEN-1", 60, 0.5, "FIXED", stage="fix")
        stats = report.summarize(self.logs, 7, NOW)
        self.assertEqual((stats["runs"], stats["tasks_closed"]), (1, 0))

    OLD_CSV = (b"date,ref,stage,duration_sec,turns,cost_usd,outcome\r\n"
               b"2026-10-30T11:00:00+00:00,VEN-1,dev,600,5,1.5,Review\r\n")
    HEADER = b"date,ref,stage,duration_sec,turns,cost_usd,outcome,model\r\n"

    def append(self, ref):
        report.append_run(self.logs, ref, "dev", 60, 5, 0.5, "Review", at=NOW, model="opus")

    def test_old_file_gets_the_new_header_once_and_its_rows_stay_aligned(self):
        path = report.runs_path(self.logs)
        path.write_bytes(self.OLD_CSV)
        self.append("VEN-2")
        self.append("VEN-3")
        self.assertEqual(path.read_bytes(), self.HEADER
                         + b"2026-10-30T11:00:00+00:00,VEN-1,dev,600,5,1.5,Review,\r\n"
                         + b"2026-10-30T12:00:00+00:00,VEN-2,dev,60,5,0.5,Review,opus\r\n"
                         + b"2026-10-30T12:00:00+00:00,VEN-3,dev,60,5,0.5,Review,opus\r\n")
        self.assertEqual(os.listdir(self.logs), ["runs.csv"])  # no temp file left
        self.assertEqual([(row["cost_usd"], row["model"]) for row in report.load_runs(self.logs)],
                         [("1.5", ""), ("0.5", "opus"), ("0.5", "opus")])

    def test_current_file_is_not_rewritten(self):
        path = report.runs_path(self.logs)
        current = b"date,ref,stage,duration_sec,turns,cost_usd,outcome,model\nx,VEN-1,dev,1,1,1,Review,opus\n"
        path.write_bytes(current)  # \n endings: a rewrite through csv would turn them into \r\n
        inode = path.stat().st_ino
        self.append("VEN-2")
        self.assertTrue(path.read_bytes().startswith(current))
        self.assertEqual(path.stat().st_ino, inode)

    def test_empty_file_ends_with_a_header(self):
        path = report.runs_path(self.logs)
        path.touch()
        self.append("VEN-2")
        self.assertEqual(path.read_bytes(),
                         self.HEADER + b"2026-10-30T12:00:00+00:00,VEN-2,dev,60,5,0.5,Review,opus\r\n")

    def test_no_runs(self):
        stats = report.summarize(self.logs, 7, NOW)
        self.assertEqual((stats["runs"], stats["blocked_share"], stats["median_cost_usd"]), (0, None, None))
        self.assertIn("median cost:     n/a", report.format_summary(stats))

    def test_blank_values_and_broken_dates_are_skipped(self):
        self.add("VEN-1", None, None, "Blocked")
        with report.runs_path(self.logs).open("a") as fh:
            fh.write("garbage,VEN-2,dev,1,1,1,Review\n")
        stats = report.summarize(self.logs, 7, NOW)
        self.assertEqual((stats["runs"], stats["median_duration_sec"]), (1, None))

    def test_cli(self):
        self.add("VEN-1", 600, 1.25, "Review", at=datetime.now(timezone.utc))
        cfg = self.logs / "c.toml"
        cfg.write_text(f'[paths]\nlog_dir = "{self.logs}"\n')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--config", str(cfg), "report", "--days", "7"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        for line in ("last 7 days", "tasks closed:    1", "blocked share:   0% (0 of 1 runs)",
                     "median cost:     $1.25 per task", "median duration: 10.0 min per task"):
            self.assertIn(line, text)

    def run_json(self, ref, stamp, data):
        path = self.logs / ref / stamp / "run.json"
        path.parent.mkdir(parents=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")

    def test_denials_are_totalled_by_tool_over_the_window(self):
        self.run_json("VEN-1", "20261030T100000Z", {"status": "COMPLETE", "denials": {"Bash": 2, "Read": 1}})
        self.run_json("VEN-2", "20261029T100000Z", {"status": "COMPLETE", "denials": {"Bash": 1}})
        self.run_json("VEN-3", "20261001T100000Z", {"status": "COMPLETE", "denials": {"Bash": 9}})  # outside
        self.run_json("VEN-4", "20261030T090000Z", {"status": "COMPLETE"})  # an older run: no field
        self.run_json("VEN-5", "20261030T090000Z", "not json")
        self.run_json("VEN-6", "20261030T090000Z", {"denials": ["Bash"]})
        self.run_json("VEN-7", "20261030T090000Z", {"denials": {"Edit": "x", "Write": -1, "Glob": True}})
        stats = report.summarize(self.logs, 7, NOW)
        self.assertEqual(stats["denials"], {"Bash": 3, "Read": 1})
        self.assertIn("denied calls:    Bash 3, Read 1 (dev runs)", report.format_summary(stats))

    def test_no_denials(self):
        self.add("VEN-1", 600, 1.0, "Review")
        self.run_json("VEN-1", "20261030T100000Z", {"status": "COMPLETE"})
        stats = report.summarize(self.logs, 7, NOW)
        self.assertEqual(stats["denials"], {})
        self.assertIn("denied calls:    none (dev runs)", report.format_summary(stats))
        self.assertEqual(report.format_summary({k: v for k, v in stats.items() if k != "denials"})[-1],
                         "denied calls:    none (dev runs)")

    def test_safe_tool_name_and_run_json_keys_are_sanitized(self):
        self.assertEqual(report.safe_tool_name("mcp__srv__tool"), "mcp__srv__tool")
        self.run_json("VEN-1", "20261030T100000Z", {"denials": {"Ba\x1b[2Jsh\nx": 1, "mcp__srv__tool": 2}})
        stats = report.summarize(self.logs, 7, NOW)
        self.assertEqual(stats["denials"], {"Ba??2Jsh?x": 1, "mcp__srv__tool": 2})
        self.assertNotIn("\x1b", "\n".join(report.format_summary(stats)))

    def test_lead_summary_does_not_show_denials(self):
        log_dir = self.logs / "VEN-1" / "20261030T100000Z"
        log_dir.mkdir(parents=True)
        (log_dir / "run.json").write_text(json.dumps({"status": "COMPLETE", "denials": {"Bash": 2}}))
        out = lead.summary({"ref": "VEN-1", "log_dir": str(log_dir)})
        self.assertEqual(out["status"], "COMPLETE")
        self.assertNotIn("denials", out)

    def test_cli_prints_the_denial_totals(self):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.run_json("VEN-1", stamp, {"denials": {"Bash": 2, "Read": 1}})
        cfg = self.logs / "c.toml"
        cfg.write_text(f'[paths]\nlog_dir = "{self.logs}"\n')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["--config", str(cfg), "report", "--days", "7"]), 0)
        self.assertIn("denied calls:    Bash 2, Read 1 (dev runs)", out.getvalue())

    def test_cli_rejects_bad_days(self):
        cfg = self.logs / "c.toml"
        cfg.write_text("")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--config", str(cfg), "report", "--days", "0"]), 2)


class ReposToolsTest(LeadTestBase):
    def test_parsed_and_found_by_path(self):
        config = from_dict({"repos": {"a/b": str(self.repo)}, "repos_tools": {"a/b": ["Bash(ruff check:*)"]}})
        self.assertEqual(config.extra_tools(self.repo), ["Bash(ruff check:*)"])
        self.assertEqual(config.extra_tools(self.dir), [])

    def test_validation(self):
        repos = {"repos": {"a/b": "/x"}}
        for tools in ({"c/d": ["Bash(x:*)"]}, {"a/b": "Bash(x:*)"}, {"a/b": ["Write"]}, {"a/b": [1]}, {"a/b": ["Bash()"]}):
            with self.subTest(tools), self.assertRaises(ConfigError):
                from_dict({**repos, "repos_tools": tools})

    def test_worker_gets_the_extra_rules(self):
        self.config.repos_tools = {"venture/ii": ["Bash(ruff check:*)"]}
        self.worker_ran()
        argv = json.loads(self.record.read_text())["argv"]
        allowed = json.loads(Path(argv[argv.index("--settings") + 1]).read_text())["permissions"]["allow"]
        clone = json.loads(self.record.read_text())["cwd"]  # the clone the worker ran in (gone after its run)
        self.assertEqual(allowed, [*runner.ALLOWED_TOOLS, "Bash(ruff check:*)", runner.scoped_rule("Edit", clone)])

    def test_no_extra_rules_by_default(self):
        self.worker_ran()
        argv = json.loads(self.record.read_text())["argv"]
        allowed = json.loads(Path(argv[argv.index("--settings") + 1]).read_text())["permissions"]["allow"]
        self.assertNotIn("Bash(ruff check:*)", allowed)


if __name__ == "__main__":
    unittest.main()
