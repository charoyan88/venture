import contextlib
import io
import json
import os
import subprocess
from datetime import timedelta
from pathlib import Path
from unittest import mock

from orchestrator import lead, merge, report, runner
from orchestrator.cli import main
from orchestrator.tests import test_review
from orchestrator.tests.test_lead import LeadTestBase
from orchestrator.tests.test_runner import git

REPO = "venture/ii"


class ParallelBase(LeadTestBase):
    def setUp(self):
        super().setUp()
        self.board = self.dir / "board.json"
        patcher = mock.patch.object(lead, "_gh_ready", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def branch(self, ref, zone, depends_on=""):
        return lead.cmd_branch(self.config, ref, f"Task {ref}", REPO, "", zone, depends_on,
                               prs_file=self.branch_prs_file())

    def plan(self, ready=(), review=(), prs=None):
        self.board.write_text(json.dumps({"ready": list(ready), "review": list(review)}))
        prs_file = None
        if prs is not None:
            prs_file = self.dir / "prs.json"
            prs_file.write_text(json.dumps({REPO: prs}))
        return lead.cmd_plan(self.config, self.board, prs_file)

    def rows(self, *pairs):
        return [{"ref": ref, "title": ref, "repo": REPO, "zone": zone, "depends_on": "", "pr": ""}
                for ref, zone in pairs]

    def review_row(self, ref="VEN-30", zone="a", number=7):
        return {"ref": ref, "title": ref, "repo": REPO, "zone": zone, "depends_on": "",
                "pr": f"https://github.com/venture/ii/pull/{number}"}

    def make_pr_branch(self, name, path, text):
        """A pushed task branch that adds or changes `path`, from current main."""
        seed = self.dir / "seed"
        git(seed, "fetch", "-q", "origin")
        git(seed, "checkout", "-q", "-B", name, "origin/main")
        (seed / path).write_text(text)
        git(seed, "add", path)
        git(seed, "commit", "-qm", name)
        git(seed, "push", "-qf", "origin", f"{name}:{name}")
        return git(seed, "rev-parse", "HEAD")

    def advance_main(self, path, text):
        seed = self.dir / "seed"
        git(seed, "fetch", "-q", "origin")
        git(seed, "checkout", "-q", "-B", "work", "origin/main")
        (seed / path).write_text(text)
        git(seed, "add", path)
        git(seed, "commit", "-qm", "main moved")
        git(seed, "push", "-q", "origin", "work:main")


class BranchConflictTest(ParallelBase):
    def test_disjoint_zones_both_register(self):
        self.assertEqual(self.branch("VEN-1", "a")["status"], "prepared")
        self.assertEqual(self.branch("VEN-2", "b")["status"], "prepared")
        self.assertEqual(lead.get_worker("VEN-2")["zone"], "b")

    def test_same_zone_is_refused_and_stays_unregistered(self):
        self.branch("VEN-1", "a")
        out = self.branch("VEN-2", "a")
        self.assertEqual((out["ok"], out["reason"]), (False, "conflict"))
        self.assertEqual(out["blocked_by"][0]["ref"], "VEN-1")
        self.assertNotIn("VEN-2", lead.load_registry()["workers"])

    def test_old_registry_entry_without_a_zone_holds_the_repo(self):
        self.branch("VEN-1", "a")
        reg = lead.load_registry()
        del reg["workers"]["VEN-1"]["zone"]
        lead.save_registry(reg)
        self.assertEqual(self.branch("VEN-2", "b")["reason"], "conflict")

    def test_cli_exit_3_on_conflict(self):
        self.branch("VEN-1", "a")
        config_file = self.dir / "c.toml"
        config_file.write_text(f'[repos]\n"{REPO}" = "{self.repo}"\n[paths]\nlog_dir = "{self.dir}/logs"\n')
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = main(["--config", str(config_file), "branch", "--ref", "VEN-2", "--title", "T",
                         "--repo", REPO, "--zone", "a", "--prs-file", str(self.branch_prs_file())])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out.getvalue())["reason"], "conflict")


class BranchOpenPrTest(ParallelBase):
    """The second line behind the lead's board check: the board can lag behind a PR just opened."""

    def pr(self, head, state="open", number=7):
        return {"number": number, "head": head, "sha": "abc", "state": state}

    def test_open_pr_of_the_task_refuses_and_starts_nothing(self):
        prs = self.branch_prs_file([self.pr("task/VEN-1-task-ven-1")])
        out = lead.cmd_branch(self.config, "VEN-1", "Task VEN-1", REPO, prs_file=prs)
        self.assertEqual((out["ok"], out["reason"], out["pr"]), (False, "open_pr", 7))
        self.assertNotIn("VEN-1", lead.load_registry()["workers"])
        self.assertEqual(git(self.repo, "branch", "--list", "task/VEN-1-*"), "")

    def test_cli_exit_3_on_open_pr(self):
        config_file = self.dir / "c.toml"
        config_file.write_text(f'[repos]\n"{REPO}" = "{self.repo}"\n[paths]\nlog_dir = "{self.dir}/logs"\n')
        prs = self.branch_prs_file([self.pr("task/VEN-1-anything")])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = main(["--config", str(config_file), "branch", "--ref", "VEN-1", "--title", "T",
                         "--repo", REPO, "--prs-file", str(prs)])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out.getvalue())["reason"], "open_pr")

    def test_other_tasks_closed_and_merged_prs_do_not_refuse(self):
        prs = self.branch_prs_file([self.pr("task/VEN-10-longer-ref", number=1), self.pr("task/VEN-2-other", number=2),
                             self.pr("task/VEN-1-old", "closed", 3), self.pr("task/VEN-1-merged", "merged", 4),
                             self.pr("feature/VEN-1", number=5)])
        out = lead.cmd_branch(self.config, "VEN-1", "Task VEN-1", REPO, prs_file=prs)
        self.assertEqual(out["status"], "prepared")

    def test_gh_open_pr_refuses(self):
        with mock.patch.object(lead, "_gh_ready", return_value=True), \
                mock.patch.object(lead, "_origin_slug", return_value=("venture", "ii")), \
                mock.patch.object(lead, "_gh_open_prs", return_value=[self.pr("task/VEN-1-x")]) as listed:
            out = lead.cmd_branch(self.config, "VEN-1", "Task VEN-1", REPO)
        self.assertEqual(out["reason"], "open_pr")
        listed.assert_called_once()

    def test_no_pr_source_names_the_repo(self):
        out = lead.cmd_branch(self.config, "VEN-1", "Task VEN-1", REPO)
        self.assertEqual((out["ok"], out["reason"], out["prs_needed"]), (False, "prs_needed", [REPO]))
        self.assertNotIn("VEN-1", lead.load_registry()["workers"])

    def test_hold_is_reported_before_the_pr_check(self):
        self.config.limits.max_parallel = 0
        self.assertEqual(lead.cmd_branch(self.config, "VEN-1", "T", REPO)["reason"], "no_slot")


