import contextlib
import io
import itertools
import json
import os
import subprocess
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from orchestrator import lead, runner
from orchestrator.tests.test_lead import LeadTestBase
from orchestrator.tests.test_runner import FAKE_CLAUDE, git

BRANCH = "task/VEN-14-smoke-add-line"
MARKER = "WORKER-TEXT-MARKER"
BLOCK_REF_UPDATES = '#!/bin/sh\n[ "$1" = prepared ] && exit 1\nexit 0\n'
NOW = datetime(2026, 10, 30, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=8)


class WipTestBase(LeadTestBase):
    def setUp(self):
        super().setUp()
        # A rerun inside one second would otherwise share the log dir of the run before it.
        stamps = itertools.count(1)
        patcher = mock.patch.object(lead, "stamp", side_effect=lambda at=None: f"20261031T{next(stamps):06d}Z")
        patcher.start()
        self.addCleanup(patcher.stop)

    def worktree(self, ref="VEN-14"):
        """Where a test writes files as the worker would: its clone while that exists (a finish takes what it holds,
        as it does for a crashed run), after that the intake."""
        worker = lead.get_worker(ref)
        return Path(worker["clone"]) if worker.get("clone") else Path(worker["intake"])

    def logs(self, ref="VEN-14"):
        return Path(lead.get_worker(ref)["log_dir"])

    def run_json(self, ref="VEN-14", **fields):
        lead._write_json(self.logs(ref) / "run.json", {"status": "INCOMPLETE", "timed_out": False, **fields})

    def final_text(self, value, ref="VEN-14"):
        event = json.dumps({"type": "result", "result": value})
        (self.logs(ref) / runner.STREAM_LOG).write_text(event + "\n", encoding="utf-8")

    def commit(self, name="done.txt", message="partial", ref="VEN-14"):
        """A commit on the branch, made in the intake (a worker's own commits are not taken, only its files)."""
        intake = self.intake(ref)
        (intake / name).write_text(f"{name}\n")
        git(intake, "add", name)
        git(intake, "commit", "-qm", message)

    def stopped(self, ref="VEN-14"):
        """A timed-out run with a dirty tree, finished Blocked; returns its log dir."""
        self.spawned(ref)
        log_dir = self.logs(ref)
        (self.worktree(ref) / "first.txt").write_text("first\n")
        self.run_json(ref, timed_out=True)
        self.final_text(f"{MARKER}\nDEV_RESULT: INCOMPLETE", ref)
        lead.cmd_finish(self.config, ref, "Blocked")
        return log_dir

    def move_main(self, name="main.txt", text="main\n"):
        seed = self.dir / "seed"
        (seed / name).write_text(text)
        git(seed, "add", name)
        git(seed, "commit", "-qm", f"main: {name}")
        git(seed, "push", "-q", "origin", "HEAD:main")
        return git(seed, "rev-parse", "HEAD")

    def subjects(self, branch=BRANCH):
        return git(self.repo, "log", "--format=%s", f"origin/main..{branch}").splitlines()

    def body(self, branch=BRANCH):
        return git(self.repo, "log", "-1", "--format=%b", branch)

    def tree(self, branch=BRANCH):
        return git(self.repo, "-c", "core.quotepath=off", "ls-tree", "-r", "--name-only", branch).splitlines()

    def hook(self, name, body):
        path = self.repo / ".git" / "hooks" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(body)
        path.chmod(0o755)


