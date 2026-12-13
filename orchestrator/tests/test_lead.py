import contextlib
import csv
import fcntl
import io
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import lead, repos, runner
from orchestrator.cli import main
from orchestrator.config import Config, Limits
from orchestrator.tests.test_runner import FAKE_CLAUDE, GIT_ENV, git, seed_sandbox

# Fake herdr: logs argv to HERDR_LOG, keeps live panes in HERDR_ALIVE (one id per line).
FAKE_HERDR = r'''#!/usr/bin/env python3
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
    ok({"root_pane": {"pane_id": "w9:p7", "tab_id": "w9:t7"}, "tab": {"tab_id": "w9:t7"}, "type": "tab_created"})
if args[:2] == ["pane", "get"]:
    ok({"pane": {"pane_id": args[2]}}) if args[2] in alive else err("pane_not_found")
if args[:2] == ["tab", "close"]:
    open(alive_path, "w").write("")
    ok({"type": "ok"})
if args[:2] == ["pane", "run"]:
    ok({"type": "ok"})
if args[:2] == ["pane", "wait-output"]:
    ok({"matched_line": "x"}) if os.environ.get("HERDR_WAIT") == "match" else err("timeout")
err("unknown_command")
'''


def transcript(path: Path, *usages):
    lines = [json.dumps({"type": "user", "message": {"content": "hi"}})]
    for usage, sidechain in usages:
        lines.append(json.dumps({"type": "assistant", "isSidechain": sidechain, "message": {"usage": usage}}))
    path.write_text("\n".join(lines) + "\n")


class LeadTestBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.state = self.dir / "state"
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        for name, body in (("herdr", FAKE_HERDR), ("claude", FAKE_CLAUDE)):
            (bin_dir / name).write_text(body)
            (bin_dir / name).chmod(0o755)
        self.herdr_log = self.dir / "herdr.jsonl"
        self.record = self.dir / "claude.json"
        env = {**GIT_ENV, "VENTURE_STATE_DIR": str(self.state), "HERDR_LOG": str(self.herdr_log),
               "HERDR_ALIVE": str(self.dir / "alive"), "FAKE_RECORD": str(self.record), "FAKE_MODE": "commit",
               "PATH": f"{bin_dir}:{os.environ['PATH']}", "HERDR_WORKSPACE_ID": "w9", "HOME": str(self.dir)}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("VENTURE_ROLE", None)  # the files board reads it; restored with the patched environment
        for name in ("VENTURE_INSTANCE", "VENTURE_CONFIG", "VENTURE_SHARED_DIR"):  # the default instance, its shared dir next to state
            os.environ.pop(name, None)
        seed_sandbox()  # a passing sandbox check for the fake `claude` above: no canary in tests of other things

        self.origin = self.dir / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        seed = self.dir / "seed"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(seed)], check=True, capture_output=True)
        (seed / "README").write_text("seed\n")
        git(seed, "add", "README")
        git(seed, "commit", "-qm", "seed")
        git(seed, "push", "-q", "origin", "HEAD:main")
        self.repo = self.dir / "repo"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.repo)], check=True, capture_output=True)
        self.config = Config(repos={"venture/ii": self.repo}, limits=Limits(task_timeout_min=1, max_turns=5, worker_view="stream"),
                             log_dir=self.dir / "logs")
        self.spec = self.dir / "spec.md"
        self.spec.write_text("Do the thing.")

    def clone(self, ref="VEN-14"):
        """Where the worker runs: a clone, gone after its run is taken."""
        return Path(lead.get_worker(ref)["clone"])

    def intake(self, ref="VEN-14"):
        """The orchestrator's worktree of the branch. A worker that has not run yet is taken as it stands (an
        untouched clone), as `venture worker-run` does after claude; files a test wrote into the clone come along."""
        worker = lead.get_worker(ref)
        if not worker.get("intake"):
            lead._after_run(self.config, worker, {"status": "COMPLETE"})
        return Path(lead.get_worker(ref)["intake"])

    def herdr_calls(self):
        if not self.herdr_log.exists():
            return []
        return [json.loads(line) for line in self.herdr_log.read_text().splitlines()]

    def branch_prs_file(self, prs=()):
        """The repo's PR list for `venture branch`, which refuses without one when gh is not there."""
        path = self.dir / "branch-prs.json"
        path.write_text(json.dumps({"venture/ii": list(prs)}))
        return path

    def prepared(self, ref="VEN-14"):
        return lead.cmd_branch(self.config, ref, "Smoke: add line", "venture/ii", "https://example.com/p",
                               prs_file=self.branch_prs_file())

    def spawned(self, ref="VEN-14"):
        self.prepared(ref)
        return lead.cmd_spawn(self.config, ref, self.spec)

    def worker_ran(self, ref="VEN-14", mode="commit"):
        self.spawned(ref)
        with mock.patch.dict(os.environ, {"FAKE_MODE": mode}), contextlib.redirect_stdout(io.StringIO()) as out:
            lead.cmd_worker_run(self.config, ref)
        return out.getvalue()


class BranchSpawnTest(LeadTestBase):
    def test_branch_registers_prepared_worktree(self):
        worker = self.prepared()
        self.assertEqual(worker["status"], "prepared")
        self.assertEqual(worker["branch"], "task/VEN-14-smoke-add-line")
        self.assertFalse(Path(worker["clone"]).is_relative_to(self.repo.resolve()))
        self.assertTrue(Path(worker["clone"], "README").exists())
        self.assertEqual(worker["base"], git(self.origin, "rev-parse", "main"))
        self.assertEqual(worker["snap_base"], worker["base"])
        self.assertIsNone(worker["intake"])
        self.assertNotIn("worktree", worker)
        # a clone, not a linked worktree: its .git is a directory of its own, and it has no origin
        self.assertTrue(Path(worker["clone"], ".git").is_dir())
        self.assertEqual(git(worker["clone"], "remote"), "")
        self.assertEqual(git(worker["clone"], "rev-parse", "refs/remotes/origin/main"), worker["base"])
        self.assertEqual(git(worker["clone"], "rev-parse", "--abbrev-ref", "HEAD"), worker["branch"])
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain").count("worktree "), 1)
        self.assertEqual(git(self.repo, "rev-parse", worker["branch"]), worker["base"])
        self.assertEqual(lead.load_registry()["workers"]["VEN-14"]["page"], "https://example.com/p")

    def test_branch_twice_is_an_error(self):
        self.prepared()
        with self.assertRaises(lead.LeadError):
            self.prepared()

    def test_bad_ref_is_an_error(self):
        with self.assertRaises(lead.LeadError):
            lead.cmd_branch(self.config, "VEN 1; rm", "T", "venture/ii")

    def test_unmapped_repo_is_an_error(self):
        with self.assertRaises(lead.LeadError):
            lead.cmd_branch(self.config, "VEN-15", "T", "produit")

    def test_spawn_starts_worker_tab_without_lead_role(self):
        worker = self.spawned()
        self.assertEqual((worker["status"], worker["pane"], worker["tab"]), ("running", "w9:p7", "w9:t7"))
        create, run = self.herdr_calls()
        self.assertEqual(create[:2], ["tab", "create"])
        self.assertIn("VENTURE_ROLE=worker", create)
        # the tab's shell is outside the sandbox: its cwd is the log dir, never the clone
        self.assertEqual(create[create.index("--cwd") + 1], worker["log_dir"])
        self.assertEqual(create[create.index("--workspace") + 1], "w9")
        self.assertEqual(run[:3], ["pane", "run", "w9:p7"])
        self.assertIn("worker-run --ref VEN-14", run[3])
        self.assertNotIn(f"{lead.DONE_MARKER} VEN-14", run[3])
        self.assertEqual(Path(worker["log_dir"], "spec.md").read_text(), "Do the thing.")

    def test_spawn_requires_prepared(self):
        self.spawned()
        with self.assertRaises(lead.LeadError):
            lead.cmd_spawn(self.config, "VEN-14", self.spec)