class PlanTest(ParallelBase):
    def test_two_start_and_the_conflicting_third_waits(self):
        out = self.plan(self.rows(("VEN-1", "a"), ("VEN-2", "b"), ("VEN-3", "a")))
        self.assertEqual([row["ref"] for row in out["take"]], ["VEN-1", "VEN-2"])
        self.assertEqual([(w["ref"], w["reason"]) for w in out["wait"]], [("VEN-3", "conflict")])

    def test_running_worker_holds_its_zone_and_a_slot(self):
        self.branch("VEN-1", "a")
        out = self.plan(self.rows(("VEN-2", "a"), ("VEN-3", "b"), ("VEN-1", "a")))
        self.assertEqual(out["free_slots"], 1)
        self.assertEqual([row["ref"] for row in out["take"]], ["VEN-3"])
        self.assertEqual([w["ref"] for w in out["wait"]], ["VEN-2"])

    def test_review_with_open_pr_holds_its_zone(self):
        out = self.plan(self.rows(("VEN-1", "a"), ("VEN-2", "b")), [self.review_row()],
                        [{"number": 7, "head": "task/VEN-30-x", "sha": "1", "state": "open"}])
        self.assertEqual([row["ref"] for row in out["take"]], ["VEN-2"])
        self.assertEqual(out["wait"][0]["blocked_by"][0]["ref"], "VEN-30")

    def test_review_with_merged_pr_frees_its_zone(self):
        out = self.plan(self.rows(("VEN-1", "a")), [self.review_row()],
                        [{"number": 7, "head": "task/VEN-30-x", "sha": "1", "state": "merged"}])
        self.assertEqual([row["ref"] for row in out["take"]], ["VEN-1"])

    def test_review_without_a_pr_does_not_hold(self):
        row = {**self.review_row(), "pr": ""}
        self.assertEqual(len(self.plan(self.rows(("VEN-1", "a")), [row])["take"]), 1)

    def test_unknown_pr_state_counts_as_open_and_is_named(self):
        out = self.plan(self.rows(("VEN-1", "a")), [self.review_row()])
        self.assertEqual(out["take"], [])
        self.assertEqual(out["prs_needed"], [REPO])

    def test_list_without_numbers_counts_as_open(self):
        out = self.plan(self.rows(("VEN-1", "a")), [self.review_row()],
                        [{"head": "task/VEN-30-x", "sha": "1", "state": "merged"}])
        self.assertEqual(out["take"], [])

    def test_pause_takes_nothing(self):
        lead.set_pause(None, "worker VEN-9")
        out = self.plan(self.rows(("VEN-1", "a")))
        self.assertEqual((out["take"], out["free_slots"], out["hold"]["reason"]), ([], 0, "paused"))

    def test_bad_board_file_is_an_error(self):
        self.board.write_text('{"ready": [{"title": "no ref"}]}')
        with self.assertRaises(lead.LeadError):
            lead.cmd_plan(self.config, self.board)


class WaitAnyTest(ParallelBase):
    def setUp(self):
        super().setUp()
        for ref, pane in (("VEN-1", "w1:p1"), ("VEN-2", "w1:p2")):
            self.branch(ref, ref)
            log_dir = Path(lead.get_worker(ref)["log_dir"])
            log_dir.mkdir(parents=True)
            lead.update_worker(ref, status="running", pane=pane)
        (self.dir / "alive").write_text("w1:p1\nw1:p2\n")

    def done(self, ref, status="COMPLETE"):
        lead._write_json(Path(lead.get_worker(ref)["log_dir"]) / "run.json", {"status": status})

    def test_finished_worker_returns_at_once_without_herdr_wait(self):
        self.done("VEN-2")
        out = lead.cmd_wait_any(self.config)
        self.assertEqual((out["ref"], out["status"]), ("VEN-2", "COMPLETE"))
        self.assertFalse(any(call[:2] == ["pane", "wait-output"] for call in self.herdr_calls()))

    def test_gone_pane_is_incomplete(self):
        (self.dir / "alive").write_text("w1:p1\n")
        out = lead.cmd_wait_any(self.config)
        self.assertEqual((out["ref"], out["status"]), ("VEN-2", "INCOMPLETE"))

    def test_marker_without_result_is_incomplete(self):
        with mock.patch.dict(os.environ, {"HERDR_WAIT": "match"}), mock.patch.object(lead, "WAIT_POLL_SEC", 0.01):
            out = lead.cmd_wait_any(self.config)
        self.assertEqual(out["status"], "INCOMPLETE")
        self.assertIn("without a result", out["error"])

    def test_timeout_reports_running(self):
        with mock.patch.object(lead, "WAIT_POLL_SEC", 0.01):
            out = lead.cmd_wait_any(self.config, 0.01)
        self.assertEqual((out["status"], out["refs"]), ("running", ["VEN-1", "VEN-2"]))

    def test_nothing_running(self):
        lead.update_worker("VEN-1", status="pr")
        lead.update_worker("VEN-2", status="committed")
        self.assertEqual(lead.cmd_wait_any(self.config), {"status": "none"})


