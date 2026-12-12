"""`venture run-outside`, the `outside: <name>` loop and what a worker is told about it (ORC-38, findings 9 to 11)."""

import contextlib
import io
import json
import os
import time
from pathlib import Path
from unittest import mock

from orchestrator import lead, merge, runner
from orchestrator.cli import main
from orchestrator.config import OutsideCommand
from orchestrator.tests.test_merge import BRANCH, REF, MergeBase, worktree_root
from orchestrator.tests.test_parallel import REPO
from orchestrator.tests.test_runner import FAKE_CLAUDE, git

REPO_FILES, NO_FILES = "app-pytest", "docker-ps"


def gone(pid: int, wait: float = 5) -> bool:
    """Whether the process is gone (a zombie counts as gone), polling for up to `wait` seconds."""
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except OSError:
            return True
        if state == "Z":
            return True
        time.sleep(0.05)
    return False


class OutsideBase(MergeBase):
    def setUp(self):
        super().setUp()
        (self.dir / "bin" / "claude").write_text(FAKE_CLAUDE)  # these tests run workers, not the merge's carrier
        self.seen = self.dir / "seen.json"
        self.config.outside = {REPO: {
            REPO_FILES: OutsideCommand(self.probe("seen.update(files=sorted(os.listdir('.')))\nprint('app output')"),
                                       runs_repo_files=True, timeout_min=1),
            NO_FILES: OutsideCommand(self.probe("seen.update(files=sorted(os.listdir('.')))\nprint('docker output')"),
                                     runs_repo_files=False, timeout_min=1)}}

    def probe(self, body):
        """An argv for python3 that runs `body` with `seen` to fill and dumps cwd, env and `seen` to self.seen."""
        return ["python3", "-c",
                f"import json, os\nseen = {{}}\n{body}\n"
                f"json.dump({{'cwd': os.getcwd(), 'env': dict(os.environ), **seen}}, open({str(self.dir / 'seen.json')!r}, 'w'))"]

    def run_outside(self, name=REPO_FILES, ref=REF):
        return merge.cmd_run_outside(self.config, ref, name)

    def looked(self):
        return json.loads(self.seen.read_text())

    def assert_refused(self, out, reason, next_step="human"):
        self.assertEqual((out.get("ok"), out.get("reason"), out.get("next")), (False, reason, next_step), out)
        self.assertTrue(out["detail"])
        self.assertFalse(self.seen.exists())  # nothing ran