class WorkerWaitTest(LeadTestBase):
    def test_worker_run_writes_result_and_marker_without_lead_role(self):
        with mock.patch.dict(os.environ, {"VENTURE_ROLE": "lead"}):
            out = self.worker_ran()
        self.assertIn("VENTURE_WORKER_DONE VEN-14 COMPLETE", out.splitlines())
        self.assertIsNone(json.loads(self.record.read_text())["role"])
        run = json.loads(Path(lead.get_worker("VEN-14")["log_dir"], "run.json").read_text())
        self.assertEqual((run["status"], run["cost_usd"]), ("COMPLETE", 0.42))

    def test_worker_run_prints_steps_to_the_pane(self):
        out = self.worker_ran(mode="no-result")
        self.assertIn("== worker session ended: success turns=7 cost=$0.42", out)

    def test_only_the_real_done_marker_starts_a_line(self):
        # cmd_wait matches ^MARKER in the pane: the worker's own text must not end the wait.
        out = self.worker_ran(mode="marker")
        markers = [line for line in out.splitlines() if line.startswith("VENTURE_WORKER_DONE")]
        self.assertEqual(markers, ["VENTURE_WORKER_DONE VEN-14 COMPLETE"])
        self.assertIn("  VENTURE_WORKER_DONE VEN-14 RAW", out.splitlines())

    def test_review_fix_stays_silent(self):
        # `venture review` prints JSON for the lead: the worker's stream must not get into it.
        self.spawned()
        worker = lead.get_worker("VEN-14")
        with mock.patch.dict(os.environ, {"FAKE_MODE": "blocked"}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            result = lead.runner.run_claude(Path(worker["clone"]), "T", "S", self.dir / "fix",
                                            timeout_min=1, max_turns=1)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(out.getvalue(), "")

    def test_wait_returns_only_the_summary(self):
        self.worker_ran(mode="blocked")
        result = lead.cmd_wait(self.config, "VEN-14")
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["question"], "Use A or B?")
        self.assertEqual(set(result), {"ref", "status", "question", "cost_usd", "num_turns", "timed_out", "log_dir"})

    def test_wait_blocks_on_herdr_marker(self):
        self.spawned()
        result = lead.cmd_wait(self.config, "VEN-14", timeout_min=2)
        self.assertEqual(result["status"], "running")  # herdr wait timed out, no run.json yet
        wait = [c for c in self.herdr_calls() if c[:2] == ["pane", "wait-output"]][0]
        self.assertEqual(wait[wait.index("--regex") + 1], "^VENTURE_WORKER_DONE VEN-14 ")
        self.assertEqual(wait[wait.index("--timeout") + 1], "120000")

    def test_marker_without_result_is_incomplete(self):
        self.spawned()
        with mock.patch.dict(os.environ, {"HERDR_WAIT": "match"}):
            result = lead.cmd_wait(self.config, "VEN-14")
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertIn("without a result", result["error"])

    def test_spawn_command_always_ends_with_a_marker(self):
        self.spawned()
        run = [c for c in self.herdr_calls() if c[:2] == ["pane", "run"]][0][3]
        printed = subprocess.run(["sh", "-c", run.split("; ", 1)[1]], capture_output=True, text=True).stdout
        self.assertEqual(printed, "VENTURE_WORKER_DONE VEN-14 EXITED\n")
        self.assertNotIn("VENTURE_WORKER_DONE VEN-14", run)

    def test_wait_with_dead_pane_and_no_result_is_incomplete(self):
        self.spawned()
        (self.dir / "alive").write_text("")
        result = lead.cmd_wait(self.config, "VEN-14")
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertIn("pane is gone", result["error"])