class LimitWithTwoWorkersTest(ParallelBase):
    def test_limit_on_one_worker_stops_new_starts_and_keeps_the_other(self):
        self.branch("VEN-1", "a")
        self.branch("VEN-2", "b")
        lead.update_worker("VEN-1", status="running", started=lead.iso())
        lead.update_worker("VEN-2", status="running", started=lead.iso())
        with mock.patch.object(lead.runner, "run_claude",
                               return_value={"status": runner.LIMIT_STATUS, "question": None, "resets_at": None}), \
                contextlib.redirect_stdout(io.StringIO()):
            Path(lead.get_worker("VEN-1")["log_dir"]).mkdir(parents=True)
            Path(lead.get_worker("VEN-1")["log_dir"], "spec.md").write_text("x")
            lead.cmd_worker_run(self.config, "VEN-1")
        self.assertEqual(lead.cmd_finish(self.config, "VEN-1", "Ready")["outcome"], "Ready")
        self.assertEqual(list(lead.load_registry()["workers"]), ["VEN-2"])
        self.assertEqual(self.plan(self.rows(("VEN-3", "c")))["take"], [])
        self.assertEqual(self.branch("VEN-3", "c")["reason"], "paused")


class HandoffTest(ParallelBase):
    def test_lead_change_keeps_both_workers(self):
        self.branch("VEN-1", "a")
        self.branch("VEN-2", "b")
        (self.dir / "alive").write_text("w1:p1\nw1:p2\n")
        lead.update_worker("VEN-1", status="running", pane="w1:p1")
        lead.update_worker("VEN-2", status="running", pane="w1:p2")
        before = lead.load_registry()
        lead.cmd_lead_start(self.config)
        lead._write_json(lead.state_dir() / "lead-context.json", {"tokens": 300, "limit": 200})
        self.assertEqual(lead.cmd_lead_end(self.config, 0)["reason"], "handoff")
        self.assertEqual(lead.cmd_gate(self.config)["signal"], "workers")
        lead.cmd_lead_start(self.config)
        self.assertEqual(lead.load_registry(), before)
        workers = lead.cmd_workers(self.config)
        self.assertEqual([(w["ref"], w["pane_alive"], w["status"]) for w in workers["workers"]],
                         [("VEN-1", True, "running"), ("VEN-2", True, "running")])
        self.assertEqual(workers["free_slots"], 0)


class ConcurrentStateTest(ParallelBase):
    def test_parallel_pause_writers_never_fail(self):
        code = ("from orchestrator import lead\n"
                "for _ in range(50): lead.set_pause('2999-01-01T00:00:00+00:00', 'x'); "
                "lead._write_json(lead.pause_path(), lead.active_pause())\n")
        root = str(Path(__file__).resolve().parent.parent.parent)
        procs = [subprocess.Popen(["python3", "-c", code], cwd=root, stderr=subprocess.PIPE, text=True)
                 for _ in range(4)]
        errors = [proc.communicate()[1] for proc in procs]
        self.assertEqual(errors, [""] * 4)


class ConflictsTest(ParallelBase):
    def write_prs(self, *prs):
        path = self.dir / "prs.json"
        path.write_text(json.dumps({REPO: list(prs)}))
        return path

    def test_conflicting_pr_is_listed_and_clean_one_is_not(self):
        a = self.make_pr_branch("task/VEN-1-a", "shared", "branch\n")
        b = self.make_pr_branch("task/VEN-2-b", "other", "branch\n")
        self.advance_main("shared", "main\n")
        out = lead.cmd_conflicts(self.config, self.write_prs(
            {"number": 1, "head": "task/VEN-1-a", "sha": a, "state": "open"},
            {"number": 2, "head": "task/VEN-2-b", "sha": b, "state": "open"},
            {"number": 3, "head": "task/VEN-3-c", "sha": "1", "state": "merged"}))
        self.assertTrue(out["ok"], out["errors"])
        self.assertEqual(out["conflicts"], [{"repo": REPO, "ref": "VEN-1", "branch": "task/VEN-1-a", "number": 1}])

    def test_non_task_branches_are_left_alone(self):
        self.make_pr_branch("feature", "shared", "branch\n")
        self.advance_main("shared", "main\n")
        out = lead.cmd_conflicts(self.config, self.write_prs(
            {"number": 1, "head": "feature", "sha": "1", "state": "open"}))
        self.assertEqual(out["conflicts"], [])

    def test_no_pr_source_names_the_repo(self):
        self.assertEqual(lead.cmd_conflicts(self.config)["prs_needed"], [REPO])

    def test_missing_branch_is_an_error_not_a_conflict(self):
        out = lead.cmd_conflicts(self.config, self.write_prs(
            {"number": 1, "head": "task/VEN-1-gone", "sha": "1", "state": "open"}))
        self.assertFalse(out["ok"])
        self.assertEqual(out["conflicts"], [])