class FinishKeepsWorkTest(WipTestBase):
    def test_real_timeout_leaves_patch_and_wip_commit_and_nothing_on_origin(self):
        body = FAKE_CLAUDE.replace('elif mode == "sleep":',
                                   'elif mode == "dirty-sleep":\n    open("draft.txt", "w").write("wip\\n")\n'
                                   '    time.sleep(60)\nelif mode == "sleep":')
        (self.dir / "bin" / "claude").write_text(body)
        self.config.limits.task_timeout_min = 0.03
        self.spawned()
        log_dir, worktree = self.logs(), self.worktree()
        with mock.patch.dict(os.environ, {"FAKE_MODE": "dirty-sleep"}), contextlib.redirect_stdout(io.StringIO()):
            result = lead.cmd_worker_run(self.config, "VEN-14")
        self.assertTrue(result["timed_out"])

        out = lead.cmd_finish(self.config, "VEN-14", "Blocked")

        self.assertEqual(out["branch"], BRANCH)
        self.assertNotIn("wip_error", out)
        patch = log_dir / "uncommitted.patch"
        self.assertIn("draft.txt", patch.read_text())
        git(self.repo, "apply", "--check", str(patch))
        self.assertEqual(self.subjects(), ["VEN-14: WIP (timeout)"])
        self.assertEqual(git(self.repo, "show", f"{BRANCH}:draft.txt"), "wip")
        self.assertFalse(worktree.exists())
        self.assertNotIn(str(worktree), git(self.repo, "worktree", "list"))
        self.assertEqual(git(self.origin, "branch", "--list", "task/*"), "")
        self.assertEqual(lead.load_registry()["workers"], {})

    def test_crash_without_run_json(self):
        self.spawned()
        (self.worktree() / "draft.txt").write_text("x\n")
        lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.assertEqual(self.subjects(), ["VEN-14: WIP (crash)"])
        self.assertTrue(self.body().startswith("stop reason: crash\n"))

    def test_incomplete_status_of_a_real_run(self):
        self.worker_ran(mode="dirty")
        lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.assertEqual(self.subjects(), ["VEN-14: WIP (incomplete)"])
        self.assertTrue(self.body().startswith("stop reason: incomplete\n"))

    def test_rate_limited_going_back_to_ready(self):
        self.worker_ran(mode="limit")
        (self.worktree() / "draft.txt").write_text("x\n")
        out = lead.cmd_finish(self.config, "VEN-14", "Ready")
        self.assertEqual(out["branch"], BRANCH)
        self.assertEqual(self.subjects(), ["VEN-14: WIP (rate_limited)"])
        self.assertTrue(self.body().startswith("stop reason: rate_limited\n"))

    def test_body_has_question_error_and_a_capped_result_tail(self):
        self.spawned()
        (self.worktree() / "draft.txt").write_text("x\n")
        self.run_json(status="BLOCKED", question="Use A or B?", error="git exploded")
        self.final_text("HEAD" + "Z" * lead.WIP_RESULT_MAX + "TAIL")
        lead.cmd_finish(self.config, "VEN-14", "Blocked")
        report, _, tail = self.body().partition("\n\n")
        self.assertIn("question: Use A or B?", report.splitlines())
        self.assertIn("error: git exploded", report.splitlines())
        self.assertEqual(tail, "Z" * (lead.WIP_RESULT_MAX - 4) + "TAIL")

    def test_nul_in_worker_text_is_removed(self):
        self.spawned()
        (self.worktree() / "draft.txt").write_text("x\n")
        self.run_json(question="que\0stion")
        self.final_text("be\0fore")
        out = lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.assertNotIn("wip_error", out)
        self.assertIn("question: question", self.body())
        self.assertIn("before", self.body())

    def test_odd_result_values_are_tolerated(self):
        for value in (42, None, ["list"], {"a": 1}, "lone \ud800 surrogate"):
            with self.subTest(value):
                self.spawned()
                (self.worktree() / "draft.txt").write_text("x\n")
                self.run_json()
                self.final_text(value)
                out = lead.cmd_finish(self.config, "VEN-14", "Blocked")
                self.assertNotIn("wip_error", out)
                self.assertEqual(self.subjects(), ["VEN-14: WIP (incomplete)"])
                self.assertTrue(self.body().startswith("stop reason: incomplete\n"))
                git(self.repo, "branch", "-qD", BRANCH)

    def test_committed_work_on_a_clean_tree_gets_an_empty_wip_commit(self):
        self.spawned()
        self.commit()
        log_dir = self.logs()
        out = lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.assertEqual(out["branch"], BRANCH)
        self.assertEqual(self.subjects(), ["VEN-14: WIP (crash)", "partial"])
        self.assertEqual(git(self.repo, "rev-parse", f"{BRANCH}^{{tree}}"),
                         git(self.repo, "rev-parse", f"{BRANCH}~1^{{tree}}"))
        self.assertFalse((log_dir / "uncommitted.patch").exists())

    def test_clean_branch_without_commits_is_deleted(self):
        for outcome in ("Ready", "Blocked"):
            with self.subTest(outcome):
                self.worker_ran(mode="blocked")
                log_dir = self.logs()
                out = lead.cmd_finish(self.config, "VEN-14", outcome)
                self.assertIsNone(out["branch"])
                self.assertEqual(git(self.repo, "branch", "--list", "task/*"), "")
                self.assertFalse((log_dir / "uncommitted.patch").exists())
                self.assertFalse((log_dir / "wip-message.txt").exists())

    def test_unspawned_entry_with_commits_gets_no_wip_commit(self):
        self.prepared()
        self.commit()
        out = lead.cmd_finish(self.config, "VEN-14", "Ready")
        self.assertEqual(out["branch"], BRANCH)
        self.assertEqual(self.subjects(), ["partial"])

    def test_pushed_branch_gets_the_patch_only(self):
        self.spawned()
        self.commit()
        git(self.worktree(), "push", "-q", "origin", BRANCH)
        tip = git(self.repo, "rev-parse", BRANCH)
        log_dir = self.logs()
        (self.worktree() / "draft.txt").write_text("x\n")
        out = lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.assertEqual(out["branch"], BRANCH)
        self.assertEqual(git(self.repo, "rev-parse", BRANCH), tip)
        self.assertIn("draft.txt", (log_dir / "uncommitted.patch").read_text())

    def test_failing_commit_hooks_do_not_stop_the_wip_commit(self):
        self.spawned()
        self.hook("pre-commit", "#!/bin/sh\nexit 1\n")
        self.hook("commit-msg", "#!/bin/sh\nexit 1\n")
        with self.assertRaises(subprocess.CalledProcessError):  # the hooks do apply to a plain git in the intake
            git(self.intake(), "commit", "-q", "--allow-empty", "-m", "x")
        (self.worktree() / "draft.txt").write_text("x\n")
        out = lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.assertNotIn("wip_error", out)
        self.assertEqual(self.subjects(), ["VEN-14: WIP (crash)"])

    def test_outcome_review_keeps_nothing_extra(self):
        self.worker_ran(mode="dirty")
        log_dir = self.logs()
        out = lead.cmd_finish(self.config, "VEN-14", "Review")
        self.assertEqual(out["branch"], BRANCH)
        self.assertEqual(self.subjects(), [])
        self.assertFalse((log_dir / "uncommitted.patch").exists())

    def test_relative_log_dir(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.dir)
        self.config.log_dir = Path("rel-logs")
        self.spawned()
        log_dir = self.logs()
        self.assertFalse(log_dir.is_absolute())
        (self.worktree() / "draft.txt").write_text("x\n")
        out = lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.assertNotIn("wip_error", out)
        self.assertEqual(self.subjects(), ["VEN-14: WIP (crash)"])
        self.assertTrue((self.dir / log_dir / "uncommitted.patch").exists())