class CommitTest(LeadTestBase):
    def test_commits_leftovers(self):
        self.worker_ran(mode="dirty")
        result = lead.cmd_commit(self.config, "VEN-14", "VEN-14: Smoke")
        self.assertTrue(result["ok"])
        self.assertTrue(result["committed_now"])
        self.assertEqual(result["changed_files"], ["draft.txt"])
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s", "task/VEN-14-smoke-add-line"), "VEN-14: Smoke")

    def test_agent_commits_kept(self):
        self.worker_ran(mode="commit")
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        # The worker's own commit is not taken, only its files: venture commit commits them, and the worker's
        # commit subjects are gone (T20): the only subject is venture commit's own.
        self.assertTrue(result["ok"])
        self.assertTrue(result["committed_now"])
        self.assertEqual(result["commit_subjects"], ["msg"])
        self.assertEqual(result["changed_files"], ["hello.txt"])

    def test_junk_refused(self):
        self.prepared()
        wt = self.intake()
        (wt / ".env").write_text("SECRET=1\n")
        (wt / "pkg" / "__pycache__").mkdir(parents=True)
        (wt / "pkg" / "__pycache__" / "m.cpython-314.pyc").write_bytes(b"x")
        (wt / ".env.example").write_text("SECRET=\n")
        (wt / "ok.py").write_text("x = 1\n")
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertFalse(result["ok"])
        self.assertEqual(result["junk"], [".env", "pkg/__pycache__/m.cpython-314.pyc"])
        self.assertEqual(git(wt, "rev-list", "--count", "HEAD"), "1")  # nothing committed

    def test_committed_junk_refused(self):
        self.prepared()
        wt = self.intake()
        (wt / "run.log").write_text("x\n")
        git(wt, "add", "run.log")
        git(wt, "commit", "-qm", "oops")
        self.assertEqual(lead.cmd_commit(self.config, "VEN-14", "msg")["junk"], ["run.log"])

    def committed_junk(self, name):
        self.prepared()
        wt = self.intake()
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).write_text("x\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", "oops")
        return wt

    def test_committed_junk_with_a_name_not_in_utf8_is_refused(self):
        self.committed_junk("logs/x" + os.fsdecode(b"\xff") + ".log")
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertEqual((result["ok"], result["reason"], result["junk"]), (False, "junk", ["logs/x\\xff.log"]))

    def test_committed_junk_with_a_non_ascii_name_is_refused(self):
        self.committed_junk("logs/rapport-é.log")
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertEqual((result["ok"], result["reason"], result["junk"]), (False, "junk", ["logs/rapport-é.log"]))

    def test_uncommitted_junk_with_a_name_not_in_utf8_is_printable_in_junk(self):
        self.prepared()
        wt = self.intake()
        (wt / ("debug" + os.fsdecode(b"\xff") + ".log")).write_text("x\n")
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertEqual((result["reason"], result["junk"]), ("junk", ["debug\\xff.log"]))

    def test_a_renamed_file_is_one_pending_path_and_a_clean_one_is_not_junk(self):
        self.prepared()
        wt = self.intake()
        git(wt, "mv", "README", "READ ME.md")
        self.assertEqual(lead._pending_paths(wt), ["READ ME.md"])
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertTrue(result["ok"], result)
        self.assertIn("READ ME.md", result["changed_files"])  # one entry, not split at the space
        self.assertNotIn("ME.md", result["changed_files"])

    def test_a_rename_in_the_work_tree_is_one_pending_path(self):
        # `add -N` of the new name and a moved file give Y=R (" R new\0old\0"): the old name is not a second path.
        self.prepared()
        wt = self.intake()
        (wt / "README").rename(wt / "READ ME.md")
        git(wt, "add", "-N", "READ ME.md")
        raw = subprocess.run(["git", "-C", str(wt), "status", "--porcelain"], check=True, capture_output=True, text=True)
        self.assertTrue(raw.stdout.startswith(" R"), raw.stdout)  # the case this test is about
        self.assertEqual(lead._pending_paths(wt), ["READ ME.md"])

    def test_empty_branch_refused(self):
        self.worker_ran(mode="blocked")
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertEqual((result["ok"], result["reason"]), (False, "empty"))

    def stage(self, wt, **files):
        """Write files (path with '/' spelled '__') under .venture-staged/."""
        for name, text in files.items():
            path = wt / ".venture-staged" / name.replace("__", "/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def staged(self, ref="VEN-14", **files):
        self.prepared(ref)
        wt = self.intake(ref)
        self.stage(wt, **files)
        return wt

    def test_staged_docs_applied_and_the_rest_rejected(self):
        self.prepared()
        wt = self.intake()
        self.stage(wt, **{"dot-claude__docs__x.md": "new doc\n", "CLAUDE.md": "root\n",
                          "dot-claude__docs__domain__a.md": "inv\n", "dot-claude__agents__y.md": "agent\n",
                          "dot-claude__docs__..__..__evil.md": "evil\n", "src__app.py": "x = 1\n",
                          ".claude__docs__lit.md": "literal\n", "dot-claude__docs__.claude__deep.md": "deep\n"})
        (wt / ".venture-staged" / "link.md").symlink_to(wt / "README")
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertTrue(result["ok"])
        self.assertEqual(sorted(result["changed_files"]), [".claude/docs/x.md", "CLAUDE.md"])
        self.assertEqual(sorted(result["applied"]), [".claude/docs/x.md", "CLAUDE.md"])
        self.assertEqual((wt / ".claude/docs/x.md").read_text(), "new doc\n")
        self.assertEqual({r["path"] for r in result["docs_rejected"]},
                         {"dot-claude/docs/domain/a.md", "dot-claude/agents/y.md", "evil.md", "src/app.py",
                          "link.md", ".claude/docs/lit.md", "dot-claude/docs/.claude/deep.md"})
        self.assertTrue(all(r["reason"] for r in result["docs_rejected"]))
        self.assertFalse((wt / ".venture-staged").exists())
        self.assertFalse((wt / ".claude/agents/y.md").exists())
        self.assertFalse((wt / ".claude/docs/lit.md").exists())
        self.assertEqual(git(wt, "ls-files", ".venture-staged"), "")

    def test_a_literal_dot_claude_entry_is_rejected_and_says_what_to_do(self):
        wt = self.staged(**{".claude__docs__lit.md": "literal\n"})
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertEqual([r["path"] for r in result["docs_rejected"]], [".claude/docs/lit.md"])
        self.assertIn("dot-claude", result["docs_rejected"][0]["reason"])
        self.assertFalse((wt / ".claude").exists())

    def ignore_claude_globally(self):
        """What a host's global ignore does: .claude/ and CLAUDE.md are ignored, and the repo has no exception."""
        excludes = self.dir / "global_ignore"
        excludes.write_text(".claude/\nCLAUDE.md\n")
        git(self.repo, "config", "core.excludesfile", str(excludes))

    def test_applied_docs_are_committed_past_a_global_ignore(self):
        self.ignore_claude_globally()
        wt = self.staged(**{"dot-claude__docs__x.md": "new doc\n", "CLAUDE.md": "root\n",
                            "dot-claude__agents__y.md": "agent\n"})
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertTrue(result["ok"], result)
        self.assertEqual(sorted(result["changed_files"]), [".claude/docs/x.md", "CLAUDE.md"])
        self.assertEqual([r["path"] for r in result["docs_rejected"]], ["dot-claude/agents/y.md"])
        self.assertEqual(git(wt, "ls-files", ".venture-staged", ".claude/agents"), "")

    def test_applied_inspect_output_is_committed_past_a_global_ignore(self):
        self.ignore_claude_globally()
        wt = self.staged("INSPECT-II", **{"dot-claude__agents__y.md": "agent\n",
                                         "dot-claude__skills__dev__SKILL.md": "dev\n", "CLAUDE.md": "root\n"})
        result = lead.cmd_commit(self.config, "INSPECT-II", "msg")
        self.assertTrue(result["ok"], result)
        self.assertEqual(sorted(result["changed_files"]),
                         [".claude/agents/y.md", ".claude/skills/dev/SKILL.md", "CLAUDE.md"])

    def test_staged_dir_left_in_a_commit_is_junk(self):
        self.assertEqual(lead.find_junk([".venture-staged/CLAUDE.md", "src/a.py"]), [".venture-staged/CLAUDE.md"])

    def test_a_plain_file_named_like_the_staging_dir_is_junk(self):
        self.assertEqual(lead.find_junk([".venture-staged", "a/.venture-staged"]), [".venture-staged"])
        self.prepared()
        wt = self.intake()
        (wt / ".venture-staged").write_text("not a directory\n")
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertEqual((result["ok"], result["reason"], result["junk"]), (False, "junk", [".venture-staged"]))
        self.assertEqual(git(wt, "ls-files", ".venture-staged"), "")

    def test_inspect_task_stages_any_claude_path(self):
        wt = self.staged(**{"dot-claude__agents__y.md": "agent\n", "dot-claude__hooks__guard.sh": "#!/bin/sh\n",
                            "dot-claude__skills__dev__SKILL.md": "dev\n", "CLAUDE.md": "root\n",
                            "README.md": "no\n", "dot-claude__docs__..__..__evil.md": "evil\n",
                            ".claude__agents__lit.md": "literal\n"})
        plan, rejected = lead.plan_staged(wt, "INSPECT-II")
        self.assertEqual({r["path"] for r in rejected}, {"README.md", "evil.md", ".claude/agents/lit.md"})
        self.assertEqual(sorted(plan), [".claude/agents/y.md", ".claude/hooks/guard.sh",
                                        ".claude/skills/dev/SKILL.md", "CLAUDE.md"])
        self.assertEqual(lead.apply_staged(wt, plan), sorted(plan))
        self.assertEqual((wt / ".claude/agents/y.md").read_text(), "agent\n")
        self.assertTrue(os.access(wt / ".claude/hooks/guard.sh", os.X_OK))
        self.assertFalse(os.access(wt / ".claude/agents/y.md", os.X_OK))
        self.assertTrue((wt / "CLAUDE.md").exists() and (wt / ".claude/skills/dev/SKILL.md").exists())
        self.assertTrue((wt / ".venture-staged").exists())  # applying never deletes: the commit does

    def test_a_rejected_staged_name_not_in_utf8_is_printable_and_the_plan_key_stays_raw(self):
        bad = os.fsdecode(b"bad\xff.md")
        wt = self.staged(**{f"src__{bad}": "x\n", f"dot-claude__docs__{bad}": "doc\n"})
        plan, rejected = lead.plan_staged(wt, "VEN-14")
        self.assertEqual([r["path"] for r in rejected], ["src/bad\\xff.md"])
        self.assertEqual(list(plan), [f".claude/docs/{bad}"])
        json.dumps(rejected, ensure_ascii=False).encode("utf-8")  # what the registry writes

    def test_the_output_of_commit_is_utf8_for_an_applied_name_that_is_not_utf8(self):
        bad = os.fsdecode(b"bad\xff.md")
        wt = self.staged(**{f"dot-claude__docs__{bad}": "doc\n", f"src__{bad}": "x\n"})
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["applied"], [".claude/docs/bad\\xff.md"])
        self.assertEqual(result["changed_files"], [".claude/docs/bad\\xff.md"])
        self.assertEqual([r["path"] for r in result["docs_rejected"]], ["src/bad\\xff.md"])
        json.dumps(result, ensure_ascii=False).encode("utf-8")  # what `venture commit` prints
        self.assertEqual((wt / ".claude/docs" / bad).read_text(), "doc\n")  # the destination keeps the raw name

    def test_the_output_of_commit_is_utf8_for_a_junk_name_that_is_not_utf8(self):
        bad = os.fsdecode(b".env.\xff.md")
        wt = self.staged(**{f"dot-claude__docs__{bad}": "doc\n"})  # accepted into the plan, matches `*/.env.*`
        (wt / "run.log").write_text("x\n")
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertEqual((result["ok"], result["reason"]), (False, "junk"))
        self.assertEqual(result["junk"], [".claude/docs/.env.\\xff.md", "run.log"])
        self.assertEqual(result["applied"], [])
        json.dumps(result, ensure_ascii=False).encode("utf-8")
        self.assertTrue((wt / ".venture-staged/dot-claude/docs" / bad).exists())  # staging stays for a rerun

    def test_no_path_the_prompts_tell_a_worker_to_write_has_a_claude_segment(self):
        # Claude Code 2.1.316 refuses a write to <anything>/.claude/..., even at depth (verified live). The fake
        # claude of these tests cannot see that, so the layout is pinned here by constant and by the prompt text.
        self.assertEqual(runner.STAGED_CLAUDE, "dot-claude")
        self.assertNotIn(".claude", runner.STAGED_CLAUDE.split("/"))
        for name, text in (("STAGING_RULES", runner.STAGING_RULES), ("INSPECT_SPEC", repos.INSPECT_SPEC)):
            paths = re.findall(r"\.venture-staged/[^\s`'\")]*", text)
            self.assertTrue(paths, name)
            for path in paths:
                self.assertNotIn(".claude", path.split("/"), f"{name}: {path}")
            self.assertIn(".venture-staged/dot-claude/", text, name)

    def test_junk_is_checked_before_anything_is_applied_and_staging_stays(self):
        wt = self.staged(**{"dot-claude__docs__x.md": "new doc\n", "CLAUDE.md": "root\n"})
        (wt / "run.log").write_text("x\n")
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertEqual((result["ok"], result["reason"], result["junk"]), (False, "junk", ["run.log"]))
        self.assertEqual(result["applied"], [])
        self.assertFalse((wt / ".claude").exists() or (wt / "CLAUDE.md").exists())
        self.assertEqual((wt / ".venture-staged/dot-claude/docs/x.md").read_text(), "new doc\n")
        (wt / "run.log").unlink()  # the rerun commits the files
        again = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertTrue(again["ok"], again)
        self.assertEqual(sorted(again["applied"]), [".claude/docs/x.md", "CLAUDE.md"])
        self.assertFalse((wt / ".venture-staged").exists())

    def test_a_staged_path_that_is_junk_refuses_the_commit(self):
        wt = self.staged("INSPECT-II", **{"dot-claude__hooks__run.log": "x\n", "dot-claude__agents__y.md": "a\n"})
        result = lead.cmd_commit(self.config, "INSPECT-II", "msg")
        self.assertEqual((result["ok"], result["junk"]), (False, [".claude/hooks/run.log"]))
        self.assertFalse((wt / ".claude").exists())
        self.assertTrue((wt / ".venture-staged/dot-claude/agents/y.md").exists())

    def test_a_failed_force_add_keeps_staging_and_a_rerun_commits(self):
        wt = self.staged(**{"dot-claude__docs__x.md": "new doc\n"})
        real = runner.wgit

        def failing(repo, *args, **kwargs):
            if "add" in args and "-f" in args:
                raise runner.RunnerError("git add -f: boom")
            return real(repo, *args, **kwargs)

        with mock.patch.object(runner, "wgit", side_effect=failing), self.assertRaises(runner.RunnerError):
            lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertTrue((wt / ".venture-staged/dot-claude/docs/x.md").exists())
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertEqual((result["ok"], result["applied"]), (True, [".claude/docs/x.md"]))
        self.assertEqual(result["changed_files"], [".claude/docs/x.md"])

    def test_staging_is_deleted_only_after_the_commit(self):
        wt = self.staged(**{"dot-claude__docs__x.md": "new doc\n"})
        real = runner.wgit

        def failing(repo, *args, **kwargs):
            if "commit" in args and "-m" in args:
                raise runner.RunnerError("git commit: boom")
            return real(repo, *args, **kwargs)

        with mock.patch.object(runner, "wgit", side_effect=failing), self.assertRaises(runner.RunnerError):
            lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertTrue((wt / ".venture-staged").exists())
        self.assertTrue(lead.cmd_commit(self.config, "VEN-14", "msg")["ok"])

    def test_a_refusal_that_is_not_junk_keeps_staging_and_reports_the_rejection(self):
        wt = self.staged(**{"src__app.py": "x = 1\n"})
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertEqual((result["ok"], result["reason"]), (False, "empty"))
        self.assertEqual([r["path"] for r in result["docs_rejected"]], ["src/app.py"])
        self.assertTrue((wt / ".venture-staged/src/app.py").exists())
        copy = Path(result["staged_copy"])
        self.assertTrue(copy.is_relative_to(Path(lead.get_worker("VEN-14")["log_dir"])))
        self.assertEqual((copy / "src/app.py").read_text(), "x = 1\n")

    def test_the_rejected_files_survive_in_the_log_dir_when_the_commit_is_ok(self):
        wt = self.staged(**{"dot-claude__docs__x.md": "doc\n", "src__app.py": "x = 1\n"})
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertTrue(result["ok"])
        self.assertFalse((wt / ".venture-staged").exists())
        self.assertEqual((Path(result["staged_copy"]) / "src/app.py").read_text(), "x = 1\n")

    def link_in_the_branch(self, wt, name, target):
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).symlink_to(target)
        git(wt, "add", "-f", name)
        git(wt, "commit", "-qm", f"link {name}")

    def test_a_symlink_as_the_destination_is_not_written_through(self):
        self.prepared()
        wt = self.intake()
        (wt / ".claude/agents").mkdir(parents=True)
        (wt / ".claude/agents/x.md").write_text("agent\n")
        git(wt, "add", "-f", ".claude/agents/x.md")
        git(wt, "commit", "-qm", "agent")
        self.link_in_the_branch(wt, "CLAUDE.md", ".claude/agents/x.md")
        self.stage(wt, **{"CLAUDE.md": "root\n"})
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertEqual([r["path"] for r in result["docs_rejected"]], ["CLAUDE.md"])
        self.assertEqual(result["applied"], [])
        self.assertEqual((wt / ".claude/agents/x.md").read_text(), "agent\n")
        self.assertTrue((wt / "CLAUDE.md").is_symlink())

    def test_a_symlinked_directory_in_the_destination_is_not_written_through(self):
        self.prepared()
        wt = self.intake()
        (wt / ".claude/agents").mkdir(parents=True)
        (wt / ".claude/agents/keep.md").write_text("agent\n")
        git(wt, "add", "-f", ".claude/agents/keep.md")
        git(wt, "commit", "-qm", "agent")
        self.link_in_the_branch(wt, ".claude/docs", "agents")
        self.stage(wt, **{"dot-claude__docs__x.md": "doc\n"})
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertEqual([r["path"] for r in result["docs_rejected"]], ["dot-claude/docs/x.md"])
        self.assertEqual(result["applied"], [])
        self.assertEqual(sorted(p.name for p in (wt / ".claude/agents").iterdir()), ["keep.md"])

    def test_a_directory_or_a_file_in_the_way_is_rejected_not_raised(self):
        self.prepared()
        wt = self.intake()
        (wt / ".claude/docs/x.md").mkdir(parents=True)
        (wt / "CLAUDE.md").mkdir()
        self.stage(wt, **{"dot-claude__docs__x.md": "doc\n", "CLAUDE.md": "root\n"})
        plan, rejected = lead.plan_staged(wt, "VEN-14")
        self.assertEqual(plan, {})
        self.assertEqual(sorted(r["path"] for r in rejected), ["CLAUDE.md", "dot-claude/docs/x.md"])
        (wt / ".claude/docs/x.md").rmdir()
        (wt / ".claude/docs").rmdir()
        (wt / ".claude/docs").write_text("a file\n")
        plan, rejected = lead.plan_staged(wt, "VEN-14")
        self.assertEqual((plan, [r["path"] for r in rejected]), ({}, ["CLAUDE.md", "dot-claude/docs/x.md"]))

    def test_a_symlinked_staging_dir_is_refused(self):
        self.prepared()
        wt = self.intake()
        elsewhere = self.dir / "elsewhere"
        (elsewhere / "dot-claude/docs").mkdir(parents=True)
        (elsewhere / "dot-claude/docs/x.md").write_text("doc\n")
        (wt / ".venture-staged").symlink_to(elsewhere)
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertFalse(result["ok"])
        self.assertEqual(result["applied"], [])
        self.assertFalse((wt / ".claude").exists())
        self.assertEqual(sorted(p.name for p in elsewhere.iterdir()), ["dot-claude"])
        plan, rejected = lead.plan_staged(wt, "VEN-14")  # also where the junk check does not see the link
        self.assertEqual((plan, [r["path"] for r in rejected]), ({}, [".venture-staged"]))

    def test_a_staged_name_with_a_glob_is_added_literally(self):
        self.ignore_claude_globally()
        wt = self.staged(**{"dot-claude__docs__a*.md": "star\n"})
        (wt / ".claude/docs").mkdir(parents=True)
        (wt / ".claude/docs/ab.md").write_text("ignored, not staged\n")  # the glob would match it
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["changed_files"], [".claude/docs/a*.md"])
        self.assertEqual(git(wt, "ls-files", ".claude/docs/ab.md"), "")

    def test_a_trailing_newline_in_a_name_is_not_a_doc(self):
        wt = self.staged(**{"dot-claude__docs__x.md\n": "doc\n"})
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertEqual(result["applied"], [])
        self.assertEqual(len(result["docs_rejected"]), 1)
        self.assertFalse((wt / ".claude").exists())

    def test_find_junk(self):
        self.assertEqual(lead.find_junk(["a/.env.local", "logs/x.txt", "src/app.py", "docs/.env.example",
                                         "x.pyc", "deep/logs/y"]),
                         ["a/.env.local", "deep/logs/y", "logs/x.txt", "x.pyc"])

    def test_claude_local_md_is_junk_at_the_top_and_in_a_subdirectory(self):
        self.assertEqual(lead.find_junk(["CLAUDE.local.md", "pkg/CLAUDE.local.md", "CLAUDE.md", "pkg/CLAUDE.md"]),
                         ["CLAUDE.local.md", "pkg/CLAUDE.local.md"])