class RebaseTest(ParallelBase):
    BRANCH = "task/VEN-1-a"

    def setUp(self):
        super().setUp()
        self.old_head = self.make_pr_branch(self.BRANCH, "shared", "branch\n")
        self.advance_main("shared", "main\n")
        self.seen = {}

    def run_rebase(self, behaviour):
        def fake(worktree, title, spec, log_dir, **kwargs):
            log_dir.mkdir(parents=True, exist_ok=True)
            self.seen.update(kwargs, worktree=worktree, spec=spec)
            return behaviour(worktree) or {"status": "COMPLETE", "question": None, "cost_usd": 0.5,
                                           "num_turns": 3, "duration_sec": 9, "model": kwargs["model"]}
        with mock.patch.object(lead.runner, "run_claude", side_effect=fake):
            return lead.cmd_rebase(self.config, "VEN-1", REPO, self.BRANCH)

    @staticmethod
    def resolve(worktree):
        subprocess.run(["git", "-C", str(worktree), "rebase", "origin/main"], capture_output=True)
        (worktree / "shared").write_text("both\n")
        git(worktree, "add", "shared")
        subprocess.run(["git", "-C", str(worktree), "-c", "core.editor=true", "rebase", "--continue"],
                       capture_output=True, check=True)

    def origin_head(self):
        return git(self.origin, "rev-parse", self.BRANCH)

    def rows(self):
        return report.load_runs(self.config.log_dir)

    def test_the_rebase_worker_is_not_told_a_dispatcher_review_follows(self):
        self.run_rebase(self.resolve)
        self.assertFalse(self.seen.get("dispatcher_review", False))

    def test_success_pushes_onto_main_with_the_worktree_gone(self):
        out = self.run_rebase(self.resolve)
        self.assertEqual((out["outcome"], out["reason"]), ("Review", None))
        self.assertEqual(self.origin_head(), out["head"])
        self.assertNotEqual(out["head"], self.old_head)
        subprocess.run(["git", "-C", str(self.origin), "merge-base", "--is-ancestor", "main", self.BRANCH], check=True)
        self.assertFalse(self.seen["worktree"].exists())
        self.assertIn("Bash(git rebase:*)", self.seen["allowed_tools"])
        self.assertEqual((self.rows()[0]["stage"], self.rows()[0]["outcome"]), ("rebase", "Review"))
        self.assertEqual(self.rows()[0]["model"], self.config.limits.worker_model)

    def test_failed_run_blocks_and_pushes_nothing(self):
        out = self.run_rebase(lambda w: {"status": "INCOMPLETE", "question": None})
        self.assertEqual(out["outcome"], "Blocked")
        self.assertIn("INCOMPLETE", out["reason"])
        self.assertIsNone(out["head"])
        self.assertEqual(self.origin_head(), self.old_head)
        self.assertFalse(self.seen["worktree"].exists())

    def test_unverified_run_is_not_pushed(self):
        def unverified(worktree):
            self.resolve(worktree)
            return {"status": "COMPLETE_UNVERIFIED", "question": None}
        self.assertEqual(self.run_rebase(unverified)["outcome"], "Blocked")
        self.assertEqual(self.origin_head(), self.old_head)

    def test_unverified_run_of_a_repo_whose_tests_cannot_run_in_the_sandbox_is_pushed_with_a_note(self):
        self.config.repos_sandbox_tests = {REPO: False}

        def unverified(worktree):
            self.resolve(worktree)
            return {"status": "COMPLETE_UNVERIFIED", "question": None}
        out = self.run_rebase(unverified)
        self.assertEqual((out["outcome"], out["reason"]), ("Review", None))
        self.assertEqual(self.origin_head(), out["head"])
        self.assertNotEqual(out["head"], self.old_head)
        self.assertIn("without the tests", out["unverified"])
        self.assertEqual(self.rows()[0]["outcome"], "Review")

    def test_a_verified_run_has_no_unverified_note_even_for_such_a_repo(self):
        self.config.repos_sandbox_tests = {REPO: False}
        out = self.run_rebase(self.resolve)
        self.assertEqual(out["outcome"], "Review")
        self.assertNotIn("unverified", out)

    def test_such_a_repo_still_refuses_every_other_status_and_every_bad_rebase(self):
        self.config.repos_sandbox_tests = {REPO: False}
        for status in ("INCOMPLETE", "BLOCKED"):
            with self.subTest(status):
                out = self.run_rebase(lambda w: {"status": status, "question": None})
                self.assertEqual(out["outcome"], "Blocked")
        out = self.run_rebase(lambda w: {"status": "COMPLETE_UNVERIFIED", "question": None})  # never rebased
        self.assertEqual(out["outcome"], "Blocked")
        self.assertIn("the rebase did not keep main's changes", out["reason"])
        self.assertEqual(self.origin_head(), self.old_head)

    def test_rebase_left_in_progress_is_not_pushed(self):
        def stuck(worktree):
            subprocess.run(["git", "-C", str(worktree), "rebase", "origin/main"], capture_output=True)
        out = self.run_rebase(stuck)
        self.assertEqual((out["outcome"], out["reason"]), ("Blocked", "the rebase was left unfinished"))

    def test_claimed_complete_without_a_rebase_is_not_pushed(self):
        # The branch changed `shared` and so did main: the unrebased files hide main's change inside the same path.
        out = self.run_rebase(lambda w: None)
        self.assertEqual((out["outcome"], out["reason"]),
                         ("Blocked", "the rebase did not keep main's changes: the files are those of the branch "
                                     "before the rebase"))
        self.assertEqual(self.origin_head(), self.old_head)

    def test_claimed_complete_without_a_rebase_is_refused_when_main_changed_other_files(self):
        self.advance_main("other", "main only\n")  # main moved again, in a file the branch never touched
        out = self.run_rebase(lambda w: None)
        self.assertEqual(out["outcome"], "Blocked")
        self.assertIn("the rebase did not keep main's changes", out["reason"])
        self.assertIn("other", out["reason"])
        self.assertEqual(self.origin_head(), self.old_head)

    def test_a_file_added_during_the_rebase_is_refused(self):
        def extra(worktree):
            self.resolve(worktree)
            (worktree / "extra").write_text("x\n")  # new work, committed or not: only the files count
        out = self.run_rebase(extra)
        self.assertEqual(out["outcome"], "Blocked")
        self.assertIn("extra", out["reason"])
        self.assertEqual(self.origin_head(), self.old_head)

    def test_the_commit_is_the_snapshot_on_main_with_the_branchs_own_message(self):
        out = self.run_rebase(self.resolve)
        main = git(self.origin, "rev-parse", "main")
        self.assertEqual(git(self.origin, "rev-parse", f"{out['head']}^"), main)  # parent = T, one commit
        self.assertEqual(git(self.origin, "show", f"{out['head']}:shared"), "both")
        self.assertEqual(git(self.origin, "log", "-1", "--format=%s", out["head"]), self.BRANCH)  # its first own commit
        self.assertEqual(git(self.repo, "rev-parse", self.BRANCH), out["head"])  # the local branch follows the push

    def test_conflict_markers_left_in_a_file_are_refused(self):
        def markers(worktree):
            self.resolve(worktree)
            (worktree / "shared").write_text("<<<<<<< HEAD\nmain\n=======\nbranch\n>>>>>>> branch\n")
        out = self.run_rebase(markers)
        self.assertEqual(out["outcome"], "Blocked")
        self.assertIn("conflict markers in shared", out["reason"])

    def test_conflict_markers_in_a_file_with_a_name_not_in_utf8_are_refused_with_a_printable_name(self):
        def markers(worktree):
            self.resolve(worktree)
            (worktree / os.fsdecode(b"bad\xff")).write_text("<<<<<<< HEAD\nmain\n=======\nbranch\n>>>>>>> branch\n")
        out = self.run_rebase(markers)
        self.assertEqual(out["outcome"], "Blocked")
        self.assertIn("conflict markers in bad\\xff", out["reason"])
        self.assertEqual(self.origin_head(), self.old_head)

    def test_conflict_markers_in_the_branchs_own_file_with_a_name_not_in_utf8_are_refused(self):
        # The file is the branch's own, so the outside check does not see it: only the marker check can stop it.
        self.old_head = self.make_pr_branch(self.BRANCH, os.fsdecode(b"bad\xff"), "own\n")
        self.advance_main("other", "main only\n")

        def markers(worktree):
            subprocess.run(["git", "-C", str(worktree), "rebase", "origin/main"], capture_output=True, check=True)
            (worktree / os.fsdecode(b"bad\xff")).write_text("<<<<<<< HEAD\nmain\n=======\nbranch\n>>>>>>> branch\n")
        out = self.run_rebase(markers)
        self.assertEqual(out["outcome"], "Blocked")
        self.assertIn("conflict markers in bad\\xff", out["reason"])
        self.assertEqual(self.origin_head(), self.old_head)

    def test_two_names_not_in_utf8_are_not_merged_into_one_in_the_outside_check(self):
        # Both decode to the same text with "replace"; only the first is the branch's own, the second is not.
        self.old_head = self.make_pr_branch(self.BRANCH, os.fsdecode(b"bad\xfe"), "own\n")
        self.advance_main("shared", "main again\n")

        def extra(worktree):
            subprocess.run(["git", "-C", str(worktree), "rebase", "origin/main"], capture_output=True, check=True)
            (worktree / os.fsdecode(b"bad\xff")).write_text("x\n")
        out = self.run_rebase(extra)
        self.assertEqual(out["outcome"], "Blocked")
        self.assertIn("bad\\xff", out["reason"])
        self.assertEqual(self.origin_head(), self.old_head)

    def test_markers_longer_than_seven_and_in_an_odd_attribute_setup_are_still_markers(self):
        def markers(worktree):
            self.resolve(worktree)
            (worktree / ".gitattributes").write_text("shared -diff conflict-marker-size=12\n")
            (worktree / "shared").write_text("<" * 12 + " HEAD\nmain\n" + "=" * 12 + "\nbranch\n" + ">" * 12 + " b\n")
        out = self.run_rebase(markers)
        self.assertEqual(out["outcome"], "Blocked")
        self.assertIn("conflict markers in shared", out["reason"])

    def test_a_file_that_already_had_markers_in_the_branch_is_not_a_new_marker(self):
        self.old_head = self.make_pr_branch(self.BRANCH, "notes", "<<<<<<< a\n=======\n>>>>>>> b\n")  # its own text
        self.advance_main("other", "main\n")

        def clean_rebase(worktree):
            subprocess.run(["git", "-C", str(worktree), "rebase", "origin/main"], capture_output=True, check=True)
        out = self.run_rebase(clean_rebase)
        self.assertEqual(out["outcome"], "Review", out)

    def test_the_run_notes_in_dot_venture_never_enter_the_commit(self):
        def junk(worktree):
            self.resolve(worktree)
            (worktree / ".venture").mkdir()
            (worktree / ".venture" / "note.md").write_text("x\n")
        out = self.run_rebase(junk)
        self.assertEqual(out["outcome"], "Review", out)  # .venture/ never enters a snapshot
        self.assertEqual(git(self.origin, "ls-tree", "-r", "--name-only", out["head"], ".venture"), "")

    def test_stopped_rebase_keeps_the_staged_docs_in_the_log_dir(self):
        def stuck(worktree):
            (worktree / ".venture-staged/dot-claude/docs").mkdir(parents=True)
            (worktree / ".venture-staged/dot-claude/docs/x.md").write_text("doc\n")
            return {"status": "INCOMPLETE", "question": None}
        out = self.run_rebase(stuck)
        self.assertEqual(out["outcome"], "Blocked")
        copy = Path(out["staged_copy"])
        self.assertEqual((copy / "dot-claude/docs/x.md").read_text(), "doc\n")
        self.assertFalse(self.seen["worktree"].exists())

    def test_failed_staged_copy_still_removes_the_worktree(self):
        with mock.patch.object(lead.runner, "save_staged", side_effect=OSError("disk full")):
            out = self.run_rebase(lambda w: {"status": "INCOMPLETE", "question": None})
        self.assertEqual(out["outcome"], "Blocked")
        self.assertIsNone(out["staged_copy"])
        self.assertFalse(self.seen["worktree"].exists())

    def test_a_failed_snapshot_blocks_the_rebase_and_keeps_the_files_without_dot_git(self):
        def hostile(worktree):
            self.resolve(worktree)
            (worktree / "sub" / ".git ").mkdir(parents=True)
            (worktree / "sub" / ".git " / "config").write_text("x\n")
        out = self.run_rebase(hostile)
        self.assertEqual(out["outcome"], "Blocked")
        self.assertIn("the snapshot failed", out["reason"])
        self.assertEqual(self.origin_head(), self.old_head)
        self.assertFalse(self.seen["worktree"].exists())  # the clone is always removed
        kept = [Path(path) for path, entry in lead._load_clones().items() if entry["kept"]]
        self.assertEqual(len(kept), 1)
        self.assertEqual((kept[0] / "shared").read_text(), "both\n")
        self.assertFalse(any(p.name.lower() == ".git" for p in kept[0].rglob("*")))

    def test_the_rebase_clone_has_the_branch_and_main_as_the_lead_fetched_them(self):
        def look(worktree):
            self.clone_seen = {"head": git(worktree, "rev-parse", "HEAD"), "main": git(worktree, "rev-parse", "origin/main"),
                               "remote": git(worktree, "remote"), "branch": git(worktree, "rev-parse", "--abbrev-ref", "HEAD")}
            self.resolve(worktree)
        self.run_rebase(look)
        self.assertEqual(self.clone_seen["head"], self.old_head)
        self.assertEqual(self.clone_seen["branch"], self.BRANCH)
        self.assertEqual(self.clone_seen["remote"], "")
        self.assertEqual(self.clone_seen["main"], git(self.origin, "rev-parse", "main"))  # T, main as fetched

    def test_rebase_clone_is_registered_for_the_busy_checks_while_it_runs(self):
        def look(worktree):
            self.during = lead._worktree_branches(self.repo)
            self.resolve(worktree)
        self.run_rebase(look)
        self.assertIn(self.BRANCH, self.during)
        self.assertNotIn(self.BRANCH, lead._worktree_branches(self.repo))

    def test_instructions_describe_the_clone_the_worker_really_has(self):
        text = lead.REBASE_INSTRUCTIONS
        self.assertIn("clone", text)
        self.assertIn("no remote", text)
        self.assertNotIn("already fetched", text)
        self.assertIn("commits them onto origin/main itself", text)

    def test_instructions_say_nothing_can_be_staged(self):
        self.run_rebase(self.resolve)
        self.assertIn("git rebase --abort", lead.REBASE_INSTRUCTIONS)
        self.assertIn(".claude/", lead.REBASE_INSTRUCTIONS)

    def test_branch_moved_on_origin_loses_the_lease(self):
        def moved(worktree):
            self.resolve(worktree)
            self.make_pr_branch(self.BRANCH, "late", "late\n")
        out = self.run_rebase(moved)
        self.assertEqual(out["outcome"], "Blocked")
        self.assertIn("stale info", out["reason"])

    def test_usage_limit_pauses_without_blocking(self):
        out = self.run_rebase(lambda w: {"status": runner.LIMIT_STATUS, "question": None, "resets_at": None})
        self.assertEqual((out["ok"], out["reason"]), (False, "paused"))
        self.assertIsNotNone(lead.active_pause())
        self.assertEqual(self.rows()[0]["outcome"], "Ready")
        self.assertTrue(lead.rebase_refused_path().exists())

    def test_paused_rebase_reports_the_staged_copy(self):
        def limited(worktree):
            (worktree / ".venture-staged").mkdir()
            (worktree / ".venture-staged/CLAUDE.md").write_text("doc\n")
            return {"status": runner.LIMIT_STATUS, "question": None, "resets_at": None}
        out = self.run_rebase(limited)
        self.assertEqual((Path(out["staged_copy"]) / "CLAUDE.md").read_text(), "doc\n")

    def test_pause_refuses_before_any_run(self):
        lead.set_pause(None, "test")
        self.assertEqual(self.run_rebase(lambda w: None)["reason"], "paused")
        self.assertEqual(self.seen, {})
        self.assertTrue(lead.rebase_refused_path().exists())

    def test_gate_starts_a_lead_for_the_refused_rebase_once_the_pause_ends(self):
        lead.cmd_lead_start(self.config)
        lead.set_pause(None, "test")
        self.run_rebase(lambda w: None)
        self.assertEqual(lead.cmd_gate(self.config)["decision"], "wait")
        lead.pause_path().write_text(json.dumps({"until": lead.iso(lead.now_utc() - timedelta(minutes=1))}))
        self.assertEqual(lead.cmd_gate(self.config)["signal"], "rebase")
        lead.cmd_lead_start(self.config)
        self.assertEqual(lead.cmd_gate(self.config)["decision"], "wait")

    def test_refused_rebase_waits_out_a_spent_day_limit(self):
        lead.cmd_lead_start(self.config)
        lead.rebase_refused_path().write_text("VEN-1\n")
        self.config.limits.max_runs_per_day = 1
        report.append_run(self.config.log_dir, "VEN-2", "dev", 1, 1, 0.1, "Review")
        self.assertEqual(lead.cmd_gate(self.config)["decision"], "wait")
        self.assertTrue(lead.rebase_refused_path().exists())

    def test_day_limit_refusal_is_no_rebase_signal(self):
        self.config.limits.max_runs_per_day = 1
        report.append_run(self.config.log_dir, "VEN-2", "dev", 1, 1, 0.1, "Review")
        self.assertEqual(self.run_rebase(lambda w: None)["reason"], "day_limit")
        self.assertFalse(lead.rebase_refused_path().exists())

    def test_no_slot_refuses(self):
        self.config.limits.max_parallel = 1
        self.branch("VEN-9", "a")
        self.assertEqual(self.run_rebase(lambda w: None)["reason"], "no_slot")

    def test_branch_in_a_worktree_is_busy(self):
        git(self.repo, "fetch", "-q", "origin")
        git(self.repo, "worktree", "add", "-q", str(self.dir / "wt"), "-b", self.BRANCH, f"origin/{self.BRANCH}")
        self.assertEqual(self.run_rebase(lambda w: None)["reason"], "busy")

    def test_rerun_after_a_failed_local_rebase_starts_from_origin(self):
        self.run_rebase(lambda w: {"status": "INCOMPLETE", "question": None})
        self.assertEqual(self.run_rebase(self.resolve)["outcome"], "Review")

    def test_non_task_branch_is_an_error(self):
        with self.assertRaises(lead.LeadError):
            lead.cmd_rebase(self.config, "VEN-1", REPO, "main")


