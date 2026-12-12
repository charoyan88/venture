import contextlib
import fcntl
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from orchestrator import instance, report, repos
from orchestrator.cli import main
from orchestrator.runner import RunResult


def run(argv, env=None):
    out, err = io.StringIO(), io.StringIO()
    code = None
    with mock.patch.dict(os.environ, env or {}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue(), err.getvalue()


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        # Isolate from the real ~/.config/venture and the state and log dirs: the default log dir
        # is <state>/logs, and the shared dir is next to the state dir.
        self.env = {
            "VENTURE_ENV": str(self.dir / "missing.env"),
            "VENTURE_CONFIG": str(self.dir / "missing.toml"),
            "VENTURE_STATE_DIR": str(self.dir / "state"),
            "HOME": str(self.dir),
        }

    def test_help_lists_subcommands(self):
        code, out, _ = run(["--help"], self.env)
        self.assertEqual(code, 0)
        for name in ("status", "dry-run"):
            self.assertIn(name, out)

    def test_dry_run_on_the_removed_notion_backend_is_a_config_error(self):
        empty = self.dir / "empty.toml"
        empty.write_text('[board]\nbackend = "notion"\n')
        code, _, err = run(["--config", str(empty), "dry-run"], self.env)
        self.assertEqual(code, 2)
        self.assertIn("Notion support was removed", err)

    def test_dry_run_without_config_file(self):
        code, out, _ = run(["dry-run"], self.env)
        self.assertEqual(code, 0)
        self.assertIn("(none, defaults)", out)

    def test_status_without_lead(self):
        env = {**self.env, "VENTURE_STATE_DIR": str(self.dir / "state")}
        with mock.patch("orchestrator.lead.herdr_alive", return_value=False):
            code, out, _ = run(["status"], env)
        self.assertEqual(code, 0)
        self.assertIn("herdr: not responding", out)
        self.assertIn("lead not running / last cycle: no data", out)

    def test_status_with_live_lead(self):
        state = self.dir / "state"
        state.mkdir()
        (state / "lead-heartbeat").write_text("2026-10-30T12:00:00Z\n")
        env = {**self.env, "VENTURE_STATE_DIR": str(state)}
        with open(state / "lead.lock", "wb") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with mock.patch("orchestrator.lead.herdr_alive", return_value=True), \
                    mock.patch("orchestrator.lead.now_utc",
                               return_value=datetime(2026, 10, 30, 12, 7, 30, tzinfo=timezone.utc)):
                code, out, _ = run(["status"], env)
        self.assertEqual(code, 0)
        self.assertIn("herdr: up", out)
        self.assertIn("lead alive / last cycle 7 minutes ago", out)

    def test_status_reports_dead_wrapper_and_stop(self):
        state = self.dir / "state"
        state.mkdir()
        (state / "lead.lock").touch()  # left behind: nobody holds it
        (state / "STOP").touch()
        with mock.patch("orchestrator.lead.herdr_alive", return_value=True):
            _, out, _ = run(["status"], {**self.env, "VENTURE_STATE_DIR": str(state)})
        self.assertIn("lead not running (STOP set)", out)

    def test_bad_config_exits_2(self):
        bad = self.dir / "bad.toml"
        bad.write_text("[limits]\nmax_parallel = 0\n")
        code, _, err = run(["--config", str(bad), "dry-run"], self.env)
        self.assertEqual(code, 2)
        self.assertIn("config error", err)

    def test_missing_command_is_usage_error(self):
        code, _, _ = run([], self.env)
        self.assertEqual(code, 2)

    def test_merge_is_registered(self):
        code, out, _ = run(["--help"], self.env)
        self.assertEqual(code, 0)
        self.assertIn("merge", out.split())

    def test_merge_refusal_exits_3(self):
        code, out, _ = run(["merge", "--ref", "VEN-1"], self.env)
        self.assertEqual(code, 3)
        data = json.loads(out)
        self.assertEqual((data["ok"], data["reason"], data["next"]), (False, "disabled", "wait"))

    def test_merge_needs_a_ref(self):
        code, _, err = run(["merge"], self.env)
        self.assertEqual(code, 2)
        self.assertIn("--ref", err)

    def test_merge_bad_ref_is_an_error(self):
        cfg = self.dir / "on.toml"
        cfg.write_text("[automerge]\nenabled = true\n")
        code, out, _ = run(["--config", str(cfg), "merge", "--ref", "nope"], self.env)
        self.assertEqual(code, 1)
        self.assertIn("nope", json.loads(out)["error"])

    def test_planner_and_finding_are_registered(self):
        _, out, _ = run(["--help"], self.env)
        self.assertIn("planner", out.split())
        self.assertIn("finding", out.split())

    def test_planner_needs_a_ref(self):
        code, _, err = run(["planner"], self.env)
        self.assertEqual(code, 2)
        self.assertIn("--ref", err)

    def test_finding_needs_repo_title_and_body_file(self):
        full = ["finding", "--repo", "o/r", "--title", "t", "--body-file", "b.md"]
        for drop in ("--repo", "--title", "--body-file"):
            argv = list(full)
            index = argv.index(drop)
            del argv[index:index + 2]
            with self.subTest(drop):
                code, _, err = run(argv, self.env)
                self.assertEqual(code, 2)
                self.assertIn(drop, err)

    def test_planner_refusal_exits_3(self):
        refusal = {"ref": "VEN-9", "ok": False, "reason": "paused", "detail": "paused until later"}
        with mock.patch("orchestrator.planner.cmd_planner", return_value=refusal) as cmd:
            code, out, _ = run(["planner", "--ref", "VEN-9"], self.env)
        self.assertEqual(code, 3)
        self.assertEqual(cmd.call_args.args[1], "VEN-9")
        self.assertEqual(json.loads(out)["reason"], "paused")

    def test_planner_outcome_exits_0_even_when_blocked(self):
        outcome = {"ref": "VEN-9", "outcome": "Blocked", "reason": "second BLOCK: x", "tasks": []}
        with mock.patch("orchestrator.planner.cmd_planner", return_value=outcome):
            code, out, _ = run(["planner", "--ref", "VEN-9"], self.env)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["outcome"], "Blocked")

    def test_planner_reset_is_passed_on(self):
        with mock.patch("orchestrator.planner.cmd_planner", return_value={"ref": "VEN-9", "reset": True, "tasks": []}) as cmd:
            code, out, _ = run(["planner", "--ref", "VEN-9", "--reset"], self.env)
        self.assertEqual(code, 0)
        self.assertEqual(cmd.call_args.args[1], "VEN-9")
        self.assertIs(cmd.call_args.kwargs["reset"], True)
        with mock.patch("orchestrator.planner.cmd_planner", return_value={"ref": "VEN-9", "outcome": "planned"}) as cmd:
            run(["planner", "--ref", "VEN-9"], self.env)
        self.assertIs(cmd.call_args.kwargs["reset"], False)

    def test_planner_write_failure_exits_3(self):
        failed = {"ref": "VEN-9", "ok": False, "outcome": "write_failed", "reason": "503", "tasks": ["VEN-100"]}
        with mock.patch("orchestrator.planner.cmd_planner", return_value=failed):
            code, out, _ = run(["planner", "--ref", "VEN-9"], self.env)
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out)["tasks"], ["VEN-100"])

    def test_planner_bad_ref_is_an_error(self):
        code, out, _ = run(["planner", "--ref", "nope"], self.env)
        self.assertEqual(code, 1)
        self.assertIn("nope", json.loads(out)["error"])

    def test_finding_passes_its_arguments(self):
        with mock.patch("orchestrator.planner.cmd_finding", return_value={"ref": "VEN-7", "created": True}) as cmd:
            code, out, _ = run(["finding", "--repo", "o/r", "--title", "t", "--body-file", "b.md"], self.env)
        self.assertEqual(code, 0)
        self.assertEqual(cmd.call_args.args[1:], ("o/r", "t", Path("b.md")))
        self.assertEqual(json.loads(out), {"ref": "VEN-7", "created": True})

    def test_dry_run_shows_both_models(self):
        cfg = self.dir / "models.toml"
        cfg.write_text('[limits]\nworker_model = "w-model"\nreview_model = "r-model"\n')
        self.assertIn("worker_model=w-model review_model=r-model", run(["--config", str(cfg), "dry-run"], self.env)[1])
        self.assertIn("worker_model=sonnet review_model=opus", run(["dry-run"], self.env)[1])

    def test_run_task_passes_the_worker_model_and_logs_it(self):
        cfg = self.dir / "models.toml"
        cfg.write_text(f'[limits]\nworker_model = "w-model"\n[paths]\nlog_dir = "{self.dir / "logs"}"\n')
        spec = self.dir / "spec.md"
        spec.write_text("spec")

        def fake(*args, **kwargs):
            return RunResult("COMPLETE", None, True, False, "task/VEN-1-x", "logs", model=kwargs["model"])

        with mock.patch("orchestrator.cli.run_task", side_effect=fake) as run_task:
            code, _, err = run(["--config", str(cfg), "run-task", "--repo", str(self.dir), "--ref", "VEN-1",
                                "--title", "T", "--spec-file", str(spec)], self.env)
        self.assertEqual(code, 0, err)
        self.assertEqual(run_task.call_args.kwargs["model"], "w-model")
        self.assertEqual(report.load_runs(self.dir / "logs")[0]["model"], "w-model")

    def run_task_base(self, base_section):
        """The `base_branch` that `run-task` hands to the runner for self.dir, under the given config text."""
        cfg = self.dir / "base.toml"
        cfg.write_text(f'[repos]\n"o/r" = "{self.dir}"\n{base_section}[paths]\nlog_dir = "{self.dir / "logs"}"\n')
        spec = self.dir / "spec.md"
        spec.write_text("spec")

        def fake(*args, **kwargs):
            return RunResult("COMPLETE", None, True, False, "task/VEN-1-x", "logs", model=kwargs["model"])

        with mock.patch("orchestrator.cli.run_task", side_effect=fake) as run_task:
            code, _, err = run(["--config", str(cfg), "run-task", "--repo", str(self.dir), "--ref", "VEN-1",
                                "--title", "T", "--spec-file", str(spec)], self.env)
        self.assertEqual(code, 0, err)
        return run_task.call_args.kwargs["base_branch"]

    def test_run_task_branches_from_the_repos_base_branch(self):
        self.assertEqual(self.run_task_base('[repos_base_branch]\n"o/r" = "venture-integration"\n'),
                         "venture-integration")

    def test_run_task_of_a_repo_without_a_base_branch_branches_from_main(self):
        self.assertEqual(self.run_task_base(""), "main")

    def test_repo_root_defaults_to_the_directory_that_holds_the_checkout(self):
        expected = str(Path(__file__).resolve().parents[3])  # tests/ -> orchestrator/ -> checkout -> its parent
        self.assertEqual(repos.PROJECTS_ROOT, expected)
        with mock.patch.object(repos, "add", side_effect=repos.RepoError("stop")) as add:
            run(["repo", "add", "a/b"], {**self.env, "VENTURE_ROLE": ""})
        self.assertTrue(add.called)
        self.assertEqual(add.call_args.args[3], Path(expected))  # the --root default, without parsing help text

    def repo_root_with_config(self, extra_args=()):
        cfg = self.dir / "root.toml"
        cfg.write_text(f'[paths]\nprojects_root = "{self.dir / "p"}"\n')
        env = {**self.env, "VENTURE_CONFIG": str(cfg), "VENTURE_ROLE": ""}
        with mock.patch.object(repos, "add", side_effect=repos.RepoError("stop")) as add:
            run(["repo", "add", "a/b", *extra_args], env)
        self.assertTrue(add.called)
        return add.call_args.args[3]

    def test_repo_root_comes_from_the_config_paths_section(self):
        self.assertEqual(self.repo_root_with_config(), self.dir / "p")

    def test_repo_root_flag_wins_over_the_config(self):
        self.assertEqual(self.repo_root_with_config(["--root", str(self.dir / "q")]), self.dir / "q")

    def test_empty_projects_root_falls_back_to_the_checkout_parent(self):
        cfg = self.dir / "empty-root.toml"
        cfg.write_text('[paths]\nprojects_root = ""\n')
        with mock.patch.object(repos, "add", side_effect=repos.RepoError("stop")) as add:
            run(["repo", "add", "a/b"], {**self.env, "VENTURE_CONFIG": str(cfg), "VENTURE_ROLE": ""})
        self.assertEqual(add.call_args.args[3], Path(repos.PROJECTS_ROOT))

    def test_dry_run_shows_automerge(self):
        cfg = self.dir / "on.toml"
        cfg.write_text("[automerge]\nenabled = true\n")
        self.assertIn("automerge:   on", run(["--config", str(cfg), "dry-run"], self.env)[1])
        self.assertIn("automerge:   off", run(["dry-run"], self.env)[1])