class TakeTest(LeadTestBase):
    """What `venture worker-run` does after claude: the clone's files become the intake, or the run ends INCOMPLETE."""

    def run_worker(self, work, status="COMPLETE"):
        """worker-run with a claude replaced by `work(clone)`: it writes into the clone as a worker would."""
        self.spawned()

        def fake(clone, title, spec, log_dir, **kwargs):
            log_dir.mkdir(parents=True, exist_ok=True)
            work(Path(clone))
            return {"status": status, "question": None, "timed_out": False}

        with mock.patch.object(lead.runner, "run_claude", side_effect=fake), \
                contextlib.redirect_stdout(io.StringIO()):
            return lead.cmd_worker_run(self.config, "VEN-14")

    def test_the_clone_becomes_the_intake_and_is_gone(self):
        seen = []
        result = self.run_worker(lambda c: (seen.append(c), (c / "new.txt").write_text("n\n")))
        worker = lead.get_worker("VEN-14")
        self.assertEqual(result["status"], "COMPLETE")
        self.assertIsNone(worker["clone"])
        self.assertFalse(seen[0].exists())
        self.assertEqual(git(Path(worker["intake"]), "status", "--porcelain"), "?? new.txt")
        self.assertEqual(lead._load_clones(), {})
        self.assertEqual(git(Path(worker["intake"]), "rev-parse", "HEAD"), worker["base"])

    def test_the_branch_is_busy_while_its_clone_exists_and_free_after_finish(self):
        self.prepared()
        self.assertIn("task/VEN-14-smoke-add-line", lead._worktree_branches(self.repo))
        lead.cmd_finish(self.config, "VEN-14", "Ready")
        self.assertNotIn("task/VEN-14-smoke-add-line", lead._worktree_branches(self.repo))

    def test_a_refused_snapshot_ends_incomplete_with_the_tree_id_and_keeps_nothing_dangerous(self):
        result = self.run_worker(lambda c: (c / "docs").symlink_to("/root/.ssh"))
        worker = lead.get_worker("VEN-14")
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertIn("the snapshot was refused", result["error"])
        self.assertRegex(result["error"], r"its tree is [0-9a-f]{40}")
        self.assertIsNone(worker["clone"])
        self.assertIsNone(worker["intake"])
        self.assertEqual(lead._load_clones(), {})
        self.assertIsNone(lead.cmd_finish(self.config, "VEN-14", "Blocked")["branch"])  # nothing to keep

    def test_a_failed_add_keeps_the_files_without_dot_git_marked_kept_and_ends_incomplete(self):
        def work(clone):
            (clone / "sub" / ".git ").mkdir(parents=True)
            (clone / "sub" / ".git " / "config").write_text("x\n")  # an empty directory is not seen by Git
            (clone / "work.txt").write_text("precious\n")
        result = self.run_worker(work)
        worker = lead.get_worker("VEN-14")
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertIn("the snapshot failed", result["error"])
        kept = Path(worker["kept"])
        self.assertEqual((kept / "work.txt").read_text(), "precious\n")
        self.assertFalse(any(p.name.lower() == ".git" for p in kept.rglob("*")))
        self.assertTrue(lead._load_clones()[str(kept.resolve())]["kept"])
        lead.live_clones()  # a cleanup pass leaves a kept directory alone
        self.assertTrue((kept / "work.txt").exists())
        out = lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.assertEqual(out["kept"], str(kept))
        self.assertTrue((kept / "work.txt").exists())

    def test_a_skipped_path_is_reported_in_run_json_the_summary_and_the_pr_body(self):
        def work(clone):
            (clone / "README").write_text("changed\n")
            os.link(clone / "README", clone / "twin")
        self.run_worker(work)
        worker = lead.get_worker("VEN-14")
        run = json.loads((Path(worker["log_dir"]) / "run.json").read_text())
        self.assertEqual(sorted(item["path"] for item in run["changes_not_taken"]), ["README", "twin"])
        self.assertEqual(sorted(item["path"] for item in lead.summary(worker)["changes_not_taken"]), ["README", "twin"])
        body = self.dir / "body.md"
        body.write_text("body\n")
        text = lead._pr_body(worker, body).read_text(encoding="utf-8")
        self.assertIn("## Changes not taken", text)
        self.assertIn("- `README`: hard link", text)
        self.assertEqual(git(Path(worker["intake"]), "status", "--porcelain"), "")  # README kept its branch version

    def test_a_skipped_path_whose_name_is_not_utf8_does_not_lose_the_run(self):
        def work(clone):
            (clone / "README").write_text("changed\n")
            try:
                (clone / os.fsdecode(b"bad\xff.bin")).write_text("x\n")
                os.link(clone / os.fsdecode(b"bad\xff.bin"), clone / "twin")
            except OSError:
                self.skipTest("this file system refuses a name that is not UTF-8")
        result = self.run_worker(work)
        worker = lead.get_worker("VEN-14")
        log_dir = Path(worker["log_dir"])
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(list(log_dir.glob("run.json.*.tmp")), [])
        run = json.loads((log_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "COMPLETE")
        self.assertEqual(sorted(item["path"] for item in run["changes_not_taken"]), ["bad\\xff.bin", "twin"])
        self.assertEqual(lead.summary(worker)["status"], "COMPLETE")
        self.assertIsNotNone(worker["intake"])

    def test_a_refused_snapshot_of_a_name_that_is_not_utf8_still_writes_run_json_with_a_printable_name(self):
        def work(clone):
            try:
                (clone / os.fsdecode(b"bad\xff")).symlink_to("/etc")
            except OSError:
                self.skipTest("this file system refuses a name that is not UTF-8")
        result = self.run_worker(work)
        worker = lead.get_worker("VEN-14")
        log_dir = Path(worker["log_dir"])
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertEqual(list(log_dir.glob("run.json.*.tmp")), [])
        run = json.loads((log_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "INCOMPLETE")
        self.assertIn("the snapshot was refused: bad\\xff is a symlink to '/etc'", run["error"])
        self.assertEqual(lead.summary(worker)["error"], run["error"])  # not "worker exited without a result"

    def test_a_wait_summary_names_only_the_first_paths_not_taken_and_the_total(self):
        def work(clone):
            for n in range(25):
                (clone / f"n{n:02}.txt").write_text("x\n")
                os.link(clone / f"n{n:02}.txt", clone / f"twin{n:02}")
        self.run_worker(work)
        worker = lead.get_worker("VEN-14")
        run = json.loads((Path(worker["log_dir"]) / "run.json").read_text())
        self.assertEqual(len(run["changes_not_taken"]), 50)  # the whole list stays in run.json
        summary = lead.summary(worker)
        self.assertEqual(len(summary["changes_not_taken"]), lead.SUMMARY_IGNORED_MAX)
        self.assertEqual(summary["changes_not_taken"], run["changes_not_taken"][:lead.SUMMARY_IGNORED_MAX])
        self.assertEqual(summary["changes_not_taken_total"], 50)

    def test_a_short_list_of_paths_not_taken_is_shown_whole_without_a_total(self):
        self.run_worker(lambda c: os.link(c / "README", c / "twin"))
        summary = lead.summary(lead.get_worker("VEN-14"))
        self.assertEqual(len(summary["changes_not_taken"]), 2)
        self.assertNotIn("changes_not_taken_total", summary)

    def test_a_wait_summary_names_only_the_first_ignored_paths_and_the_total(self):
        def work(clone):
            (clone / ".gitignore").write_text("*.log\n")
            for n in range(25):
                (clone / f"n{n:02}.log").write_text("noise\n")
        self.run_worker(work)
        worker = lead.get_worker("VEN-14")
        run = json.loads((Path(worker["log_dir"]) / "run.json").read_text())
        self.assertEqual((run["ignored_total"], len(run["ignored"])), (25, 25))  # the whole list stays in run.json
        summary = lead.summary(worker)
        self.assertEqual((summary["ignored_total"], len(summary["ignored"])), (25, lead.SUMMARY_IGNORED_MAX))
        self.assertEqual(summary["ignored"], run["ignored"][:lead.SUMMARY_IGNORED_MAX])

    def test_nothing_skipped_adds_nothing_to_the_summary(self):
        self.run_worker(lambda c: (c / "x.txt").write_text("x\n"))
        self.assertNotIn("changes_not_taken", lead.summary(lead.get_worker("VEN-14")))

    def test_ignored_paths_are_reported_in_run_json_and_the_summary(self):
        def work(clone):
            (clone / ".gitignore").write_text("*.log\n")
            (clone / "a.log").write_text("noise\n")
            (clone / "new.txt").write_text("n\n")
        result = self.run_worker(work)
        worker = lead.get_worker("VEN-14")
        self.assertEqual((result["ignored_total"], result["ignored"]), (1, ["a.log"]))
        run = json.loads((Path(worker["log_dir"]) / "run.json").read_text())
        self.assertEqual((run["ignored_total"], run["ignored"]), (1, ["a.log"]))
        summary = lead.summary(worker)
        self.assertEqual((summary["ignored_total"], summary["ignored"]), (1, ["a.log"]))
        self.assertNotIn("ignored_error", summary)
        self.assertEqual(git(Path(worker["intake"]), "status", "--porcelain").splitlines(),
                         ["?? .gitignore", "?? new.txt"])  # a.log is not in the intake: that is what is reported

    def test_a_failed_listing_of_ignored_paths_is_reported_as_an_error_and_not_as_an_empty_list(self):
        real = runner.wgit

        def ls_files_fails(repo, *args, **kwargs):
            if "ls-files" in args:
                return subprocess.CompletedProcess(args, 128, stdout=b"", stderr=b"boom")
            return real(repo, *args, **kwargs)

        with mock.patch.object(runner, "wgit", side_effect=ls_files_fails):
            result = self.run_worker(lambda c: (c / "new.txt").write_text("n\n"))
        self.assertEqual(result["status"], "COMPLETE")
        self.assertIn("boom", result["ignored_error"])
        self.assertNotIn("ignored", result)
        summary = lead.summary(lead.get_worker("VEN-14"))
        self.assertIn("boom", summary["ignored_error"])
        self.assertNotIn("ignored", summary)
        self.assertNotIn("ignored_total", summary)

    def test_nothing_ignored_adds_nothing_to_the_run_or_the_summary(self):
        result = self.run_worker(lambda c: (c / "x.txt").write_text("x\n"))
        summary = lead.summary(lead.get_worker("VEN-14"))
        for key in ("ignored_total", "ignored", "ignored_error"):
            self.assertNotIn(key, result)
            self.assertNotIn(key, summary)

    def test_a_refused_run_leaves_its_clone_to_finish(self):
        self.spawned()
        seed = Path(lead.get_worker("VEN-14")["clone"])
        with mock.patch.object(lead.runner, "run_claude", side_effect=runner.RunnerError("refused")), \
                contextlib.redirect_stdout(io.StringIO()):
            result = lead.cmd_worker_run(self.config, "VEN-14")
        self.assertEqual((result["status"], result["error"]), ("INCOMPLETE", "refused"))
        self.assertTrue(seed.exists())
        lead.cmd_finish(self.config, "VEN-14", "Blocked")
        self.assertFalse(seed.exists())

    def test_the_run_notes_dot_venture_are_junk_and_never_committed(self):
        self.prepared()
        wt = self.intake()
        (wt / ".venture").mkdir()
        (wt / ".venture" / "brief.md").write_text("rule brief\n")
        (wt / "ok.py").write_text("x = 1\n")
        result = lead.cmd_commit(self.config, "VEN-14", "msg")
        self.assertEqual((result["ok"], result["reason"], result["junk"]), (False, "junk", [".venture/brief.md"]))
        self.assertEqual(lead.find_junk([".venture", ".venture/a/b", "src/.venture/x", "a.py"]),
                         [".venture", ".venture/a/b"])
        (wt / ".venture" / "brief.md").unlink()
        self.assertTrue(lead.cmd_commit(self.config, "VEN-14", "msg")["ok"])

    def test_commit_before_any_taken_run_names_what_is_missing(self):
        self.prepared()
        with self.assertRaisesRegex(lead.LeadError, "no intake yet"):
            lead.cmd_commit(self.config, "VEN-14", "msg")

    def test_the_branch_diff_is_text_whatever_the_branch_sets(self):
        self.prepared()
        wt = self.intake()
        (wt / ".gitattributes").write_text("*.py -diff\n*.txt diff=up\n")
        (wt / "m.py").write_text("print('hello')\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", "attrs")
        git(wt, "push", "-q", "origin", "task/VEN-14-smoke-add-line")
        diff = lead._branch_diff(lead.get_worker("VEN-14"))
        self.assertIn("+print('hello')", diff)
        self.assertNotIn("Binary files", diff)


class PrFinishTest(LeadTestBase):
    def test_pr_pushes_and_hands_off_to_mcp_without_gh(self):
        self.worker_ran(mode="commit")
        lead.cmd_commit(self.config, "VEN-14", "msg")
        git(self.repo, "remote", "set-url", "origin", "git@github.com:venture/ii.git")
        git(self.repo, "config", "remote.origin.pushurl", str(self.origin))
        body = self.dir / "body.md"
        body.write_text("body")
        with mock.patch.object(lead, "_gh_ready", return_value=False):
            result = lead.cmd_pr(self.config, "VEN-14", "VEN-14: Smoke", body)
        self.assertEqual((result["owner"], result["repo"], result["head"], result["base"], result["pr"]),
                         ("venture", "ii", "task/VEN-14-smoke-add-line", "main", None))
        self.assertIn("GitHub MCP", result["next"])
        self.assertEqual(git(self.origin, "rev-parse", "task/VEN-14-smoke-add-line"),
                         git(self.repo, "rev-parse", "task/VEN-14-smoke-add-line"))
        self.assertEqual(lead.cmd_set_pr(self.config, "VEN-14", "https://github.com/x/pull/9")["status"], "pr")

    def pr_body(self, report="__keep__", status="COMPLETE"):
        """Run cmd_pr for a finished worker whose final /dev text is `report`; returns (result, body text)."""
        self.worker_ran(mode="commit")
        lead.cmd_commit(self.config, "VEN-14", "msg")
        git(self.repo, "remote", "set-url", "origin", "git@github.com:venture/ii.git")
        git(self.repo, "config", "remote.origin.pushurl", str(self.origin))
        log_dir = Path(lead.get_worker("VEN-14")["log_dir"])
        lead._write_json(log_dir / "run.json", {"status": status})
        if report is None:
            (log_dir / runner.STREAM_LOG).unlink()
        elif report != "__keep__":
            (log_dir / runner.STREAM_LOG).write_text(json.dumps({"type": "result", "result": report}) + "\n")
        body = self.dir / "body.md"
        body.write_text("body\n")
        with mock.patch.object(lead, "_gh_ready", return_value=False):
            result = lead.cmd_pr(self.config, "VEN-14", "VEN-14: Smoke", body)
        return result, Path(result["body_file"]).read_text(encoding="utf-8")

    def test_pr_body_gets_the_worker_report(self):
        result, text = self.pr_body("Status: Complete\nDEV_RESULT: COMPLETE")
        self.assertTrue(text.startswith("body\n"))
        self.assertIn("## Worker report\n\n<details>", text)
        self.assertIn("DEV_RESULT: COMPLETE", text)
        self.assertTrue(text.rstrip().endswith("</details>"))
        self.assertNotEqual(result["body_file"], str(self.dir / "body.md"))
        self.assertEqual((self.dir / "body.md").read_text(), "body\n")  # the lead's file stays as written

    def test_pr_body_report_is_cut_to_its_tail(self):
        _, text = self.pr_body("HEAD" + "Z" * lead.PR_REPORT_MAX + "TAIL")
        self.assertIn("truncated", text)
        self.assertNotIn("HEAD", text)
        self.assertIn("Z" * (lead.PR_REPORT_MAX - 4) + "TAIL", text)
        self.assertNotIn("Z" * (lead.PR_REPORT_MAX - 3) + "TAIL", text)

    def assert_body_unchanged(self, result, text):
        self.assertEqual((result["body_file"], text), (str(self.dir / "body.md"), "body\n"))

    def test_pr_body_without_stream_is_as_before(self):
        self.assert_body_unchanged(*self.pr_body(None))

    def test_pr_body_with_empty_report_is_as_before(self):
        self.assert_body_unchanged(*self.pr_body(""))

    def test_pr_body_of_an_unsuccessful_run_is_as_before(self):
        self.assert_body_unchanged(*self.pr_body("DEV_RESULT: BLOCKED", status="BLOCKED"))

    def test_pr_body_masks_token_like_strings(self):
        tokens = ["ghp_" + "a1" * 18, "github_pat_" + "B2" * 20, "ntn_" + "c3" * 20, "secret_" + "d4" * 20, "sk-" + "e5" * 20]
        _, text = self.pr_body("keys: " + " ".join(tokens) + " branch task-short-name-with-dashes")
        for token in tokens:
            self.assertNotIn(token, text)
        self.assertEqual(text.count("[redacted]"), 5)
        self.assertIn("task-short-name-with-dashes", text)

    def test_origin_slug(self):
        for url in ("git@github.com:venture/ii.git", "https://github.com/venture/ii", "https://github.com/venture/ii.git"):
            git(self.repo, "remote", "set-url", "origin", url)
            self.assertEqual(lead._origin_slug(self.repo), ("venture", "ii"))

    def test_finish_cleans_up_and_logs(self):
        lead.cmd_lead_start(self.config)
        self.worker_ran(mode="commit")
        worktree = self.intake()
        result = lead.cmd_finish(self.config, "VEN-14", "Review")
        self.assertTrue(result["finished"])
        self.assertIn(["tab", "close", "w9:t7"], self.herdr_calls())
        self.assertFalse(worktree.exists())
        self.assertTrue(git(self.repo, "branch", "--list", "task/VEN-14-*"))  # branch stays
        self.assertEqual(lead.load_registry()["workers"], {})
        rows = list(csv.DictReader((self.state / "runs.csv").read_text().splitlines()))
        self.assertEqual((rows[-1]["event"], rows[-1]["ref"], rows[-1]["status"], rows[-1]["cost_usd"]),
                         ("worker", "VEN-14", "Review", "0.42"))
        self.assertEqual(json.loads((self.state / "lead-session.json").read_text())["tasks"], 1)

    def test_workers_reconciles_with_herdr(self):
        self.spawned()
        (self.dir / "alive").write_text("")
        out = lead.cmd_workers(self.config)
        self.assertEqual(out["free_slots"], 1)
        self.assertEqual((out["workers"][0]["ref"], out["workers"][0]["pane_alive"]), ("VEN-14", False))

    def test_workers_reports_the_lead_context_from_the_hook_file_or_null(self):
        out = lead.cmd_workers(self.config)
        self.assertEqual((out["context_tokens"], out["context_limit"]), (None, None))
        lead._write_json(lead.state_dir() / "lead-context.json", {"tokens": 120_000, "limit": 250_000})
        out = lead.cmd_workers(self.config)
        self.assertEqual((out["context_tokens"], out["context_limit"]), (120_000, 250_000))
        (lead.state_dir() / "lead-context.json").write_text("not json")
        out = lead.cmd_workers(self.config)
        self.assertEqual((out["context_tokens"], out["context_limit"]), (None, None))


# Fake `gh`: records its argv, one argument per line, to GH_ARGV and prints a PR URL.
FAKE_GH = '#!/bin/sh\nprintf \'%s\\n\' "$@" > "$GH_ARGV"\necho https://github.com/venture/ii/pull/9\n'


class BaseBranchTest(LeadTestBase):
    """VEN-51: a repo with `[repos_base_branch]` = dev: branch, PR, heads and prune work against origin/dev."""
    REPO = "venture/ii"
    BASE = "dev"
    OLD = "2020-01-01T00:00:00+00:00"

    def setUp(self):
        super().setUp()
        # the orchestrator's own checkout is another place: no repo of this test is "ours" (that has its own test)
        patcher = mock.patch.object(runner, "ORCHESTRATOR_REPO", self.dir / "not-ours")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config.repos_base_branch = {self.REPO: self.BASE}

    def push(self, branch, path, text, *, parent="main", message=None, date=None):
        """A commit on origin/<parent> that sets `path`, pushed to origin as `branch`; returns its sha."""
        seed = self.dir / "seed"
        git(seed, "fetch", "-q", "origin")
        git(seed, "checkout", "-q", "-B", "scratch", f"origin/{parent}")
        (seed / path).write_text(text)
        git(seed, "add", path)
        env = {**os.environ, "GIT_COMMITTER_DATE": date} if date else None
        subprocess.run(["git", "-C", str(seed), "commit", "-qm", message or f"{branch} sets {path}"], check=True,
                       env=env)
        git(seed, "push", "-qf", "origin", f"scratch:refs/heads/{branch}")
        return git(seed, "rev-parse", "HEAD")

    def origin_head(self, branch):
        return git(self.origin, "rev-parse", branch)

    def test_branch_starts_from_the_base_branch_not_main(self):
        dev = self.push(self.BASE, "dev.txt", "dev\n")
        main = self.origin_head("main")
        self.assertNotEqual(dev, main)
        worker = self.prepared()
        self.assertEqual((worker["base"], worker["snap_base"]), (dev, dev))
        self.assertEqual(git(self.repo, "rev-parse", worker["branch"]), dev)
        self.assertTrue(Path(worker["clone"], "dev.txt").exists())  # the base's own file is in the worker's checkout
        # inside the clone `origin/main` is the name of the task's base: what it diffs and rebases against
        self.assertEqual(git(worker["clone"], "rev-parse", "refs/remotes/origin/main"), dev)
        self.assertEqual(git(worker["clone"], "remote"), "")

    def test_branch_creates_a_missing_base_from_the_fresh_main(self):
        main = self.push("main", "later.txt", "main moved\n")  # origin/main is ahead of the repo's own refs
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.origin, "rev-parse", "--verify", self.BASE)  # origin has no dev yet
        worker = self.prepared()
        self.assertEqual(self.origin_head(self.BASE), main)
        self.assertEqual((worker["base"], worker["snap_base"]), (main, main))
        self.assertEqual(self.origin_head("main"), main)

    def test_branch_never_moves_an_existing_base(self):
        dev = self.push(self.BASE, "dev.txt", "dev\n")
        self.push("main", "later.txt", "main moved\n")
        self.prepared()
        self.assertEqual(self.origin_head(self.BASE), dev)

    def test_branch_of_the_orchestrators_own_repo_refuses_a_base_other_than_main(self):
        with mock.patch.object(runner, "ORCHESTRATOR_REPO", self.repo):
            with self.assertRaisesRegex(runner.RunnerError, "own repo must use base main"):
                self.prepared()
        self.assertEqual(lead.load_registry()["workers"], {})
        self.assertEqual(git(self.repo, "branch", "--list", "task/*"), "")
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.origin, "rev-parse", "--verify", self.BASE)  # nothing was created on origin

    def pr_ready(self):
        self.worker_ran(mode="commit")
        lead.cmd_commit(self.config, "VEN-14", "msg")
        git(self.repo, "remote", "set-url", "origin", "git@github.com:venture/ii.git")
        git(self.repo, "config", "remote.origin.pushurl", str(self.origin))
        body = self.dir / "body.md"
        body.write_text("body")
        return body

    def test_pr_goes_into_the_base_branch_without_gh(self):
        self.push(self.BASE, "dev.txt", "dev\n")
        body = self.pr_ready()
        with mock.patch.object(lead, "_gh_ready", return_value=False):
            result = lead.cmd_pr(self.config, "VEN-14", "VEN-14: Smoke", body)
        self.assertEqual((result["head"], result["base"], result["pr"]), ("task/VEN-14-smoke-add-line", "dev", None))

    def test_pr_passes_the_base_branch_to_gh(self):
        gh = self.dir / "bin" / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        argv_file = self.dir / "gh-argv"
        self.push(self.BASE, "dev.txt", "dev\n")
        body = self.pr_ready()
        with mock.patch.object(lead, "_gh_ready", return_value=True), \
                mock.patch.dict(os.environ, {"GH_ARGV": str(argv_file)}):
            result = lead.cmd_pr(self.config, "VEN-14", "VEN-14: Smoke", body)
        argv = argv_file.read_text().splitlines()
        self.assertEqual(argv[:2], ["pr", "create"])
        self.assertEqual(argv[argv.index("--base") + 1], "dev")
        self.assertEqual(argv[argv.index("--head") + 1], "task/VEN-14-smoke-add-line")
        self.assertEqual((result["base"], result["pr"]), ("dev", "https://github.com/venture/ii/pull/9"))

    def test_pr_of_a_repo_without_a_base_still_goes_into_main(self):
        self.config.repos_base_branch = {}
        body = self.pr_ready()
        with mock.patch.object(lead, "_gh_ready", return_value=False):
            result = lead.cmd_pr(self.config, "VEN-14", "VEN-14: Smoke", body)
        self.assertEqual(result["base"], "main")

    def test_the_branch_diff_is_taken_against_the_base_branch(self):
        self.push(self.BASE, "dev-only.txt", "dev\n")
        self.worker_ran(mode="commit")
        lead.cmd_commit(self.config, "VEN-14", "msg")
        worker = lead.get_worker("VEN-14")
        diff = lead._branch_diff(worker, self.BASE)
        self.assertIn("hello.txt", diff)
        self.assertNotIn("dev-only.txt", diff)  # dev's own commit is not part of the task
        self.assertIn("dev-only.txt", lead._branch_diff(worker))  # against main it would be: the default is main

    def test_main_heads_reads_the_base_branch_of_each_repo(self):
        dev = self.push(self.BASE, "dev.txt", "dev\n")
        main = self.origin_head("main")
        self.assertEqual(lead.main_heads(self.config), {self.REPO: dev})
        self.config.repos_base_branch = {}
        self.assertEqual(lead.main_heads(self.config), {self.REPO: main})

    def test_main_heads_leaves_out_a_base_that_origin_does_not_have(self):
        self.assertEqual(lead.main_heads(self.config), {})  # nothing to compare yet; never a guess from main

    def prune(self):
        prs_file = self.dir / "prs.json"
        prs_file.write_text(json.dumps({self.REPO: []}))
        result = lead.cmd_prune(self.config, prs_file=prs_file)
        self.assertTrue(result["ok"], result)
        return result["repos"][self.REPO]

    def test_prune_judges_a_wip_commit_against_the_base_branch(self):
        # dev's own tip looks like a WIP commit of VEN-3: it is the base's, not the branch's, so nothing is at risk
        self.push(self.BASE, "x.txt", "x\n", message="VEN-3: WIP (timeout)", date=self.OLD)
        git(self.repo, "fetch", "-q", "origin")
        git(self.repo, "branch", "task/VEN-3-on-the-base", f"origin/{self.BASE}")
        self.config.repos_base_branch = {}
        self.assertIn({"branch": "task/VEN-3-on-the-base", "reason": "WIP commit"}, self.prune()["keep"])  # vs main
        self.config.repos_base_branch = {self.REPO: self.BASE}
        chosen = self.prune()
        self.assertEqual([item["branch"] for item in chosen["delete"]], ["task/VEN-3-on-the-base"])
        self.assertEqual(chosen["keep"], [])

    def test_prune_keeps_a_branch_with_a_wip_commit_on_top_of_the_base(self):
        self.push(self.BASE, "dev.txt", "dev\n")
        git(self.repo, "fetch", "-q", "origin")
        git(self.repo, "switch", "-q", "-c", "task/VEN-2-wip", f"origin/{self.BASE}")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "--allow-empty", "-m", "VEN-2: WIP (timeout)"],
                       check=True, env={**os.environ, "GIT_COMMITTER_DATE": self.OLD})
        git(self.repo, "switch", "-q", "main")
        chosen = self.prune()
        self.assertIn({"branch": "task/VEN-2-wip", "reason": "WIP commit"}, chosen["keep"])
        self.assertTrue(git(self.repo, "branch", "--list", "task/VEN-2-wip"))