class BaseBranchBase(ParallelBase):
    """VEN-51: the repo's base branch is `dev`, on origin, one commit behind nothing yet (the same commit as main)."""
    BASE = "dev"

    def setUp(self):
        super().setUp()
        git(self.origin, "branch", self.BASE, "main")
        self.config.repos_base_branch = {REPO: self.BASE}

    def push_from(self, parent, branch, path, text):
        """A commit that sets `path` on top of origin/<parent>, pushed as `branch`; returns its sha."""
        seed = self.dir / "seed"
        git(seed, "fetch", "-q", "origin")
        git(seed, "checkout", "-q", "-B", "scratch", f"origin/{parent}")
        (seed / path).write_text(text)
        git(seed, "add", path)
        git(seed, "commit", "-qm", f"{branch} sets {path}")
        git(seed, "push", "-qf", "origin", f"scratch:refs/heads/{branch}")
        return git(seed, "rev-parse", "HEAD")


class BaseBranchConflictsTest(BaseBranchBase):
    BRANCH = "task/VEN-1-a"

    def conflicts(self):
        path = self.dir / "prs.json"
        path.write_text(json.dumps({REPO: [{"number": 1, "head": self.BRANCH, "sha": "1", "state": "open"}]}))
        out = lead.cmd_conflicts(self.config, path)
        self.assertTrue(out["ok"], out["errors"])
        return out["conflicts"]

    def test_a_pr_that_conflicts_with_main_but_not_with_the_base_is_not_reported(self):
        self.push_from(self.BASE, self.BRANCH, "shared", "branch\n")
        self.push_from("main", "main", "shared", "main\n")  # main moves; dev does not
        self.assertEqual(self.conflicts(), [])
        self.config.repos_base_branch = {}  # the same PR against main (the default) does conflict
        self.assertEqual(self.conflicts(), [{"repo": REPO, "ref": "VEN-1", "branch": self.BRANCH, "number": 1}])

    def test_a_pr_that_conflicts_with_the_base_is_reported(self):
        self.push_from(self.BASE, self.BRANCH, "shared", "branch\n")
        self.push_from(self.BASE, self.BASE, "shared", "dev\n")  # dev moves; main does not
        self.assertEqual(self.conflicts(), [{"repo": REPO, "ref": "VEN-1", "branch": self.BRANCH, "number": 1}])
        self.config.repos_base_branch = {}  # against main it merges cleanly
        self.assertEqual(self.conflicts(), [])