class StagedTest(WipTestBase):
    """A stopped run's staged files are copied to its log dir before the worktree is removed (ORC-32)."""

    def stage(self, ref="VEN-14", text="doc\n"):
        path = self.worktree(ref) / ".venture-staged/dot-claude/docs/x.md"
        path.parent.mkdir(parents=True)
        path.write_text(text)

    def test_every_stopped_outcome_keeps_the_staged_files(self):
        cases = (("Blocked", {"timed_out": True}), ("Blocked", {}), ("Ready", {"status": "RATE_LIMITED"}))
        for index, (outcome, run) in enumerate(cases):
            with self.subTest(outcome=outcome, run=run):
                ref = f"VEN-{20 + index}"
                self.spawned(ref)
                self.stage(ref, f"doc {index}\n")
                self.run_json(ref, **run)
                log_dir = self.logs(ref)
                out = lead.cmd_finish(self.config, ref, outcome)
                copy = Path(out["staged_copy"])
                self.assertEqual(copy, log_dir / "venture-staged")
                self.assertEqual((copy / "dot-claude/docs/x.md").read_text(), f"doc {index}\n")
                self.assertNotIn("junk_left", out)

    def test_staged_files_are_in_neither_the_wip_commit_nor_the_patch(self):
        self.spawned()
        self.stage()
        (self.worktree() / "good.txt").write_text("good\n")
        out = lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.assertEqual(git(self.repo, "ls-tree", "-r", "--name-only", BRANCH), "README\ngood.txt")
        self.assertNotIn("venture-staged", (Path(out["staged_copy"]).parent / "uncommitted.patch").read_text())
        self.assertNotIn("junk_left", out)

    def test_nothing_staged_nothing_reported(self):
        self.spawned()
        (self.worktree() / "good.txt").write_text("good\n")
        self.assertNotIn("staged_copy", lead.cmd_finish(self.config, "VEN-14", "Blocked"))