class LeadSessionTest(LeadTestBase):
    def test_context_tokens_uses_last_main_thread_message(self):
        path = self.dir / "t.jsonl"
        transcript(path, ({"input_tokens": 10, "cache_read_input_tokens": 100, "output_tokens": 5}, False),
                   ({"input_tokens": 1, "cache_creation_input_tokens": 2000, "cache_read_input_tokens": 30000,
                     "output_tokens": 40}, False),
                   ({"input_tokens": 999999}, True))
        self.assertEqual(lead.context_tokens(path), 32041)
        self.assertEqual(lead.context_tokens(self.dir / "missing.jsonl"), 0)

    def hook(self, tokens, role="lead", limit=None):
        path = self.dir / "t.jsonl"
        transcript(path, ({"cache_read_input_tokens": tokens}, False))
        env = {"VENTURE_ROLE": role}
        if limit:
            env["VENTURE_LEAD_CONTEXT_LIMIT"] = str(limit)
        with mock.patch.dict(os.environ, env):
            return lead.cmd_lead_hook(self.config, json.dumps({"transcript_path": str(path)}))

    def test_hook_silent_below_limit(self):
        self.assertEqual(self.hook(100_000), "")
        self.assertEqual(json.loads((self.state / "lead-context.json").read_text())["tokens"], 100_000)

    def test_hook_tells_lead_to_hand_off_at_limit(self):
        out = json.loads(self.hook(250_000))
        msg = out["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        self.assertIn("handoff", msg)
        self.assertIn("lead-journal.md", msg)

    def test_hook_limit_override_for_handoff_test(self):
        self.assertTrue(self.hook(31_000, limit=30_000))

    def test_hook_only_for_lead(self):
        self.assertEqual(self.hook(900_000, role="worker"), "")
        self.assertEqual(lead.cmd_lead_hook(self.config, "not json"), "")

    def test_lead_end_logs_each_lead_change(self):
        lead.cmd_lead_start(self.config)
        self.hook(260_000)
        self.assertEqual(lead.cmd_lead_end(self.config, 0)["reason"], "handoff")
        lead.cmd_lead_start(self.config)
        lead.cmd_lead_idle(self.config)
        self.assertEqual(lead.cmd_lead_end(self.config, 0)["reason"], "idle")
        lead.cmd_lead_start(self.config)
        self.assertEqual(lead.cmd_lead_end(self.config, 1)["reason"], "exit")
        rows = list(csv.DictReader((self.state / "runs.csv").read_text().splitlines()))
        self.assertEqual([(r["event"], r["status"]) for r in rows],
                         [("lead", "handoff"), ("lead", "idle"), ("lead", "exit")])
        self.assertEqual(rows[0]["context_tokens"], "260000")

    def test_stream_formatter(self):
        tool = json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Taking VEN-14."},
            {"type": "tool_use", "name": "Bash", "input": {"command": "venture workers"}}]}})
        self.assertEqual(lead.format_stream_line(tool), "Taking VEN-14.\n→ Bash venture workers")
        self.assertIsNone(lead.format_stream_line(json.dumps({"type": "user"})))
        self.assertIn("lead session ended", lead.format_stream_line(json.dumps({"type": "result", "subtype": "success"})))

    def test_stream_formatter_keeps_a_tool_step_on_one_line(self):
        tool = json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "git commit -m 'a\n\nb'"}}]}})
        self.assertEqual(lead.format_stream_line(tool), "→ Bash git commit -m 'a b'")

    def test_stream_formatter_survives_unexpected_events(self):
        self.assertIsNone(lead.format_stream_line("42"))
        self.assertIsNone(lead.format_stream_line(json.dumps({"type": "assistant", "message": {"content": ["x"]}})))
        self.assertEqual(lead.format_stream_line("plain text\n"), "plain text")