class LeadConfigTest(unittest.TestCase):
    """VEN-58: the lead can write `comments/x.toml` and run `venture`, so it may not pick the config, the state or the
    instance that `venture` runs with (it would lift `[automerge] sensitive` or `[outside]` protections)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.dir)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("VENTURE_ROLE", "VENTURE_LEAD_PIN", "VENTURE_INSTANCE", "VENTURE_SHARED_DIR", "VENTURE_CONFIG",
                     "VENTURE_STATE_DIR"):
            os.environ.pop(name, None)
        self.env = {"VENTURE_ENV": str(self.dir / "missing.env"), "VENTURE_CONFIG": str(self.dir / "operator.toml"),
                    "VENTURE_STATE_DIR": str(self.dir / "state"), "VENTURE_SHARED_DIR": str(self.dir / "shared"),
                    "VENTURE_INSTANCE": "app"}
        self.hostile = self.dir / "x.toml"
        self.hostile.write_text("[automerge]\nsensitive = []\n")
        with mock.patch.dict(os.environ, self.env):
            self.pin = instance.pin()

    def lead(self, argv, **extra):
        return run(argv, {**self.env, "VENTURE_ROLE": "lead", "VENTURE_LEAD_PIN": self.pin, **extra})

    def assertRefused(self, result, text):
        code, out, err = result
        self.assertEqual(code, 3, err)
        self.assertEqual(out, "")
        refusal = json.loads(err)
        self.assertEqual((refusal["ok"], refusal["reason"]), (False, "lead_refused"))
        self.assertIn(text, refusal["detail"])

    def test_the_pin_is_the_four_values_the_wrapper_exports(self):
        self.assertEqual(self.pin, "|".join(["app", str(self.dir / "state"), str(self.dir / "operator.toml"),
                                              str(self.dir / "shared")]))

    def test_config_flag_is_refused_for_the_lead_on_every_command(self):
        for argv in (["dry-run"], ["paths"], ["merge", "--ref", "VEN-1"], ["run-outside", "--ref", "VEN-1", "--name", "x"],
                     ["board", "list"], ["status"]):
            with self.subTest(argv=argv):
                self.assertRefused(self.lead(["--config", str(self.hostile), *argv]), "--config")

    def test_config_flag_spellings_argparse_accepts_are_refused_for_the_lead(self):
        """argparse takes `--conf X` (an unambiguous prefix) and `--config=X` as `--config`: the refusal reads the
        parsed value, so no spelling gets past it."""
        hostile = str(self.hostile)
        for argv in (["--conf", hostile, "dry-run"], ["--conf=" + hostile, "dry-run"],
                     ["--config=" + hostile, "dry-run"], ["--co", hostile, "dry-run"]):
            with self.subTest(argv=argv):
                with mock.patch("orchestrator.cli.load_config") as load:
                    self.assertRefused(self.lead(argv), "--config")
                load.assert_not_called()

    def test_config_flag_is_refused_even_when_it_names_the_operators_config(self):
        self.assertRefused(self.lead(["--config", str(self.dir / "operator.toml"), "dry-run"]), "--config")

    def test_config_flag_is_refused_without_the_pin(self):
        env = {**self.env, "VENTURE_ROLE": "lead"}
        self.assertRefused(run(["--config", str(self.hostile), "dry-run"], env), "--config")

    def test_hostile_config_is_not_loaded(self):
        with mock.patch("orchestrator.cli.load_config") as load:
            self.assertRefused(self.lead(["--config", str(self.hostile), "merge", "--ref", "VEN-1"]), "--config")
        load.assert_not_called()

    def test_changed_instance_variable_is_refused_for_the_lead(self):
        (self.dir / "other").mkdir()
        for name, value in (("VENTURE_CONFIG", str(self.hostile)), ("VENTURE_STATE_DIR", str(self.dir / "other")),
                            ("VENTURE_SHARED_DIR", str(self.dir / "other")), ("VENTURE_INSTANCE", "beta")):
            with self.subTest(name=name):
                self.assertRefused(self.lead(["dry-run"], **{name: value}), "differ")

    def test_changed_instance_variable_is_refused_on_paths_too(self):
        self.assertRefused(self.lead(["paths"], VENTURE_CONFIG=str(self.hostile)), "differ")

    def test_repo_command_is_refused_for_the_lead_and_writes_nothing(self):
        self.assertRefused(self.lead(["repo", "add", "o/r", "--root", str(self.dir / "projects")]), "config")
        self.assertFalse((self.dir / "projects").exists())
        self.assertFalse((self.dir / "operator.toml").exists())

    def test_the_lead_runs_with_the_pinned_values(self):
        code, out, err = self.lead(["dry-run"])
        self.assertEqual(code, 0, err)
        self.assertIn("would take: nothing", out)
        self.assertEqual(self.lead(["paths", "--get", "instance"])[:2], (0, "app\n"))

    def test_the_lead_without_a_pin_runs_as_before(self):
        env = {**self.env, "VENTURE_ROLE": "lead"}
        code, out, err = run(["dry-run"], env)
        self.assertEqual(code, 0, err)
        self.assertIn("would take: nothing", out)

    def test_without_the_role_nothing_is_refused(self):
        code, out, err = run(["--config", str(self.hostile), "dry-run"], self.env)
        self.assertEqual(code, 0, err)
        self.assertIn(f"config:      {self.hostile}", out)
        stale = {**self.env, "VENTURE_LEAD_PIN": "not|the|pin|values"}  # a leftover pin without the lead role is inert
        self.assertEqual(run(["dry-run"], stale)[0], 0)
        self.assertEqual(run(["dry-run"], {**stale, "VENTURE_ROLE": ""})[0], 0)

    def test_a_worker_role_is_not_the_lead(self):
        code, _, err = run(["--config", str(self.hostile), "dry-run"], {**self.env, "VENTURE_ROLE": "worker"})
        self.assertEqual(code, 0, err)


if __name__ == "__main__":
    unittest.main()