class JunkTest(WipTestBase):
    def test_junk_is_in_neither_commit_nor_patch(self):
        self.spawned()
        log_dir = self.logs()
        (self.worktree() / ".env").write_text("TOKEN=secret-value\n")
        (self.worktree() / "good.txt").write_text("good\n")
        out = lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.assertEqual(out["junk_left"], [".env"])
        self.assertEqual(sorted(self.tree()), ["README", "good.txt"])
        patch = (log_dir / "uncommitted.patch").read_text()
        self.assertIn("good.txt", patch)
        self.assertNotIn(".env", patch)
        self.assertNotIn("secret-value", patch)

    def test_non_ascii_junk_path(self):
        self.spawned()
        log_dir = self.logs()
        (self.worktree() / "logs-é").mkdir()
        (self.worktree() / "logs-é" / "report.log").write_text("x\n")
        (self.worktree() / "good.txt").write_text("good\n")
        out = lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.assertEqual(out["junk_left"], ["logs-é/report.log"])
        self.assertEqual(sorted(self.tree()), ["README", "good.txt"])
        self.assertNotIn("report.log", (log_dir / "uncommitted.patch").read_text())

    def test_junk_with_a_name_not_in_utf8_is_in_neither_commit_nor_patch(self):
        self.spawned()
        log_dir = self.logs()
        bad = os.fsdecode(b"debug\xff.log")
        (self.worktree() / bad).write_text("secret-value\n")
        (self.worktree() / "good.txt").write_text("good\n")
        out = lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.assertEqual(out["junk_left"], ["debug\\xff.log"])
        self.assertEqual(sorted(self.tree()), ["README", "good.txt"])
        patch = (log_dir / "uncommitted.patch").read_bytes()
        self.assertIn(b"good.txt", patch)
        self.assertNotIn(b"debug", patch)
        self.assertNotIn(b"secret-value", patch)

    def test_bracket_in_a_junk_name_is_literal(self):
        self.prepared()
        log_dir = self.logs()
        (self.worktree() / "a[1].log").write_text("junk\n")
        (self.worktree() / "a1.log").write_text("kept\n")
        self.intake()  # the clone's files taken
        saved = runner.save_uncommitted(self.worktree(), log_dir, junk=lambda paths: [p for p in paths if p == "a[1].log"])
        self.assertTrue(saved)
        self.assertEqual(git(self.worktree(), "diff", "--cached", "--name-only"), "a1.log")
        patch = (log_dir / "uncommitted.patch").read_text()
        self.assertIn("a1.log", patch)
        self.assertNotIn("a[1].log", patch)

    def test_the_patch_of_a_file_not_in_utf8_keeps_its_bytes_and_applies(self):
        self.prepared()
        log_dir = self.logs()
        wt = self.intake()
        latin1 = "café, déjà vu\n".encode("latin-1")
        (wt / "notes.txt").write_bytes(latin1)
        self.assertTrue(runner.save_uncommitted(wt, log_dir))
        patch = log_dir / "uncommitted.patch"
        self.assertIn(latin1, patch.read_bytes())
        self.assertNotIn("�".encode("utf-8"), patch.read_bytes())
        git(wt, "reset", "-q", "--hard")  # the saved work is gone from the tree, and the patch brings it back
        self.assertFalse((wt / "notes.txt").exists())
        git(wt, "apply", str(patch))
        self.assertEqual((wt / "notes.txt").read_bytes(), latin1)

    def test_bracket_in_a_junk_name_spares_an_allowed_file(self):
        # `.env.[e]xample` is junk; as a glob it would also unstage the allowed .env.example.
        self.spawned()
        (self.worktree() / ".env.[e]xample").write_text("TOKEN=secret-value\n")
        (self.worktree() / ".env.example").write_text("TOKEN=\n")
        out = lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.assertEqual(out["junk_left"], [".env.[e]xample"])
        self.assertEqual(sorted(self.tree()), [".env.example", "README"])

    def test_junk_only_saves_nothing(self):
        self.prepared()
        (self.worktree() / ".env").write_text("x\n")
        self.intake()
        log_dir = self.dir / "only-junk"
        self.assertIs(runner.save_uncommitted(self.worktree(), log_dir, junk=lead.find_junk), False)
        self.assertFalse((log_dir / "uncommitted.patch").exists())

    def test_finish_with_junk_only_makes_no_commit(self):
        self.spawned()
        log_dir = self.logs()
        (self.worktree() / ".env").write_text("x\n")
        out = lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.assertEqual(out["junk_left"], [".env"])
        self.assertIsNone(out["branch"])
        self.assertEqual(git(self.repo, "branch", "--list", "task/*"), "")
        self.assertFalse((log_dir / "uncommitted.patch").exists())
        self.assertFalse((log_dir / "wip-message.txt").exists())