class CliTest(LeadTestBase):
    def run_cli(self, *argv):
        cfg = self.dir / "c.toml"
        cfg.write_text(f'[repos]\n"venture/ii" = "{self.repo}"\n[paths]\nlog_dir = "{self.dir / "logs"}"\n')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--config", str(cfg), *argv])
        return code, out.getvalue()

    def test_error_is_json_exit_1(self):
        code, out = self.run_cli("wait", "--ref", "VEN-99")
        self.assertEqual(code, 1)
        self.assertIn("not in the worker registry", json.loads(out)["error"])

    def test_refused_commit_exits_3(self):
        self.run_cli("branch", "--ref", "VEN-14", "--title", "T", "--repo", "venture/ii",
                     "--prs-file", str(self.branch_prs_file()))
        code, out = self.run_cli("commit", "--ref", "VEN-14", "--message", "m")  # nothing taken yet: no intake
        self.assertEqual(code, 1)
        self.assertIn("no intake yet", json.loads(out)["error"])
        lead.update_worker("VEN-14", status="prepared")
        self.intake()  # the worker's run, untouched clone taken
        code, out = self.run_cli("commit", "--ref", "VEN-14", "--message", "m")
        self.assertEqual((code, json.loads(out)["reason"]), (3, "empty"))


class MergeDropTest(LeadTestBase):
    """`lead._merge_drop`: one key of a task's merge.json entry goes, whatever else is there stays."""

    def setUp(self):
        super().setUp()
        lead._merge_write("VEN-1", {"repo": "/r", "go": {"diff_id": "d"}, "failed": {"reason": "ci_failed"},
                                    "tested": {"head": "h"}})
        lead._merge_write("VEN-2", {"failed": {"reason": "x"}, "note": "n"})

    def test_only_that_key_of_that_task_goes(self):
        lead._merge_drop("VEN-1", "failed")
        self.assertEqual(lead._merge_entries(), {
            "VEN-1": {"repo": "/r", "go": {"diff_id": "d"}, "tested": {"head": "h"}},
            "VEN-2": {"failed": {"reason": "x"}, "note": "n"}})  # the other task keeps its own `failed`

    def test_a_dropped_key_stays_dropped_on_disk(self):
        lead._merge_drop("VEN-2", "note")
        self.assertNotIn("note", json.loads(lead.merge_path().read_text())["VEN-2"])

    def test_an_unknown_task_gets_no_entry(self):
        before = lead.merge_path().read_text()
        lead._merge_drop("VEN-3", "failed")
        self.assertNotIn("VEN-3", lead._merge_entries())
        self.assertEqual(lead.merge_path().read_text(), before)

    def test_an_unknown_task_creates_no_file_either(self):
        lead.merge_path().unlink()
        lead._merge_drop("VEN-1", "failed")
        self.assertFalse(lead.merge_path().exists())

    def test_a_missing_key_changes_nothing(self):
        before = lead.merge_path().read_text()
        lead._merge_drop("VEN-1", "reads_failed")
        self.assertEqual(lead.merge_path().read_text(), before)

    def test_a_second_drop_is_a_no_op(self):
        lead._merge_drop("VEN-1", "failed")
        once = lead.merge_path().read_text()
        lead._merge_drop("VEN-1", "failed")
        self.assertEqual(lead.merge_path().read_text(), once)

    def test_an_entry_that_is_not_a_dict_is_left_alone(self):
        lead._merge_write("VEN-4", "stub")
        lead._merge_drop("VEN-4", "failed")
        self.assertEqual(lead._merge_entries()["VEN-4"], "stub")

    def test_the_entries_are_read_under_the_state_lock(self):
        """A change another process makes meanwhile must not be lost: the read and the write share one lock hold."""
        real, held = lead._merge_entries, []

        def spy():
            with open(lead.state_dir() / "state.lock", "a") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    held.append(True)
                else:
                    held.append(False)
            return real()

        with mock.patch.object(lead, "_merge_entries", side_effect=spy):
            lead._merge_drop("VEN-1", "failed")
        self.assertEqual(held, [True])


class ModuleDocstringTest(unittest.TestCase):
    def test_the_state_files_paragraph_keeps_to_120_columns(self):
        """VEN-95: the paragraph that names lead-session.lock and planner-<VEN-n>.lock was re-wrapped. Only its lines are
        pinned: other lines of the docstring were longer before, and are not this change's."""
        lines = lead.__doc__.splitlines()
        paragraph = [line for line in lines if "lead-session.lock" in line or "planner-<VEN-n>.lock" in line]
        self.assertEqual(len(paragraph), 2)  # control: the lines are found, and each name is on a line of its own
        for line in paragraph:
            self.assertLessEqual(len(line), 120, line)


if __name__ == "__main__":
    unittest.main()