class BaseBranchRebaseTest(BaseBranchBase):
    BRANCH = "task/VEN-1-a"

    def setUp(self):
        super().setUp()
        self.old_head = self.push_from(self.BASE, self.BRANCH, "shared", "branch\n")
        self.dev = self.push_from(self.BASE, self.BASE, "shared", "dev\n")
        self.main = self.push_from("main", "main", "shared", "main\n")  # main moves on its own, differently
        self.titles = []

    def run_rebase(self, behaviour):
        def fake(worktree, title, spec, log_dir, **kwargs):
            log_dir.mkdir(parents=True, exist_ok=True)
            self.titles.append(title)
            behaviour(worktree)
            return {"status": "COMPLETE", "question": None, "cost_usd": 0.5, "num_turns": 3, "duration_sec": 9,
                    "model": kwargs["model"]}
        with mock.patch.object(lead.runner, "run_claude", side_effect=fake):
            return lead.cmd_rebase(self.config, "VEN-1", REPO, self.BRANCH)

    @staticmethod
    def resolve(worktree):
        # in the clone, origin/main is the task's base: here dev's tip
        subprocess.run(["git", "-C", str(worktree), "rebase", "origin/main"], capture_output=True)
        (worktree / "shared").write_text("both\n")
        git(worktree, "add", "shared")
        subprocess.run(["git", "-C", str(worktree), "-c", "core.editor=true", "rebase", "--continue"],
                       capture_output=True, check=True)

    def test_the_branch_is_rebased_onto_the_base_not_onto_main(self):
        out = self.run_rebase(self.resolve)
        self.assertEqual((out["outcome"], out["reason"]), ("Review", None))
        self.assertEqual(git(self.origin, "rev-parse", self.BRANCH), out["head"])
        self.assertEqual(git(self.origin, "rev-parse", f"{out['head']}^"), self.dev)  # one commit on dev's tip
        self.assertNotEqual(self.dev, self.main)
        self.assertEqual(git(self.origin, "show", f"{out['head']}:shared"), "both")
        main_in_head = subprocess.run(["git", "-C", str(self.origin), "merge-base", "--is-ancestor", self.main,
                                       out["head"]])
        self.assertEqual(main_in_head.returncode, 1)  # main's commit did not come along

    def test_the_run_is_titled_with_the_base(self):
        self.run_rebase(self.resolve)
        self.assertEqual(self.titles, [f"Rebase {self.BRANCH} onto dev"])

    def test_the_refusal_for_files_of_the_old_branch_names_the_base_and_not_main(self):
        out = self.run_rebase(lambda worktree: None)  # claims it is done; `shared` was changed by both
        self.assertEqual((out["outcome"], out["reason"]),
                         ("Blocked", "the rebase did not keep dev's changes: the files are those of the branch "
                                     "before the rebase"))
        self.assertEqual(git(self.origin, "rev-parse", self.BRANCH), self.old_head)  # nothing was pushed

    def test_the_refusal_for_paths_that_differ_from_the_base_names_the_base_and_not_main(self):
        self.push_from(self.BASE, self.BASE, "other", "dev only\n")  # dev moves in a file the branch never touched
        out = self.run_rebase(lambda worktree: None)
        self.assertEqual(out["outcome"], "Blocked")
        self.assertIn("the rebase did not keep dev's changes: other differ from dev and were not changed by this "
                      "branch", out["reason"])
        self.assertNotIn("main", out["reason"])
        self.assertEqual(git(self.origin, "rev-parse", self.BRANCH), self.old_head)

    def test_the_refusals_of_the_default_base_still_say_main(self):
        self.config.repos_base_branch = {}
        out = self.run_rebase(lambda worktree: None)
        self.assertEqual(out["reason"], "the rebase did not keep main's changes: the files are those of the branch "
                                        "before the rebase")
        self.push_from("main", "main", "other", "main only\n")
        out = self.run_rebase(lambda worktree: None)
        self.assertIn("the rebase did not keep main's changes: other differ from main and were not changed by this "
                      "branch", out["reason"])

    def test_the_instructions_speak_of_the_base_branch_not_of_main(self):
        text = lead.REBASE_INSTRUCTIONS
        self.assertNotIn("conflicts with main", text)
        self.assertIn("conflicts with its base branch", text)
        self.assertIn("`origin/main` is the current base branch", text)  # the clone's name for it, said as such
        self.assertIn("git rebase origin/main", text)  # the command the worker runs is unchanged

    def test_the_default_still_rebases_onto_main_with_the_default_title(self):
        self.config.repos_base_branch = {}
        out = self.run_rebase(self.resolve)
        self.assertEqual(git(self.origin, "rev-parse", f"{out['head']}^"), self.main)
        self.assertEqual(self.titles, [f"Rebase {self.BRANCH} onto main"])