class FinishFailureTest(WipTestBase):
    def test_failed_commit_reports_the_kept_worktree_without_body_text(self):
        self.spawned()
        worktree, log_dir = self.intake(), self.logs()
        (worktree / "draft.txt").write_text("x\n")
        self.run_json(question=f"{MARKER} question")
        self.final_text(f"{MARKER} result")
        real = runner.wgit

        def failing(repo, *args, **kwargs):  # the orchestrator's Git runs no hooks, so a failure is injected
            if "commit" in args and "--allow-empty" in args:
                raise runner.RunnerError("git commit -q --no-verify --allow-empty: boom")
            return real(repo, *args, **kwargs)

        with mock.patch.object(runner, "wgit", side_effect=failing):
            out = lead.cmd_finish(self.config, "VEN-14", "Blocked")

        self.assertTrue(out["wip_error"])
        self.assertNotIn(MARKER, out["wip_error"])
        self.assertEqual(out["worktree"], str(worktree))
        self.assertEqual(out["branch"], BRANCH)
        self.assertEqual((worktree / "draft.txt").read_text(), "x\n")
        self.assertTrue((log_dir / "uncommitted.patch").exists())
        self.assertEqual(lead.load_registry()["workers"], {})

    def test_stale_index_lock_keeps_the_worktree(self):
        self.spawned()
        worktree = self.intake()
        (worktree / "draft.txt").write_text("x\n")
        (worktree / git(worktree, "rev-parse", "--git-path", "index.lock")).write_text("")
        out = lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.assertIn("index.lock", out["wip_error"])
        self.assertEqual(out["worktree"], str(worktree))
        self.assertTrue((worktree / "draft.txt").exists())
        self.assertEqual(lead.load_registry()["workers"], {})

    def test_failed_branch_delete_drops_the_entry_and_keeps_the_name(self):
        self.spawned()
        worktree = self.worktree()
        self.hook("reference-transaction", BLOCK_REF_UPDATES)
        out = lead.cmd_finish(self.config, "VEN-14", "Ready")
        self.assertTrue(out["wip_error"])
        self.assertEqual(out["branch"], BRANCH)
        self.assertNotIn("worktree", out)  # it went first and nothing was in it
        self.assertFalse(worktree.exists())
        self.assertEqual(git(self.repo, "branch", "--list", BRANCH).strip("*+ "), BRANCH)
        self.assertEqual(lead.load_registry()["workers"], {})