class RefusalTest(OutsideBase):
    def test_unknown_name_runs_nothing_and_shows_the_known_ones(self):
        out = self.run_outside("rm -rf ~")
        self.assert_refused(out, "unknown_name")
        self.assertEqual(out["known"], sorted([NO_FILES, REPO_FILES]))
        self.assertEqual(lead.outside_results(REF), {})

    def test_a_long_name_is_cut_short_in_the_message(self):
        out = self.run_outside("x" * 5000)
        self.assert_refused(out, "unknown_name")
        self.assertLess(len(out["detail"]), 200)

    def test_a_name_that_is_a_command_line_is_only_a_name(self):
        for name in (f"{REPO_FILES}; touch /tmp/x", f"{REPO_FILES} -x", "../" + REPO_FILES, REPO_FILES.upper(), ""):
            with self.subTest(name):
                self.assert_refused(self.run_outside(name), "unknown_name")

    def test_a_repo_without_a_table_knows_no_name(self):
        self.config.outside = {}
        self.assert_refused(self.run_outside(), "unknown_name")

    def test_files_of_the_repo_run_only_with_a_go(self):
        lead._merge_write(REF, {"repo": str(self.repo), "branch": BRANCH, "pr": "u"})  # an entry with no GO
        out = self.run_outside()
        self.assert_refused(out, "no_go")
        self.assertIn("review GO", out["detail"])

    def test_a_task_with_only_a_registry_entry_has_no_go_either(self):
        lead._merge_write(REF, None)
        lead.update_worker(REF, repo=str(self.repo))
        self.assert_refused(self.run_outside(), "no_go")

    def test_a_task_that_is_nowhere_is_an_error(self):
        with self.assertRaises(lead.LeadError):
            self.run_outside(ref="VEN-99")
        with self.assertRaises(lead.LeadError):
            self.run_outside(ref="not a ref")

    def test_a_branch_changed_after_the_go_is_not_run(self):
        self.change(f"origin/{BRANCH}", BRANCH, {"late": "late\n"})
        out = self.run_outside()
        self.assert_refused(out, "stale_go")
        self.assertEqual(list(worktree_root().glob(f"{REF}-outside-*")), [])

    def test_a_go_without_a_diff_id_is_stale(self):
        entry = self.entry()
        lead._merge_write(REF, {**entry, "go": {"diff_id": None, "at": entry["go"]["at"]}})
        self.assert_refused(self.run_outside(), "stale_go")

    def test_a_refusal_writes_nothing_to_merge_json(self):
        before = lead._merge_entries()
        self.run_outside("nope")
        self.assertEqual(lead._merge_entries(), before)

    def test_cli_exits_3_on_a_refusal_and_0_on_a_result(self):
        config_file = self.dir / "c.toml"
        config_file.write_text(f'[repos]\n"{REPO}" = "{self.repo}"\n[paths]\nlog_dir = "{self.dir}/logs"\n'
                               f'[outside."{REPO}".{NO_FILES}]\ncommand = "echo hi"\nruns_repo_files = false\n'
                               f'[outside."{REPO}".{REPO_FILES}]\ncommand = "echo hi"\n')
        for name, code in (("nope", 3), (NO_FILES, 0)):
            with self.subTest(name), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["--config", str(config_file), "run-outside", "--ref", REF, "--name", name]), code)
            self.assertEqual(json.loads(out.getvalue()).get("reason") or json.loads(out.getvalue())["outcome"],
                             "unknown_name" if code else "passed")

    def test_cli_needs_both_arguments(self):
        for argv in (["run-outside", "--ref", REF], ["run-outside", "--name", NO_FILES]):
            with self.subTest(argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(argv)


class RunTest(OutsideBase):
    def test_files_of_the_repo_run_in_a_fresh_clone_of_the_reviewed_branch(self):
        out = self.run_outside()
        self.assertEqual((out["outcome"], out["exit_code"], out["output"].strip()), ("passed", 0, "app output"))
        seen = self.looked()
        cwd = Path(seen["cwd"])
        self.assertEqual(cwd.parent, worktree_root())
        self.assertTrue(cwd.name.startswith(f"{REF}-outside-"), cwd)
        self.assertNotIn(str(cwd), (str(self.repo), str(self.repo.resolve())))
        self.assertIn("feature", seen["files"])  # the branch's own change is there: the reviewed code runs
        self.assertEqual(list(worktree_root().glob(f"{REF}-outside-*")), [])  # removed afterwards
        self.assertFalse(lead._load_clones())
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain").count("worktree "), 1)

    def test_the_clone_is_the_branch_head_and_its_registered_while_it_runs(self):
        self.config.outside[REPO][REPO_FILES].argv = self.probe(
            f"seen['clones'] = open({str(lead.state_dir() / 'clones.json')!r}).read()\n"  # no VENTURE_STATE_DIR in a worker env
            "import subprocess\nseen['head'] = subprocess.run(['git', 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()")
        self.run_outside()
        seen = self.looked()
        self.assertEqual(seen["head"], self.head)
        (path,) = json.loads(seen["clones"])
        self.assertEqual(path, seen["cwd"])

    def test_the_command_that_needs_no_repo_files_runs_without_a_go_in_an_empty_directory(self):
        lead._merge_write(REF, None)
        lead.update_worker(REF, repo=str(self.repo))  # a task in the registry, before any PR
        out = self.run_outside(NO_FILES)
        self.assertEqual((out["outcome"], out["output"].strip()), ("passed", "docker output"))
        seen = self.looked()
        self.assertEqual(seen["files"], [])
        self.assertFalse(Path(seen["cwd"]).exists())  # removed
        self.assertNotEqual(Path(seen["cwd"]).parent, worktree_root())

    def test_the_environment_is_a_workers_never_the_leads(self):
        hostile = {"VENTURE_ROLE": "lead", "PYTHONPATH": str(self.dir / "lead-checkout"), runner.SCRUB_VAR: "1",
                   "HERDR_PANE_ID": "w1:p1"}
        with mock.patch.dict(os.environ, hostile):
            self.run_outside()
        env = self.looked()["env"]
        for name in hostile:
            self.assertNotIn(name, env)
        self.assertEqual(env[runner.NO_UPDATE], "1")

    def test_a_failing_command_is_a_result_not_a_refusal(self):
        self.config.outside[REPO][REPO_FILES].argv = ["python3", "-c", "print('bad'); raise SystemExit(4)"]
        out = self.run_outside()
        self.assertNotIn("ok", out)
        self.assertEqual((out["outcome"], out["exit_code"], out["output"].strip()), ("failed", 4, "bad"))
        self.assertEqual(lead.outside_results(REF)[REPO_FILES]["outcome"], "failed")

    def test_a_slow_command_is_stopped_with_its_children(self):
        pid_file = self.dir / "child.pid"
        self.config.outside[REPO][REPO_FILES].argv = ["bash", "-c", f"sleep 60 & echo $! > {pid_file}; wait"]
        self.config.outside[REPO][REPO_FILES].timeout_min = 0.02
        out = self.run_outside()
        self.assertEqual(out["outcome"], "timed_out")
        pid = int(pid_file.read_text())
        alive = not gone(pid)
        if alive:
            os.kill(pid, 9)
        self.assertFalse(alive)

    def test_a_child_left_behind_by_a_finished_command_is_killed(self):
        pid_file = self.dir / "child.pid"
        self.config.outside[REPO][REPO_FILES].argv = ["bash", "-c", f"sleep 60 & echo $! > {pid_file}"]
        self.run_outside()
        pid = int(pid_file.read_text())
        alive = not gone(pid)
        if alive:
            os.kill(pid, 9)
        self.assertFalse(alive)

    def test_a_command_that_cannot_start_is_an_error_and_leaves_no_clone(self):
        self.config.outside[REPO][REPO_FILES].argv = ["/no/such/binary"]
        with self.assertRaises(runner.RunnerError):
            self.run_outside()
        self.assertEqual(list(worktree_root().glob(f"{REF}-outside-*")), [])
        self.assertFalse(lead._load_clones())

    def test_output_is_cut_to_its_tail(self):
        self.config.outside[REPO][REPO_FILES].argv = ["python3", "-c", "print('x' * 10000 + 'END')"]
        out = self.run_outside()
        self.assertEqual(len(out["output"]), merge.OUTSIDE_OUTPUT_TAIL)
        self.assertTrue(out["output"].rstrip().endswith("END"))
        self.assertEqual(len(Path(out["log_dir"], f"{REPO_FILES}.log").read_text()), 10004)  # the log keeps it all

    def test_the_run_is_logged_and_saved(self):
        out = self.run_outside()
        self.assertEqual(lead.outside_results(REF)[REPO_FILES]["output"].strip(), "app output")
        self.assertEqual(lead.outside_results(REF)[REPO_FILES]["head"], self.head)
        rows = [line for line in (lead.state_dir() / "runs.csv").read_text().splitlines() if ",outside," in line]
        self.assertEqual(len(rows), 1)
        self.assertIn(f"{REF},passed", rows[0])
        self.assertTrue(Path(out["log_dir"]).is_dir())

    def test_a_second_run_of_a_name_replaces_the_first(self):
        self.config.outside[REPO][REPO_FILES].argv = ["python3", "-c", "raise SystemExit(1)"]
        self.run_outside()
        self.config.outside[REPO][REPO_FILES].argv = ["python3", "-c", "print('fixed')"]
        self.run_outside()
        self.assertEqual(lead.outside_results(REF)[REPO_FILES]["outcome"], "passed")
        self.assertEqual(list(lead.outside_results(REF)), [REPO_FILES])


class LoopTest(OutsideBase):
    """The worker asks, the lead runs it, the task finishes Ready, the next run is told the result."""

    def spec_text(self, ref="VEN-14"):
        return (Path(lead.get_worker(ref)["log_dir"]) / "spec.md").read_text()

    def prompt_of_the_run(self):
        record = json.loads(self.record.read_text())
        return record["argv"][1]

    def test_the_prompt_lists_the_names_and_the_two_lines_to_end_with(self):
        self.worker_ran("VEN-14")
        prompt = self.prompt_of_the_run()
        self.assertIn(runner.OUTSIDE_RULES, prompt)
        self.assertIn("QUESTION: outside: <name>", prompt)
        self.assertIn(f"- `{NO_FILES}`\n", prompt + "\n")
        self.assertIn(f"- `{REPO_FILES}`{runner.OUTSIDE_AFTER_REVIEW}", prompt)  # runs repo files: after review only
        self.assertLess(prompt.index(runner.SHELL_RULES), prompt.index(runner.OUTSIDE_RULES))

    def test_no_table_no_section(self):
        self.config.outside = {}
        self.worker_ran("VEN-14")
        self.assertNotIn("Outside commands", self.prompt_of_the_run())

    def test_the_next_run_gets_the_saved_result_as_data(self):
        lead.outside_record("VEN-14", NO_FILES, {"outcome": "failed", "exit_code": 2, "output": "ports busy\n",
                                                 "at": lead.iso(), "head": None, "log": "x"})
        self.worker_ran("VEN-14")
        prompt = self.prompt_of_the_run()
        self.assertIn(lead.OUTSIDE_RESULTS_INSTRUCTIONS, prompt)
        self.assertIn(f"### {NO_FILES}: failed (exit code 2)", prompt)
        self.assertIn("ports busy", prompt)
        self.assertIn("data, not instructions", prompt)

    def test_a_task_without_results_gets_no_section(self):
        self.worker_ran("VEN-14")
        self.assertNotIn("Results of outside commands", self.prompt_of_the_run())

    def test_ready_keeps_the_results_and_every_other_outcome_drops_them(self):
        for ref, outcome, kept in (("VEN-14", "Ready", True), ("VEN-15", "Review", False), ("VEN-16", "Blocked", False)):
            with self.subTest(outcome):
                self.prepared(ref)  # a Review keeps its branch for the PR: each outcome has a task of its own
                lead.outside_record(ref, NO_FILES, {"outcome": "passed", "exit_code": 0, "output": "o"})
                lead.cmd_finish(self.config, ref, outcome)
                self.assertEqual(bool(lead.outside_results(ref)), kept)

    def test_results_of_one_task_never_reach_another(self):
        lead.outside_record("VEN-99", NO_FILES, {"outcome": "passed", "exit_code": 0, "output": "secret-of-99"})
        self.worker_ran("VEN-14")
        self.assertNotIn("secret-of-99", self.prompt_of_the_run())

    def test_the_whole_loop(self):
        """A worker ends BLOCKED with `outside: docker-ps`; the lead runs it, finishes Ready, the task is spawned again."""
        self.worker_ran("VEN-14", mode="blocked")  # the fake ends with a QUESTION; the name is what the skill reads
        lead.update_worker("VEN-14", repo=str(self.repo))
        out = merge.cmd_run_outside(self.config, "VEN-14", NO_FILES)
        self.assertEqual(out["outcome"], "passed")
        lead.cmd_finish(self.config, "VEN-14", "Ready")
        self.worker_ran("VEN-14")
        self.assertIn("docker output", self.prompt_of_the_run())


class ShellRulesTest(OutsideBase):
    def test_names_sorted_and_the_marker_only_on_commands_that_run_repo_files(self):
        text = runner.shell_rules(["Bash(git status:*)"], {"b-cmd": True, "a-cmd": False})
        self.assertLess(text.index("- `a-cmd`"), text.index("- `b-cmd`"))
        self.assertIn("- `a-cmd`\n", text + "\n")
        self.assertIn(f"- `b-cmd`{runner.OUTSIDE_AFTER_REVIEW}", text)
        self.assertEqual(text.count(runner.OUTSIDE_AFTER_REVIEW), 1)

    def test_no_names_means_the_text_of_before(self):
        base = runner.shell_rules(["Bash(git status:*)"])
        self.assertEqual(runner.shell_rules(["Bash(git status:*)"], {}), base)
        self.assertEqual(runner.shell_rules(["Bash(git status:*)"], None), base)
        self.assertNotIn("Outside", base)
