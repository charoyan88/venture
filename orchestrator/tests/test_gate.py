import contextlib
import csv
import io
import json
import os
import re
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from orchestrator import board, board_schema, lead, planner
from orchestrator.cli import main
from orchestrator.config import Automerge
from orchestrator.tests.test_board import OTHER, PR, make_board, mk_epic, mk_task
from orchestrator.tests.test_lead import LeadTestBase
from orchestrator.tests.test_parallel import REPO, ParallelBase
from orchestrator.tests.test_planner import FakeBoard
from orchestrator.tests.test_runner import git

# Fake claude: records argv, cwd and role. The gate starts no model, so an empty record proves it.
FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_RECORD"], "a") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "role": os.environ.get("VENTURE_ROLE")}) + "\n")
print(json.dumps({"type": "result", "is_error": False, "result": ""}))
'''

ANSWER_RE = re.compile(r"READY: (\S+) REVIEW: (\S+) GOALS: (\S+) FINDINGS: (\S+)")


def parse_answer(answer):
    """The four lists of a line like `READY: VEN-1 REVIEW: - GOALS: - FINDINGS: o/r` (sorted; None for no board)."""
    match = ANSWER_RE.fullmatch(answer.strip())
    if not match:
        return None
    ready, review, goals, repos = ([] if items == "-" else items.split(",") for items in match.groups())
    return {"ready": sorted(set(ready)), "review": sorted(set(review)),
            "goals": sorted(set(goals)), "findings": sorted(set(repos))}


NONE = "GOALS: - FINDINGS: -"  # the planner half of the answer when the board has no goals and no findings
HELD_ANSWER = f"READY: VEN-1,VEN-2 REVIEW: VEN-30 {NONE}"
HELD_BOARD = {"ready": ["VEN-1", "VEN-2"], "review": ["VEN-30"]}
OPEN_PR = {"number": 7, "head": "task/VEN-30-x", "sha": "1", "state": "open"}


class GateTestBase(LeadTestBase):
    def setUp(self):
        super().setUp()
        (self.dir / "bin" / "claude").write_text(FAKE_CLAUDE)
        # A quiet baseline: the board was just checked and main is remembered.
        lead.cmd_lead_start(self.config)

    def answer(self, text):
        """The gate's look at the board gives the lists of this line; a line that is no board is a BoardError."""
        lists = parse_answer(text)
        if lists is None:
            patcher = mock.patch.object(board, "gate_lists", side_effect=board.BoardError(f"not a board: {text}"))
        else:
            patcher = mock.patch.object(board, "gate_lists", return_value=lists)
        patcher.start()
        self.addCleanup(patcher.stop)

    def board_due(self):
        state = lead.load_gate()
        state["board_checked"] = lead.iso(lead.now_utc() - timedelta(minutes=self.config.limits.idle_board_check_min))
        lead.save_gate(state)

    def merge_to_main(self):
        seed = self.dir / "seed"
        (seed / "new.txt").write_text("x\n")
        git(seed, "add", "new.txt")
        git(seed, "commit", "-qm", "merged")
        git(seed, "push", "-q", "origin", "HEAD:main")

    def claude_calls(self):
        if not self.record.exists():
            return []
        return [json.loads(line) for line in self.record.read_text().splitlines()]

    def runs(self):
        path = self.state / "runs.csv"
        return list(csv.DictReader(path.read_text().splitlines())) if path.exists() else []


class GatePatchedBase(GateTestBase):
    """The gate's look at the board answers from `self.answer` (an empty board until a test sets another)."""

    def setUp(self):
        super().setUp()
        self.answer(f"READY: - REVIEW: - {NONE}")


class GateSignalsTest(GateTestBase):
    def test_nothing_is_wait_and_spends_nothing(self):
        result = lead.cmd_gate(self.config)
        self.assertEqual(result["decision"], "wait")
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(self.runs(), [])

    def test_registry_entry_starts(self):
        lead.update_worker("VEN-14", status="running")
        self.assertEqual(lead.cmd_gate(self.config)["signal"], "workers")

    def test_open_handoff_starts(self):
        (self.state / "lead-journal.md").write_text("# j\n\n## Handoff\nVEN-14 waits\n")
        self.assertEqual(lead.cmd_gate(self.config)["signal"], "handoff")

    def test_closed_handoff_is_not_work(self):
        (self.state / "lead-journal.md").write_text("## Handoff (closed 2026-10-30)\nold\n\n## Lasting notes\n")
        self.assertEqual(lead.cmd_gate(self.config)["decision"], "wait")

    def test_handoff_that_merely_mentions_closed_is_still_open(self):
        (self.state / "lead-journal.md").write_text("# j\n\n## Handoff: closed ORC-5, VEN-14 waits\nnext\n")
        self.assertEqual(lead.cmd_gate(self.config)["signal"], "handoff")

    def test_wake_starts_and_lead_start_removes_it(self):
        (self.state / "WAKE").touch()
        self.assertEqual(lead.cmd_gate(self.config)["signal"], "wake")
        self.assertTrue((self.state / "WAKE").exists())  # the gate only reads; the start consumes it
        lead.cmd_lead_start(self.config)
        self.assertFalse((self.state / "WAKE").exists())

    def test_main_change_starts_then_quiet_after_lead_start(self):
        self.merge_to_main()
        result = lead.cmd_gate(self.config)
        self.assertEqual((result["decision"], result["signal"]), ("start", "main"))
        self.assertIn("venture/ii", result["reason"])
        self.assertEqual(self.claude_calls(), [])
        lead.cmd_lead_start(self.config)
        self.assertEqual(lead.cmd_gate(self.config)["decision"], "wait")

    def test_base_branch_change_names_the_repo_and_its_base(self):
        seed = self.dir / "seed"
        git(seed, "push", "-q", "origin", "HEAD:dev")
        self.config.repos_base_branch = {"venture/ii": "dev"}
        lead.cmd_lead_start(self.config)  # remembers dev's head as the baseline
        self.assertEqual(lead.cmd_gate(self.config)["decision"], "wait")
        self.merge_to_main()  # main moving is not this repo's signal any more
        self.assertEqual(lead.cmd_gate(self.config)["decision"], "wait")
        (seed / "dev.txt").write_text("x\n")
        git(seed, "add", "dev.txt")
        git(seed, "commit", "-qm", "merged into dev")
        git(seed, "push", "-q", "origin", "HEAD:dev")
        result = lead.cmd_gate(self.config)
        self.assertEqual((result["decision"], result["signal"]), ("start", "main"))
        self.assertEqual(result["reason"], "base branch changed: venture/ii (dev)")

    def test_first_sight_of_a_repo_is_a_baseline_not_a_change(self):
        lead.save_gate({"board_checked": lead.iso()})
        self.assertEqual(lead.cmd_gate(self.config)["decision"], "wait")
        self.merge_to_main()
        self.assertEqual(lead.cmd_gate(self.config)["signal"], "main")

    def test_unreachable_repo_is_skipped(self):
        git(self.repo, "remote", "set-url", "origin", str(self.dir / "gone.git"))
        self.assertEqual(lead.cmd_gate(self.config)["decision"], "wait")

    def test_signals_are_checked_cheapest_first(self):
        lead.update_worker("VEN-14", status="running")
        (self.state / "WAKE").touch()
        self.merge_to_main()
        self.board_due()
        self.assertEqual(lead.cmd_gate(self.config)["signal"], "workers")
        self.assertEqual(self.claude_calls(), [])


class GateBoardTest(GatePatchedBase):
    def test_not_due_means_no_check(self):
        self.answer(f"READY: VEN-1,VEN-2 REVIEW: - {NONE}")
        self.assertEqual(lead.cmd_gate(self.config)["decision"], "wait")
        self.assertEqual(self.claude_calls(), [])

    def test_ready_tasks_start(self):
        self.board_due()
        self.answer(f"READY: VEN-1,VEN-2 REVIEW: - {NONE}")
        result = lead.cmd_gate(self.config)
        self.assertEqual((result["decision"], result["signal"]), ("start", "board"))
        row = self.runs()[-1]
        self.assertEqual((row["event"], row["status"], row["cost_usd"], row["context_tokens"]),
                         ("gate", "READY: 2", "", ""))

    def test_zero_ready_waits_and_resets_the_timer(self):
        self.board_due()
        self.assertEqual(lead.cmd_gate(self.config)["decision"], "wait")
        self.assertEqual(lead.cmd_gate(self.config)["decision"], "wait")
        gate_rows = [row for row in self.runs() if row["event"] == "gate"]
        self.assertEqual([row["status"] for row in gate_rows], ["READY: 0"])  # one check ran; the second call was not due

    def test_a_board_that_cannot_be_read_waits_and_is_logged(self):
        self.answer("There are 3 ready tasks")
        self.board_due()
        self.assertEqual(lead.cmd_gate(self.config)["decision"], "wait")
        self.assertEqual(self.runs()[-1]["status"], "error")
        self.assertTrue(self.runs()[-1]["detail"])

    def test_third_error_in_a_row_starts_the_lead(self):
        self.answer("garbage")
        decisions = []
        for _ in range(3):
            self.board_due()
            decisions.append(lead.cmd_gate(self.config))
        self.assertEqual([d["decision"] for d in decisions], ["wait", "wait", "start"])
        self.assertEqual(decisions[-1]["signal"], "board_errors")

    def test_good_answer_clears_the_error_streak(self):
        self.answer("garbage")
        self.board_due()
        lead.cmd_gate(self.config)
        self.board_due()
        lead.cmd_gate(self.config)
        with mock.patch.object(board, "gate_lists",
                               return_value={"ready": [], "review": [], "goals": [], "findings": []}):
            self.board_due()
            lead.cmd_gate(self.config)
        self.board_due()
        self.assertEqual(lead.cmd_gate(self.config)["decision"], "wait")

    def test_lead_start_counts_as_a_board_check_and_clears_errors(self):
        self.answer("garbage")
        self.board_due()
        lead.cmd_gate(self.config)
        lead.cmd_lead_start(self.config)
        state = lead.load_gate()
        self.assertEqual(state["board_errors"], 0)
        self.assertEqual(lead.cmd_gate(self.config)["decision"], "wait")
        self.assertEqual(self.claude_calls(), [])


class GatePlannerTest(GatePatchedBase):
    REPO = "owner/repo"

    def check(self, goals="-", findings="-", ready="-"):
        self.answer(f"READY: {ready} REVIEW: - GOALS: {goals} FINDINGS: {findings}")
        self.board_due()
        return lead.cmd_gate(self.config)

    def stamp_findings(self, **ages):
        """planner_findings per repo, `ages` in hours: {"owner/repo": 25} was sent 25 hours ago."""
        gate = lead.load_gate()
        gate["planner_findings"] = {repo: lead.iso(lead.now_utc() - timedelta(hours=hours))
                                    for repo, hours in ages.items()}
        lead.save_gate(gate)

    def test_a_goal_starts_a_lead(self):
        result = self.check(goals="VEN-9,VEN-4")
        self.assertEqual((result["decision"], result["signal"], result["reason"]), ("start", "goals", "GOALS: 2"))

    def test_a_goal_beats_ready_tasks(self):
        self.assertEqual(self.check(goals="VEN-9", ready="VEN-1")["signal"], "goals")

    def test_findings_never_sent_are_due(self):
        result = self.check(findings=self.REPO)
        self.assertEqual((result["decision"], result["signal"]), ("start", "findings"))
        self.assertIn(self.REPO, result["reason"])

    def test_findings_sent_a_day_ago_are_due_again(self):
        self.stamp_findings(**{self.REPO: 25})
        self.assertEqual(self.check(findings=self.REPO)["signal"], "findings")

    def test_findings_sent_less_than_a_day_ago_wait(self):
        for hours in (1, 23):
            with self.subTest(hours):
                self.stamp_findings(**{self.REPO: hours})
                result = self.check(findings=self.REPO)
                self.assertEqual((result["decision"], result["signal"], result["reason"]), ("wait", None, "READY: 0"))

    def test_only_the_due_repos_are_named(self):
        self.stamp_findings(**{"owner/fresh": 1, "owner/old": 30})
        result = self.check(findings="owner/fresh,owner/old")
        self.assertEqual(result["signal"], "findings")
        self.assertIn("owner/old", result["reason"])
        self.assertNotIn("owner/fresh", result["reason"])

    def test_findings_not_due_do_not_hide_ready_tasks(self):
        self.stamp_findings(**{self.REPO: 1})
        self.assertEqual(self.check(findings=self.REPO, ready="VEN-1")["signal"], "board")

    def test_a_goal_still_starts_while_findings_are_not_due(self):
        self.stamp_findings(**{self.REPO: 1})
        self.assertEqual(self.check(goals="VEN-9", findings=self.REPO)["signal"], "goals")

    def test_the_gate_does_not_stamp_findings_itself(self):
        self.check(findings=self.REPO)
        self.assertNotIn("planner_findings", lead.load_gate())

    def test_unreadable_stamp_is_not_due_and_is_logged(self):
        # B13: this path starts Opus; unknown state is not a reason to spend money.
        for bad in ("yesterday", "", 12345, None, {"a": 1}, "2026-10-01T00:00:00"):  # the last one has no timezone
            with self.subTest(bad):
                gate = lead.load_gate()
                gate["planner_findings"] = {self.REPO: bad}
                lead.save_gate(gate)
                self.assertFalse(lead.findings_due(lead.load_gate(), self.REPO))
                rows = list(csv.DictReader((self.state / "runs.csv").read_text().splitlines()))
                row = rows[-1]
                self.assertEqual((row["event"], row["status"], row["ref"]), ("planner", "bad_stamp", ""))
                self.assertIn(self.REPO, row["detail"])
                self.assertIn("gate.json", row["detail"])
        self.assertNotEqual(self.check(findings=self.REPO).get("signal"), "findings")

    def test_no_stamp_is_due_and_logs_nothing(self):
        self.assertTrue(lead.findings_due({"planner_findings": {"owner/other": lead.iso()}}, self.REPO))
        self.assertFalse((self.state / "runs.csv").exists())

    def test_findings_due_unit(self):
        self.assertTrue(lead.findings_due({}, self.REPO))
        self.assertTrue(lead.findings_due({"planner_findings": None}, self.REPO))
        self.assertFalse(lead.findings_due({"planner_findings": {self.REPO: lead.iso()}}, self.REPO))
        self.assertTrue(lead.findings_due({"planner_findings": {self.REPO: lead.iso()}}, "owner/other"))

    def test_a_held_board_does_not_hide_a_goal_or_due_findings(self):
        gate = lead.load_gate()
        gate["held_board"] = {"ready": ["VEN-1", "VEN-2"], "review": ["VEN-30"]}
        lead.save_gate(gate)
        (self.state / "lead-idle").touch()
        self.answer(f"READY: VEN-1,VEN-2 REVIEW: VEN-30 {NONE}")
        self.board_due()
        control = lead.cmd_gate(self.config)  # the same board without a goal is asleep
        self.assertEqual(control["decision"], "wait")
        self.assertIn("held", control["reason"])
        self.answer("READY: VEN-1,VEN-2 REVIEW: VEN-30 GOALS: VEN-9 FINDINGS: -")
        self.board_due()
        self.assertEqual(lead.cmd_gate(self.config)["signal"], "goals")
        self.answer(f"READY: VEN-1,VEN-2 REVIEW: VEN-30 GOALS: - FINDINGS: {self.REPO}")
        self.board_due()
        self.assertEqual(lead.cmd_gate(self.config)["signal"], "findings")

    def test_held_board_still_holds_when_only_not_due_findings_are_on_the_board(self):
        self.stamp_findings(**{self.REPO: 1})
        gate = lead.load_gate()
        gate["held_board"] = {"ready": ["VEN-1", "VEN-2"], "review": ["VEN-30"]}
        lead.save_gate(gate)
        (self.state / "lead-idle").touch()
        self.answer(f"READY: VEN-1,VEN-2 REVIEW: VEN-30 GOALS: - FINDINGS: {self.REPO}")
        self.board_due()
        self.assertEqual(lead.cmd_gate(self.config)["decision"], "wait")

    def goals_on(self, board):
        """The GOALS of the gate, worked out from the fake board by the same rule."""
        rows = [board_schema._row(page) for page in board.pages]
        return [row.ref for row in rows if row.status == "Ready" and row.assignee == "Planner"
                and not row.title.startswith("Finding:")]

    def test_a_refused_goal_does_not_wake_the_lead_again(self):
        # F1: the planner refuses this goal for good; the board it leaves behind must not start another lead.
        board = FakeBoard()
        board.add_row("VEN-1", "Goal", "Ready", "Planner", "P1", body="Make X")
        board.add_row("VEN-2", "Earlier task", "Done", "Claude Code", goal="page-VEN-1")
        board.add_row("VEN-3", "Finding: not a goal", "Ready", "Planner", body="x")
        self.assertEqual(self.goals_on(board), ["VEN-1"])
        self.assertEqual(self.check(goals=",".join(self.goals_on(board)))["signal"], "goals")
        with mock.patch.dict(os.environ, {"VENTURE_ROLE": "lead"}):
            result = planner.cmd_planner(self.config, "VEN-1", client=board)
        self.assertEqual((result["reason"], result["outcome"]), ("already_planned", "Blocked"))
        self.assertEqual(self.goals_on(board), [])  # Blocked, and the finding was never a goal
        result = self.check(goals="-")
        self.assertEqual((result["decision"], result["signal"]), ("wait", None))
        for _ in range(3):  # and no number of later board checks starts a lead
            self.assertEqual(self.check(goals="-")["decision"], "wait")

    def test_a_pause_beats_a_goal(self):
        lead.set_pause(None, "test")
        self.answer("READY: - REVIEW: - GOALS: VEN-9 FINDINGS: -")
        self.board_due()
        self.assertEqual(lead.cmd_gate(self.config)["decision"], "wait")
        self.assertEqual(self.claude_calls(), [])


class LeadIdleHandoffTest(GatePatchedBase):
    def test_lead_idle_closes_the_handoff(self):
        journal = self.state / "lead-journal.md"
        journal.write_text("## Handoff\nVEN-14 done\n\n## Lasting notes\nnote\n")
        lead.cmd_lead_idle(self.config)
        text = journal.read_text()
        self.assertIn("VEN-14 done", text)
        self.assertIn("## Lasting notes", text)
        self.assertEqual(lead.cmd_gate(self.config)["decision"], "wait")


class GateCliTest(GatePatchedBase):
    def test_prints_decision_as_json(self):
        (self.state / "WAKE").touch()
        cfg = self.dir / "c.toml"
        cfg.write_text("")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--config", str(cfg), "gate"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["decision"], "start")


class HeldBoardBase(GatePatchedBase, ParallelBase):
    """VEN-1 and VEN-2 in zone a, held by the open PR of VEN-30 in the same zone."""

    def setUp(self):
        super().setUp()
        self.answer(HELD_ANSWER)

    def held_plan(self, ready=None, review=None):
        return self.plan(ready or self.rows(("VEN-1", "a"), ("VEN-2", "a")), review or [self.review_row()], [OPEN_PR])

    def held(self):
        return lead.load_gate().get("held_board")

    def automerge_with(self, entry, ref="VEN-30"):
        self.config.automerge = Automerge(enabled=True)
        lead._merge_write(ref, entry)


class PlanHeldBoardTest(HeldBoardBase):
    def assert_not_recorded(self, out=None, reasons=None):
        if reasons is not None:  # the plan really was in the state the test names
            self.assertEqual([item["reason"] for item in out["wait"]], reasons)
        self.assertNotIn("held_board", lead.load_gate())

    def test_zone_only_hold_records_the_board(self):
        out = self.held_plan()
        self.assertEqual(out["take"], [])
        self.assertEqual(self.held(), HELD_BOARD)

    def test_recorded_refs_are_sorted(self):
        self.held_plan(self.rows(("VEN-2", "a"), ("VEN-1", "a")))
        self.assertEqual(self.held(), HELD_BOARD)

    def test_later_plan_that_is_not_held_pops_the_key(self):
        self.held_plan()
        self.assertEqual(self.held(), HELD_BOARD)
        self.plan(self.rows(("VEN-1", "a")))
        self.assertNotIn("held_board", lead.load_gate())

    def test_recording_keeps_the_rest_of_gate_json(self):
        before = lead.load_gate()
        self.held_plan()
        after = lead.load_gate()
        self.assertEqual(after.pop("held_board"), HELD_BOARD)
        self.assertEqual(after, before)

    def test_return_value_carries_no_new_keys(self):
        self.assertEqual(set(self.held_plan()), {"take", "wait", "free_slots", "hold", "busy", "prs_needed"})

    def test_empty_board_is_not_held(self):
        self.plan()
        self.assert_not_recorded()

    def test_taken_task_is_not_held(self):
        out = self.held_plan(self.rows(("VEN-1", "a"), ("VEN-2", "b")))
        self.assertEqual([row["ref"] for row in out["take"]], ["VEN-2"])
        self.assert_not_recorded(out, ["conflict"])

    def test_running_worker_is_not_held(self):
        self.branch("VEN-9", "a")
        self.assert_not_recorded(self.plan(self.rows(("VEN-1", "a"))), ["conflict"])

    def test_pause_is_not_held(self):
        lead.set_pause(None, "worker VEN-9")
        out = self.held_plan()
        self.assertEqual(out["hold"]["reason"], "paused")
        self.assert_not_recorded(out, ["conflict", "conflict"])

    def test_day_limit_is_not_held(self):
        self.config.limits.max_runs_per_day = 0
        out = self.held_plan()
        self.assertEqual(out["hold"]["reason"], "day_limit")
        self.assert_not_recorded(out, ["conflict", "conflict"])

    def test_no_slot_is_not_held(self):
        self.config.limits.max_parallel = 0
        out = self.held_plan(self.rows(("VEN-1", "a"), ("VEN-2", "b")))
        self.assertEqual(out["take"], [])
        self.assertIsNone(out["hold"])
        self.assert_not_recorded(out, ["conflict", "no_slot"])

    def test_unknown_pr_list_is_not_held(self):
        out = self.plan(self.rows(("VEN-1", "a")), [self.review_row()])
        self.assertEqual(out["prs_needed"], [REPO])
        self.assert_not_recorded(out, ["conflict"])

    def test_review_pr_outside_the_configured_repos_is_not_held(self):
        outside = {**self.review_row("VEN-31", "z", 8), "repo": "other/repo"}
        out = self.held_plan(review=[self.review_row(), outside])
        self.assertEqual(out["prs_needed"], [])
        self.assert_not_recorded(out, ["conflict", "conflict"])

    def test_review_row_outside_the_repos_without_a_pr_still_records(self):
        outside = {**self.review_row("VEN-31", "z", 8), "repo": "other/repo", "pr": ""}
        self.held_plan(review=[self.review_row(), outside])
        self.assertEqual(self.held(), {**HELD_BOARD, "review": ["VEN-30", "VEN-31"]})

    def test_merge_retry_pending_is_not_held(self):
        for step in ("wait", "rebase"):
            with self.subTest(step):
                self.automerge_with({"reason": "x", "next": step})
                self.assert_not_recorded(self.held_plan(), ["conflict", "conflict"])

    def test_merge_entry_without_next_is_not_held(self):
        self.automerge_with({"go": {"diff_id": "abc", "at": lead.iso()}})
        self.assert_not_recorded(self.held_plan(), ["conflict", "conflict"])

    def test_merge_entry_next_human_still_records(self):
        self.automerge_with({"reason": "no_go", "next": "human"})
        self.held_plan()
        self.assertEqual(self.held(), HELD_BOARD)

    def test_merge_entry_of_a_blocked_row_with_a_pr_still_records(self):
        # nothing retries a row that is not in Review, so its entry would never be cleared
        blocked = {**self.review_row(), "status": "Blocked"}
        for step in ("wait", "rebase"):
            with self.subTest(step):
                self.automerge_with({"reason": "rebase_failed", "next": step})
                self.held_plan(review=[blocked])
                self.assertEqual(self.held(), HELD_BOARD)

    def test_merge_entry_of_a_review_row_with_the_status_set_is_not_held(self):
        self.automerge_with({"reason": "x", "next": "wait"})
        self.assert_not_recorded(self.held_plan(review=[{**self.review_row(), "status": "Review"}]),
                                 ["conflict", "conflict"])

    def test_merge_entry_of_a_task_not_in_review_does_not_block(self):
        self.automerge_with({"reason": "x", "next": "wait"}, ref="VEN-77")
        self.held_plan()
        self.assertEqual(self.held(), HELD_BOARD)

    def test_automerge_off_ignores_a_pending_entry(self):
        lead._merge_write("VEN-30", {"reason": "x", "next": "wait"})
        self.assertFalse(self.config.automerge.enabled)
        self.held_plan()
        self.assertEqual(self.held(), HELD_BOARD)


class GateHeldBoardTest(HeldBoardBase):
    def held_idle(self):
        self.held_plan()
        lead.cmd_lead_idle(self.config)

    def gate_due(self):
        self.board_due()
        return lead.cmd_gate(self.config)

    def assert_board_start(self, result):
        self.assertEqual((result["decision"], result["signal"]), ("start", "board"), result)

    def test_two_held_tasks_stay_asleep_until_main_moves(self):
        self.held_idle()
        for _ in range(3):
            result = self.gate_due()
            self.assertEqual((result["decision"], result["signal"]), ("wait", None), result)
            self.assertEqual(result["reason"], "READY: 2, held since the last idle")
        self.assertEqual(len([row for row in self.runs() if row["event"] == "gate"]), 3)  # each check really ran
        self.merge_to_main()
        result = lead.cmd_gate(self.config)
        self.assertEqual((result["decision"], result["signal"]), ("start", "main"))

    def test_held_match_ignores_the_order_of_the_refs(self):
        self.held_idle()
        self.answer(f"READY: VEN-2,VEN-1 REVIEW: VEN-30 {NONE}")
        self.assertEqual(self.gate_due()["decision"], "wait")

    def test_missing_lead_idle_flag_starts(self):
        self.held_plan()
        self.assertFalse((self.state / "lead-idle").exists())
        self.assert_board_start(self.gate_due())

    def test_no_plan_ran_starts(self):
        lead.cmd_lead_idle(self.config)
        self.assert_board_start(self.gate_due())

    def test_plan_that_was_not_held_starts(self):
        self.held_idle()
        self.plan(self.rows(("VEN-1", "a")))
        self.assert_board_start(self.gate_due())

    def test_holder_going_blocked_starts(self):
        self.held_idle()
        self.answer(f"READY: VEN-1,VEN-2 REVIEW: - {NONE}")
        self.assert_board_start(self.gate_due())

    def test_same_size_ready_swap_starts(self):
        self.held_idle()
        self.answer(f"READY: VEN-1,VEN-3 REVIEW: VEN-30 {NONE}")
        result = self.gate_due()
        self.assert_board_start(result)
        self.assertEqual(result["reason"], "READY: 2")

    def test_id_mismatch_starts(self):
        for answer in ("READY: VEN-1,VEN-2 REVIEW: VEN-31", "READY: VEN-1,VEN-2 REVIEW: VEN-30,VEN-31",
                       "READY: VEN-1 REVIEW: VEN-30", "READY: VEN-1,VEN-2,VEN-3 REVIEW: VEN-30"):
            with self.subTest(answer):
                self.answer(f"{answer} {NONE}")
                self.held_idle()
                self.assert_board_start(self.gate_due())

    def test_wake_starts_while_held(self):
        self.held_idle()
        (self.state / "WAKE").touch()
        self.assertEqual(self.gate_due()["signal"], "wake")
        self.assertEqual(self.claude_calls(), [])

    def test_lead_start_pops_the_held_board(self):
        self.held_idle()
        lead.cmd_lead_start(self.config)
        self.assertNotIn("held_board", lead.load_gate())
        lead.cmd_lead_idle(self.config)
        self.assert_board_start(self.gate_due())

    def test_nothing_ready_is_plain_ready_zero_while_held(self):
        self.held_idle()
        self.answer(f"READY: - REVIEW: VEN-30 {NONE}")
        self.assertEqual(self.gate_due(), {"decision": "wait", "signal": None, "reason": "READY: 0"})

    def test_count_only_answer_is_a_board_error(self):
        self.answer("READY: 3")
        self.assertEqual(self.gate_due()["reason"], "board check failed")
        self.assertEqual(lead.load_gate()["board_errors"], 1)
        row = self.runs()[-1]
        self.assertEqual(row["status"], "error")
        self.assertIn("READY: 3", row["detail"])

    def test_broken_checks_are_not_silenced_by_a_held_board(self):
        self.held_idle()
        self.answer("READY: 3")
        results = [self.gate_due() for _ in range(3)]
        self.assertEqual([r["signal"] for r in results], [None, None, "board_errors"])

    def test_successful_row_keeps_the_lists(self):
        self.gate_due()
        row = self.runs()[-1]
        self.assertEqual((row["status"], row["detail"]), ("READY: 2", HELD_ANSWER))


class GateFilesTest(GateTestBase):
    """The gate's look at the board is Python over the files. The fake claude of the base
    records every start, so an empty record is the proof that no model ran."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(lead, "_gh_ready", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def seed(self, *epics):
        make_board(epics)

    def gate_due(self):
        self.board_due()
        return lead.cmd_gate(self.config)

    def test_a_due_check_runs_no_claude_and_logs_a_free_gate_row_with_the_lists(self):
        self.seed(mk_epic(1, status="In progress", tasks=[mk_task(2), mk_task(3, status="Backlog"),
                                                         mk_task(4, status="Review", pr=PR)]))
        result = self.gate_due()
        self.assertEqual((result["decision"], result["signal"], result["reason"]), ("start", "board", "READY: 1"))
        self.assertEqual(self.claude_calls(), [])
        row = self.runs()[-1]
        self.assertEqual((row["event"], row["status"], row["cost_usd"], row["context_tokens"]),
                         ("gate", "READY: 1", "", ""))
        self.assertEqual(row["detail"], "READY: VEN-2 REVIEW: VEN-4 GOALS: - FINDINGS: -")
        self.assertEqual(parse_answer(row["detail"]), board.gate_lists())  # the row's detail is the lists, as a line

    def test_ready_goals_and_backlog_findings_are_signals(self):
        self.seed(mk_epic(1, kind="finding", title="Finding: x", status="Backlog", repo="o/r"),
                  mk_epic(2, kind="goal", status="Ready"))
        result = self.gate_due()
        self.assertEqual((result["signal"], result["reason"]), ("goals", "GOALS: 1"))
        self.assertEqual(self.runs()[-1]["detail"], "READY: - REVIEW: - GOALS: VEN-2 FINDINGS: o/r")
        self.assertEqual(self.claude_calls(), [])

    def test_a_dependency_that_is_not_done_keeps_a_task_out_of_ready(self):
        self.seed(mk_epic(1, status="In progress", tasks=[mk_task(2, status="In progress"), mk_task(3, depends=[2])]))
        self.assertEqual(self.gate_due()["reason"], "READY: 0")
        self.assertEqual(self.runs()[-1]["detail"], "READY: - REVIEW: - GOALS: - FINDINGS: -")

    def test_nothing_ready_waits_and_resets_the_timer(self):
        self.seed(mk_epic(1, status="In progress", tasks=[mk_task(2, status="Done")]))
        self.assertEqual(self.gate_due()["decision"], "wait")
        self.assertEqual(lead.cmd_gate(self.config)["reason"], "no signals")  # the timer moved: not due again yet

    def test_a_held_board_stays_asleep_until_it_changes(self):
        self.seed(mk_epic(1, status="In progress", tasks=[mk_task(2, zone=["api"]), mk_task(3, zone=["api"]),
                                                         mk_task(4, status="Review", pr=PR, zone=["api"])]))
        prs = self.dir / "prs.json"
        prs.write_text(json.dumps({REPO: [{"number": 7, "head": "task/VEN-4-x", "sha": "1", "state": "open"}]}))
        self.assertEqual(lead.cmd_plan(self.config, None, prs)["take"], [])  # VEN-4 holds the zone: the board is held
        self.assertEqual(lead.load_gate()["held_board"], {"ready": ["VEN-2", "VEN-3"], "review": ["VEN-4"]})
        lead.cmd_lead_idle(self.config)
        result = self.gate_due()
        self.assertEqual((result["decision"], result["reason"]), ("wait", "READY: 2, held since the last idle"))
        self.assertEqual(self.claude_calls(), [])
        board.cmd_set(self.config, "VEN-4", status="Done")  # the holder is gone: this is not the held board any more
        self.assertEqual(self.gate_due()["signal"], "board")

    def test_a_blocked_task_with_an_open_pr_keeps_the_board_held_until_it_is_done(self):
        self.seed(mk_epic(1, status="In progress", tasks=[mk_task(2, zone=["api"]), mk_task(3, zone=["api"]),
                                                         mk_task(4, status="Blocked", pr=PR, zone=["api"])]))
        prs = self.dir / "prs.json"
        prs.write_text(json.dumps({REPO: [{"number": 7, "head": "task/VEN-4-x", "sha": "1", "state": "open"}]}))
        out = lead.cmd_plan(self.config, None, prs)
        self.assertEqual(out["take"], [])
        self.assertEqual([item["reason"] for item in out["wait"]], ["conflict", "conflict"])
        self.assertEqual(lead.load_gate()["held_board"], {"ready": ["VEN-2", "VEN-3"], "review": ["VEN-4"]})
        lead.cmd_lead_idle(self.config)
        result = self.gate_due()  # the gate's own REVIEW list names the Blocked row too, so the held board matches
        self.assertEqual((result["decision"], result["reason"]), ("wait", "READY: 2, held since the last idle"))
        self.assertEqual(self.claude_calls(), [])
        board.cmd_set(self.config, "VEN-4", status="Done")  # the holder is gone: this is not the held board any more
        self.assertEqual(self.gate_due()["signal"], "board")

    def test_a_blocked_pr_outside_the_configured_repos_does_not_hold_the_board(self):
        self.seed(mk_epic(1, status="In progress", tasks=[
            mk_task(2, zone=["api"]), mk_task(3, zone=["api"]), mk_task(4, status="Review", pr=PR, zone=["api"]),
            mk_task(5, status="Blocked", repo=OTHER, pr="https://github.com/other/repo/pull/3", zone=["db"])]))
        prs = self.dir / "prs.json"
        prs.write_text(json.dumps({REPO: [{"number": 7, "head": "task/VEN-4-x", "sha": "1", "state": "open"}]}))
        out = lead.cmd_plan(self.config, None, prs)
        self.assertEqual(out["take"], [])
        self.assertEqual([item["reason"] for item in out["wait"]], ["conflict", "conflict"])
        self.assertNotIn("held_board", lead.load_gate())  # that PR has no check: its zone may be held or not

    def test_a_broken_board_is_an_error_row_and_the_third_one_starts_the_lead(self):
        self.seed(mk_epic(1, status="In progress", tasks=[mk_task(2)]))
        (board.board_dir() / "stray.txt").write_text("x")
        results = [self.gate_due() for _ in range(3)]
        self.assertEqual([r["signal"] for r in results], [None, None, "board_errors"])
        self.assertEqual(results[0]["reason"], "board check failed")
        row = self.runs()[-1]
        self.assertEqual((row["event"], row["status"], row["cost_usd"]), ("gate", "error", ""))
        self.assertIn("stray.txt: unexpected file", row["detail"])
        self.assertEqual(self.claude_calls(), [])

    def test_no_board_is_an_error_row_that_says_so(self):
        self.gate_due()
        self.assertEqual(self.runs()[-1]["status"], "error")
        self.assertIn("there is no board", self.runs()[-1]["detail"])
        self.assertFalse(board.board_dir().exists())


class PlanPrHoldTest(ParallelBase):
    """`venture plan` on the files board: a task with an open PR holds its zone in every status but Done."""

    def holder(self, status, pr=PR):
        make_board([mk_epic(1, status="In progress", tasks=[
            mk_task(2, zone=["orchestrator"]), mk_task(3, status=status, pr=pr, zone=["orchestrator"])])],
            zones=("orchestrator",))

    def plan_with(self, state=None):
        prs = None
        if state is not None:
            prs = self.dir / "prs.json"
            prs.write_text(json.dumps({REPO: [{"number": 7, "head": "task/VEN-3-x", "sha": "1", "state": state}]
                                       if state != "gone" else []}))
        return lead.cmd_plan(self.config, None, prs)

    def assert_held_then_freed(self, status):
        self.holder(status)
        out = self.plan_with("open")
        self.assertEqual([(w["ref"], w["reason"], [b["ref"] for b in w["blocked_by"]]) for w in out["wait"]
                          if w["ref"] == "VEN-2"], [("VEN-2", "conflict", ["VEN-3"])])
        self.assertNotIn("VEN-2", [row["ref"] for row in out["take"]])
        self.assertIn("VEN-3", out["busy"])
        for state in ("closed", "merged", "gone"):  # closed, merged, or no longer in the list at all
            with self.subTest(state=state):
                out = self.plan_with(state)
                self.assertEqual(out["take"][0]["ref"], "VEN-2")
                self.assertNotIn("VEN-3", out["busy"])

    def test_a_blocked_task_with_an_open_pr_holds_its_zone_until_the_pr_is_closed(self):
        self.assert_held_then_freed("Blocked")

    def test_an_in_progress_task_with_an_open_pr_holds_its_zone(self):
        self.assert_held_then_freed("In progress")

    def test_a_ready_task_with_an_open_pr_holds_the_zone_of_another_ref(self):
        self.assert_held_then_freed("Ready")

    def test_a_review_task_with_an_open_pr_holds_its_zone(self):
        self.assert_held_then_freed("Review")

    def test_a_blocked_task_without_a_pr_does_not_hold_its_zone(self):
        self.holder("Blocked", pr="")
        out = self.plan_with("open")
        self.assertEqual([row["ref"] for row in out["take"]], ["VEN-2"])
        self.assertEqual(out["busy"], [])

    def test_a_done_task_with_a_pr_does_not_hold_its_zone(self):
        self.holder("Done")
        out = self.plan_with("open")
        self.assertEqual([row["ref"] for row in out["take"]], ["VEN-2"])

    def test_a_ready_task_with_its_own_open_pr_is_not_blocked_by_itself(self):
        # it is taken, so `venture branch` can refuse it as open_pr; its PR row still holds the zone for others
        make_board([mk_epic(1, status="In progress", tasks=[
            mk_task(2, status="Ready", pr=PR, zone=["orchestrator"]), mk_task(3, zone=["orchestrator"])])],
            zones=("orchestrator",))
        out = self.plan_with("open")
        self.assertEqual([row["ref"] for row in out["take"]], ["VEN-2"])
        self.assertEqual([(w["ref"], {b["ref"] for b in w["blocked_by"]}) for w in out["wait"]], [("VEN-3", {"VEN-2"})])

    def test_an_unknown_pr_list_counts_the_blocked_pr_as_open_and_names_the_repo(self):
        self.holder("Blocked")
        out = self.plan_with()
        self.assertEqual(out["take"], [])
        self.assertEqual(out["prs_needed"], [REPO])
        self.assertEqual(out["wait"][0]["blocked_by"][0]["ref"], "VEN-3")