class ResumeTest(WipTestBase):
    def test_rerun_continues_on_the_branch_rebased_on_new_main(self):
        self.stopped()
        new_main = self.move_main()

        worker = self.prepared()

        self.assertEqual(worker["branch"], BRANCH)
        self.assertEqual(worker["base"], new_main)
        # snap_base is the commit the clone was made from (the rebased WIP head), base stays origin/main (T5)
        self.assertEqual(worker["snap_base"], git(self.repo, "rev-parse", BRANCH))
        self.assertNotEqual(worker["snap_base"], worker["base"])
        worktree = Path(worker["clone"])
        self.assertEqual((worktree / "first.txt").read_text(), "first\n")
        self.assertEqual((worktree / "main.txt").read_text(), "main\n")
        self.assertEqual(git(worktree, "merge-base", "HEAD", new_main), new_main)
        self.assertEqual(self.subjects(), ["VEN-14: WIP (timeout)"])
        self.assertNotIn(MARKER, json.dumps(worker))

        lead.cmd_spawn(self.config, "VEN-14", self.spec)
        with contextlib.redirect_stdout(io.StringIO()):
            lead.cmd_worker_run(self.config, "VEN-14")
        prompt = (Path(worker["log_dir"]) / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn(lead.CONTINUE_INSTRUCTIONS, prompt)
        self.assertIn("stop reason: timeout", prompt)
        self.assertIn(MARKER, prompt)
        self.assertEqual((Path(worker["log_dir"]) / "spec.md").read_text(), "Do the thing.")

    def test_a_continuation_that_produced_nothing_keeps_the_earlier_wip_branch(self):
        """The snapshot is taken against snap_base (the WIP head); the branch is released against base (T5): an idle
        continuation must not delete the branch that holds the earlier run's work."""
        self.stopped()
        tip = git(self.repo, "rev-parse", BRANCH)
        self.worker_ran(mode="blocked")
        intake = Path(lead.get_worker("VEN-14")["intake"])
        self.assertEqual(git(intake, "status", "--porcelain"), "")  # the worker added and deleted nothing
        out = lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.assertEqual(out["branch"], BRANCH)
        self.assertEqual(git(self.repo, "show", f"{BRANCH}:first.txt"), "first")
        self.assertEqual(git(self.repo, "rev-parse", f"{BRANCH}~1"), tip)  # the second stop adds its own WIP commit

    def test_first_run_has_no_continuation(self):
        worker = self.spawned()
        with contextlib.redirect_stdout(io.StringIO()):
            lead.cmd_worker_run(self.config, "VEN-14")
        self.assertNotIn(lead.CONTINUE_INSTRUCTIONS, (Path(worker["log_dir"]) / "prompt.txt").read_text())

    def test_changed_title_finds_the_old_branch(self):
        self.stopped()
        worker = lead.cmd_branch(self.config, "VEN-14", "A new title", "venture/ii",
                                prs_file=self.branch_prs_file())
        self.assertEqual(worker["branch"], BRANCH)
        self.assertEqual(git(self.repo, "branch", "--list", "task/VEN-14-a-new-title"), "")

    def test_ref_does_not_match_a_longer_ref(self):
        self.stopped("VEN-10")
        other = "task/VEN-10-smoke-add-line"
        tip = git(self.repo, "rev-parse", other)
        worker = self.prepared("VEN-1")
        self.assertEqual(worker["branch"], "task/VEN-1-smoke-add-line")
        self.assertFalse((Path(worker["clone"]) / "first.txt").exists())
        self.assertEqual(git(self.repo, "rev-parse", other), tip)

    def test_empty_wip_commit_survives_a_moved_main(self):
        self.spawned()
        self.commit()
        self.run_json(timed_out=True)
        lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.move_main()
        worker = self.prepared()
        notes = runner.wip_notes(Path(worker["clone"]), "VEN-14", f"{worker['base']}..HEAD")
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0].startswith("stop reason: timeout\n"))
        self.assertEqual(self.subjects(), ["VEN-14: WIP (timeout)", "partial"])

    def test_wip_commit_emptied_by_main_means_no_continuation(self):
        self.stopped()
        self.move_main("first.txt", "first\n")
        worker = self.prepared()
        self.assertEqual(self.subjects(), [])
        self.assertEqual(runner.wip_notes(Path(worker["clone"]), "VEN-14", f"{worker['base']}..HEAD"), [])
        lead.cmd_spawn(self.config, "VEN-14", self.spec)
        with contextlib.redirect_stdout(io.StringIO()):
            lead.cmd_worker_run(self.config, "VEN-14")
        self.assertNotIn(lead.CONTINUE_INSTRUCTIONS, (Path(worker["log_dir"]) / "prompt.txt").read_text())

    def test_rebase_conflict_changes_nothing(self):
        self.stopped()
        self.move_main("first.txt", "something else\n")
        tip = git(self.repo, "rev-parse", BRANCH)
        with self.assertRaises(runner.RunnerError) as caught:
            self.prepared()
        self.assertIn(BRANCH, str(caught.exception))
        self.assertEqual(git(self.repo, "rev-parse", BRANCH), tip)
        self.assertEqual(lead.load_registry()["workers"], {})
        self.assertEqual(list((self.state / "worktrees").iterdir()), [])
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain").count("worktree "), 1)

    def test_same_name_branch_without_wip_still_refuses(self):
        git(self.repo, "branch", BRANCH, "origin/main")
        with self.assertRaisesRegex(runner.RunnerError, "already exists"):
            self.prepared()

    def test_same_name_branch_with_plain_commits_still_refuses(self):
        self.prepared()
        self.commit()
        lead.cmd_finish(self.config, "VEN-14", "Review")
        with self.assertRaisesRegex(runner.RunnerError, "already exists"):
            self.prepared()

    def test_other_branches_of_the_task_without_wip_get_a_new_branch(self):
        for name in ("task/VEN-14-old-title", "task/VEN-14-limit-smoke"):
            git(self.repo, "branch", name, "origin/main")
            git(self.repo, "switch", "-q", name)
            git(self.repo, "commit", "-q", "--allow-empty", "-m", "VEN-14: partial work")
        git(self.repo, "switch", "-q", "main")
        worker = self.prepared()
        self.assertEqual(worker["branch"], BRANCH)
        self.assertEqual(self.subjects(), [])

    def test_second_stop_adds_a_commit_and_the_third_run_reads_the_newest_note(self):
        self.stopped()
        self.worker_ran(mode="dirty")
        lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.assertEqual(self.subjects(), ["VEN-14: WIP (incomplete)", "VEN-14: WIP (timeout)"])
        self.worker_ran()
        prompt = (self.logs() / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn("stop reason: incomplete", prompt)
        self.assertNotIn("stop reason: timeout", prompt)

    def test_a_body_quoting_a_wip_subject_does_not_count(self):
        worker = self.prepared()
        git(self.intake(), "commit", "-q", "--allow-empty", "-m", "normal", "-m", "VEN-14: WIP (timeout)")
        self.assertEqual(runner.wip_notes(self.worktree(), "VEN-14", f"{worker['base']}..HEAD"), [])
        self.assertIsNone(runner.wip_branch(self.repo, "VEN-14"))


class SquashTest(WipTestBase):
    def test_resumed_branch_becomes_one_commit(self):
        self.stopped()
        self.worker_ran()
        worktree, base = self.worktree(), lead.get_worker("VEN-14")["base"]
        (worktree / "leftover.txt").write_text("left\n")

        out = lead.cmd_commit(self.config, "VEN-14", "VEN-14: the feature")

        self.assertTrue(out["ok"])
        self.assertTrue(out["committed_now"])
        self.assertEqual(git(worktree, "log", "--format=%s", f"{base}..HEAD").splitlines(), ["VEN-14: the feature"])
        self.assertEqual(out["commit_subjects"], ["VEN-14: the feature"])  # the worker's own commits are not taken
        self.assertFalse([s for s in out["commit_subjects"] if "WIP" in s])
        self.assertCountEqual(out["changed_files"], ["first.txt", "hello.txt", "leftover.txt"])
        self.assertEqual(lead.get_worker("VEN-14")["status"], "committed")

    def test_resumed_branch_that_nets_to_nothing_is_empty(self):
        self.stopped()
        worker = self.prepared()
        (Path(worker["clone"]) / "first.txt").unlink()  # a deletion the worker made, which the snapshot records
        intake = self.intake()
        out = lead.cmd_commit(self.config, "VEN-14", "VEN-14: the feature")
        self.assertEqual((out["ok"], out["reason"]), (False, "empty"))
        self.assertEqual(git(intake, "rev-parse", "HEAD"), worker["base"])
        self.assertEqual(lead.get_worker("VEN-14")["status"], "prepared")

    def test_junk_refusal_leaves_the_wip_commit_in_place(self):
        self.stopped()
        self.worker_ran()
        (self.worktree() / ".env").write_text("x\n")
        out = lead.cmd_commit(self.config, "VEN-14", "VEN-14: the feature")
        self.assertEqual((out["ok"], out["reason"], out["junk"]), (False, "junk", [".env"]))
        self.assertIn("VEN-14: WIP (timeout)", self.subjects())

    def test_clean_path_keeps_worker_commits(self):
        self.worker_ran()
        self.commit("second.txt", "second")
        out = lead.cmd_commit(self.config, "VEN-14", "VEN-14: not used")
        self.assertTrue(out["ok"])
        self.assertTrue(out["committed_now"])  # the worker's hello.txt, taken as files, is committed here
        self.assertEqual(self.subjects(), ["VEN-14: not used", "second"])
        self.assertEqual(out["commit_subjects"], ["VEN-14: not used", "second"])

    def test_another_tasks_wip_subject_does_not_squash(self):
        self.worker_ran()
        self.commit("second.txt", "VEN-144: WIP (timeout)")
        lead.cmd_commit(self.config, "VEN-14", "VEN-14: not used")
        self.assertEqual(self.subjects(), ["VEN-14: not used", "VEN-144: WIP (timeout)"])


class SelectWipBranchesTest(unittest.TestCase):
    branch = "task/VEN-2-x"

    def select(self, remote=None, local=None, prs=None):
        return lead.select_branches(remote or {}, local or {}, prs or {}, set(), NOW, {self.branch})

    def test_old_local_wip_branch_stays(self):
        chosen = self.select(local={self.branch: ("a1", OLD)}, prs={self.branch: []})
        self.assertEqual(chosen, {"delete": [], "keep": [{"branch": self.branch, "reason": "WIP commit"}]})

    def test_same_branch_without_the_wip_flag_goes(self):
        chosen = lead.select_branches({}, {self.branch: ("a1", OLD)}, {self.branch: []}, set(), NOW)
        self.assertEqual([item["branch"] for item in chosen["delete"]], [self.branch])

    def test_open_pr_rule_is_not_weakened(self):
        chosen = self.select(local={self.branch: ("a1", OLD)}, prs={self.branch: [{"state": "open", "sha": "a1"}]})
        self.assertEqual(chosen["keep"], [{"branch": self.branch, "reason": "open PR"}])

    def test_merged_pr_rule_is_not_weakened(self):
        chosen = self.select(local={self.branch: ("a1", OLD)}, prs={self.branch: [{"state": "merged", "sha": "a1"}]})
        self.assertEqual(chosen["keep"], [])
        self.assertEqual(chosen["delete"], [{"branch": self.branch, "reason": "PR merged", "remote": None, "local": "a1"}])


class PruneWipTest(WipTestBase):
    def old_branch(self, name, subject):
        date = (datetime.now(timezone.utc) - timedelta(days=9)).isoformat()
        git(self.repo, "switch", "-q", "-c", name, "origin/main")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "--allow-empty", "-m", subject], check=True,
                       env={**os.environ, "GIT_COMMITTER_DATE": date})
        git(self.repo, "switch", "-q", "main")
        return git(self.repo, "rev-parse", name)

    def test_old_wip_branch_stays_and_old_plain_branch_goes(self):
        self.old_branch("task/VEN-2-wip", "VEN-2: WIP (timeout)")
        plain = self.old_branch("task/VEN-4-plain", "VEN-4: partial")
        git(self.repo, "push", "-q", "origin", f"{plain}:refs/heads/main")  # a file may delete only what origin has
        git(self.repo, "fetch", "-q", "origin")
        prs_file = self.dir / "prs.json"
        prs_file.write_text(json.dumps({"venture/ii": []}))
        result = lead.cmd_prune(self.config, prs_file=prs_file)
        self.assertTrue(result["ok"], result)
        self.assertTrue(git(self.repo, "branch", "--list", "task/VEN-2-wip"))
        self.assertFalse(git(self.repo, "branch", "--list", "task/VEN-4-plain"))
        self.assertIn({"branch": "task/VEN-2-wip", "reason": "WIP commit"}, result["repos"]["venture/ii"]["keep"])