class BaseBranchReviewTest(test_review.ReviewTestBase):
    """VEN-51: the review judges, and a GO is pinned to, the diff against origin/<base>, and the fix runs on it."""
    BASE = "dev"

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(runner, "ORCHESTRATOR_REPO", self.dir / "not-ours")
        patcher.start()
        self.addCleanup(patcher.stop)
        seed = self.dir / "seed"
        git(seed, "checkout", "-q", "-B", "scratch", "origin/main")
        (seed / "dev-only.txt").write_text("dev\n")
        git(seed, "add", "dev-only.txt")
        git(seed, "commit", "-qm", "dev's own commit")
        git(seed, "push", "-q", "origin", f"scratch:refs/heads/{self.BASE}")
        self.dev = git(seed, "rev-parse", "HEAD")
        self.config.repos_base_branch = {"venture/ii": self.BASE}

    def test_the_reviewer_sees_only_the_task_and_the_go_is_pinned_to_the_diff_against_the_base(self):
        self.with_pr()
        self.assertEqual(lead.get_worker("VEN-14")["base"], self.dev)
        self.assertEqual(self.review("go")["verdict"], "GO")
        stdin = self.calls()[-1]["stdin"]
        self.assertIn("hello.txt", stdin)
        self.assertNotIn("dev-only.txt", stdin)
        branch = test_review.BRANCH
        pinned = lead._merge_entries()["VEN-14"]["go"]["diff_id"]
        self.assertEqual(pinned, merge._diff_id(self.repo, f"origin/{self.BASE}", branch))
        self.assertNotEqual(pinned, merge._diff_id(self.repo, "origin/main", branch))

    def test_an_empty_diff_against_the_base_is_said_with_the_base(self):
        self.with_pr()
        git(self.origin, "update-ref", f"refs/heads/{self.BASE}", test_review.BRANCH)  # the base now holds the branch
        result = self.review("go")
        self.assertEqual(result["outcome"], "Blocked")
        self.assertIn(f"no diff against origin/{self.BASE}", result["reason"])
        self.assertEqual(self.modes(), [])  # no reviewer was started

    def test_the_fix_clone_is_made_with_the_base_as_its_target(self):
        self.with_pr()
        with mock.patch.object(runner, "make_clone", wraps=runner.make_clone) as make_clone:
            self.review("block", "fix", "go")
        targets = [call.kwargs["target"] for call in make_clone.call_args_list]
        self.assertEqual(targets, [self.dev])  # one clone, for the fix, with `origin/main` there = dev's tip


class DefaultsTest(ParallelBase):
    def test_second_slot_is_free_by_default(self):
        self.branch("VEN-1", "a")
        self.assertEqual(lead.cmd_workers(self.config)["free_slots"], 1)