class FinishLiveRunTest(WipTestBase):
    """C3: a closed tab does not stop `claude`, which leads its own process group; finish stops the recorded one first."""

    def sleeper(self):
        """A process in a group of its own, as a worker's claude is, reaped by a thread (finish is not its parent)."""
        proc = subprocess.Popen(["sleep", "60"], cwd=self.dir, start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        threading.Thread(target=proc.wait, daemon=True).start()
        return proc

    def finish_after_taking_note(self, tab_state=None):
        """Finish VEN-14 as Blocked; returns what was seen of the process when the late take began."""
        seen = {}
        real_take = lead._take

        def take(*args, **kwargs):
            seen["alive_at_take"] = tab_state() if tab_state else None
            return real_take(*args, **kwargs)

        with mock.patch.object(lead, "_take", side_effect=take):
            lead.cmd_finish(self.config, "VEN-14", "Blocked")
        return seen

    def test_a_recorded_live_group_is_killed_before_the_late_take(self):
        self.spawned()
        (self.worktree() / "draft.txt").write_text("x\n")
        proc = self.sleeper()
        lead.record_run_group(self.worktree(), proc.pid)
        entry = lead._load_clones()[str(self.worktree().resolve())]
        self.assertEqual((entry["run_pid"], entry["run_pgid"]), (proc.pid, proc.pid))

        seen = self.finish_after_taking_note(lambda: proc.poll() is None)

        self.assertEqual(seen, {"alive_at_take": False})
        self.assertIsNotNone(proc.poll())
        self.assertEqual(self.subjects(), ["VEN-14: WIP (crash)"])  # the take still kept the work
        self.assertEqual(git(self.repo, "show", f"{BRANCH}:draft.txt"), "x")

    def test_a_record_of_a_process_that_is_gone_or_reused_kills_nothing(self):
        for name, pid_start in (("gone", None), ("reused", "not-the-start-time-of-this-process")):
            with self.subTest(name):
                self.spawned()
                proc = self.sleeper()
                if name == "gone":
                    proc.kill()
                    proc.wait()
                elif lead._proc_start(proc.pid) is None:
                    self.skipTest("this host cannot tell a process's start time")
                key = str(self.worktree().resolve())
                clones = lead._load_clones()
                clones[key].update(run_pid=proc.pid, run_pgid=proc.pid, run_start=pid_start or "1")
                lead._write_json(lead.clones_path(), clones)
                with mock.patch.object(runner, "kill_pgid") as kill:
                    out = lead.cmd_finish(self.config, "VEN-14", "Blocked")
                kill.assert_not_called()
                self.assertNotIn("wip_error", out)
                if name == "reused":
                    self.assertIsNone(proc.poll())  # somebody else's process, untouched
                proc.kill()

    def test_an_entry_without_a_record_or_with_a_damaged_one_finishes_as_before(self):
        for record in ({}, {"run_pid": "x", "run_pgid": None}, {"run_pid": 5, "run_pgid": 1}):
            with self.subTest(record=record):
                self.spawned()
                key = str(self.worktree().resolve())
                clones = lead._load_clones()
                clones[key].update(record)
                lead._write_json(lead.clones_path(), clones)
                with mock.patch.object(runner, "kill_pgid") as kill:
                    out = lead.cmd_finish(self.config, "VEN-14", "Blocked")
                kill.assert_not_called()
                self.assertNotIn("wip_error", out)

    def test_run_streamed_records_the_group_and_clears_it_at_the_end(self):
        calls = []
        with mock.patch.object(lead, "record_run_group", side_effect=lambda *a: calls.append(a)):
            runner.run_streamed([sys.executable, "-c", "pass"], self.dir, self.dir, timeout_min=1)
        self.assertEqual([call[0] for call in calls], [self.dir, self.dir])
        self.assertEqual([call[1] is None for call in calls], [False, True])

    def test_nothing_is_recorded_for_a_directory_with_no_entry(self):
        lead.record_run_group(self.dir / "nowhere", 12345)
        self.assertFalse(lead.clones_path().exists())


if __name__ == "__main__":
    unittest.main()
