import contextlib
import io
import json
import os
import subprocess
from pathlib import Path
from unittest import mock

from orchestrator import lead, repos, runner
from orchestrator.cli import main
from orchestrator.config import Config, load_config
from orchestrator.tests.test_lead import LeadTestBase
from orchestrator.tests.test_parallel import ParallelBase

SLUG = "acme/tmp-proj"
REF = "INSPECT-TMPPROJ"


class RepoAddBase(LeadTestBase):
    """A projects root with a checkout of the test origin named like the repo, and an empty config file."""

    def setUp(self):
        super().setUp()
        self.root = self.dir / "projects"
        self.root.mkdir()
        self.checkout = self.root / "tmp-proj"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.checkout)], check=True, capture_output=True)
        self.config_file = self.dir / "orchestrator.toml"

    def add(self, slug=SLUG):
        config = load_config(self.config_file)
        return repos.add(config, slug, self.config_file, self.root)

    def add_dev(self):
        dev = self.checkout / ".claude" / "skills" / "dev"
        dev.mkdir(parents=True)
        (dev / "SKILL.md").write_text("dev\n")


class AddTest(RepoAddBase):
    def test_new_repo_without_dev_gets_config_entry_and_inspect_task(self):
        lines = self.add()
        config = load_config(self.config_file)
        self.assertEqual(config.repos, {SLUG: self.checkout})
        entry = lead.load_onboarding()[SLUG]
        self.assertEqual(entry["ref"], REF)
        spec = Path(entry["spec"])
        self.assertEqual(spec.parent, lead.state_dir() / "inspect")
        skills = runner.SKILLS_DIR
        self.assertIn(f"Read `{skills}/inspect/SKILL.md` with the Read tool", spec.read_text())
        self.assertIn("args `[HEADLESS]`", spec.read_text())
        self.assertNotIn("Call the Skill tool", spec.read_text())  # a confined run has no Skill tool
        self.assertIn("`.venture/` (for example `.venture/rule-brief.md`", spec.read_text())
        self.assertIn(".venture-staged/dot-claude/", spec.read_text())
        self.assertNotIn(".venture-staged/.claude", spec.read_text())
        self.assertIn("leave `.venture-staged/` uncommitted", spec.read_text())
        text = "\n".join(lines)
        self.assertIn(f'venture branch --ref {REF} --title "Inspect {SLUG}" --repo {SLUG}', text)
        self.assertIn(f"venture spawn --ref {REF} --spec-file {spec}", text)
        self.assertNotIn("'Repo'", text)  # the files board has no Repo options to extend
        self.assertIn("  Test commands", text)

    def test_second_run_adds_nothing(self):
        self.add()
        config_before = self.config_file.read_text()
        onboarding_before = lead.onboarding_path().read_text()
        lines = self.add()
        self.assertEqual(self.config_file.read_text(), config_before)
        self.assertEqual(config_before.count(SLUG), 1)
        self.assertEqual(lead.onboarding_path().read_text(), onboarding_before)
        self.assertIn("already in [repos]", "\n".join(lines))

    def test_repo_with_dev_gets_no_inspect_task(self):
        self.add_dev()
        lines = self.add()
        self.assertEqual(load_config(self.config_file).repos, {SLUG: self.checkout})
        self.assertEqual(lead.load_onboarding(), {})
        self.assertFalse((lead.state_dir() / "inspect").exists())
        self.assertIn("nothing to do", "\n".join(lines))

    def test_existing_config_text_is_kept(self):
        self.config_file.write_text(
            '# my config\n[board]\nbackend = "files"\n\n[repos]\n# mapped\n"venture/ii" = "/path/to/ii"\n\n'
            '[limits]\nmax_parallel = 3\n')
        self.add_dev()
        self.add()
        text = self.config_file.read_text()
        self.assertIn("# my config\n", text)
        self.assertIn('"venture/ii" = "/path/to/ii"\n', text)
        self.assertIn("max_parallel = 3\n", text)
        config = load_config(self.config_file)
        self.assertEqual(set(config.repos), {"venture/ii", SLUG})
        self.assertEqual(config.limits.max_parallel, 3)

    def test_config_without_repos_table_gets_one(self):
        self.config_file.write_text('[limits]\nmax_parallel = 3')
        self.add_dev()
        self.add()
        self.assertEqual(load_config(self.config_file).repos, {SLUG: self.checkout})

    def test_config_that_would_break_is_left_alone(self):
        self.config_file.write_text('repos = {}\n')
        self.add_dev()
        with self.assertRaises(repos.RepoError):
            self.add()
        self.assertEqual(self.config_file.read_text(), 'repos = {}\n')

    def test_missing_checkout_is_cloned(self):
        def fake_clone(slug, path):
            subprocess.run(["git", "clone", "-q", str(self.origin), str(path)], check=True, capture_output=True)

        with mock.patch.object(repos, "clone_repo", side_effect=fake_clone) as clone:
            lines = repos.add(Config(), "acme/fresh", self.config_file, self.root)
        clone.assert_called_once_with("acme/fresh", self.root / "fresh")
        self.assertIn("(cloned)", "\n".join(lines))
        self.assertEqual(load_config(self.config_file).repos, {"acme/fresh": self.root / "fresh"})

    def test_failed_clone_writes_nothing(self):
        with mock.patch.object(repos, "clone_repo", side_effect=repos.RepoError("no access")):
            with self.assertRaises(repos.RepoError):
                repos.add(Config(), "acme/fresh", self.config_file, self.root)
        self.assertFalse(self.config_file.exists())
        self.assertEqual(lead.load_onboarding(), {})

    def test_path_that_is_not_a_checkout_is_an_error(self):
        (self.root / "plain").mkdir()
        with self.assertRaises(repos.RepoError):
            repos.add(Config(), "acme/plain", self.config_file, self.root)

    def test_bad_slugs(self):
        for slug in ("app", "a/b/c", "../x", "acme/..", "acme/", "/x", "ac me/x", "acme/x;rm"):
            with self.subTest(slug=slug), self.assertRaises(repos.RepoError):
                repos.split_slug(slug)

    def test_ref_is_valid_for_any_name(self):
        for name in ("app", "my.repo-2", "---", "a" * 60):
            self.assertRegex(repos.inspect_ref(name), lead.REF_RE)


class OverlapTest(RepoAddBase):
    """VEN-59 (M5): `repo add` checks the new repo against the other registered instances, as the wrapper's
    `instance-register` does at start: a refused repo is neither cloned nor written to the config."""

    def register_peer(self, repos):
        cfg = self.dir / "alpha.toml"
        cfg.write_text("[repos]\n" + "".join(f'"{slug}" = "{path}"\n' for slug, path in repos.items()))
        env = {"VENTURE_INSTANCE": "alpha", "VENTURE_STATE_DIR": str(self.dir / "state-alpha"),
               "VENTURE_CONFIG": str(cfg), "VENTURE_SHARED_DIR": str(self.dir / "venture-shared")}
        with mock.patch.dict(os.environ, env):
            self.assertTrue(lead.cmd_instance_register(load_config())["ok"])

    def refused(self, slug=SLUG):
        with mock.patch.object(repos, "clone_repo") as clone:
            with self.assertRaises(repos.RepoError) as caught:
                self.add(slug)
        clone.assert_not_called()
        self.assertFalse(self.config_file.exists())  # nothing was written
        self.assertEqual(lead.load_onboarding(), {})
        return str(caught.exception)

    def test_a_repo_of_another_instance_is_refused(self):
        self.register_peer({SLUG: str(self.dir / "elsewhere")})
        message = self.refused()
        self.assertIn("'alpha'", message)
        self.assertIn(SLUG, message)

    def test_the_same_checkout_under_another_name_is_refused(self):
        self.register_peer({"other/renamed": str(self.checkout)})
        self.assertIn("under another name", self.refused())

    def test_the_short_name_of_another_instances_repo_is_refused(self):
        self.register_peer({"other/tmp-proj": str(self.dir / "elsewhere")})
        self.assertIn("short name", self.refused())

    def test_a_repo_nobody_else_has_is_added(self):
        self.register_peer({"acme/lib": str(self.dir / "lib")})
        self.add_dev()
        self.add()
        self.assertEqual(load_config(self.config_file).repos, {SLUG: self.checkout})

    def test_a_repo_already_in_this_instances_config_is_not_checked_again(self):
        self.register_peer({SLUG: str(self.dir / "elsewhere")})
        self.config_file.write_text(f'[repos]\n"{SLUG}" = "{self.checkout}"\n')
        self.add_dev()
        self.assertIn("already in [repos]", "\n".join(self.add()))

    def test_the_cli_reports_the_refusal(self):
        self.register_peer({SLUG: str(self.dir / "elsewhere")})
        err = io.StringIO()
        with contextlib.redirect_stderr(err), mock.patch.object(repos, "clone_repo"):
            code = main(["--config", str(self.config_file), "repo", "add", SLUG, "--root", str(self.root)])
        self.assertEqual(code, 1)
        self.assertIn("overlaps another instance", err.getvalue())
        self.assertFalse(self.config_file.exists())


class OverlapOfAnotherConfigTest(RepoAddBase):
    """VEN-80: `repo add --config <dir>/app.toml` is checked as the instance that file belongs to (`app`), not as
    the instance of the environment (here the default one, whose state dir is `self.state`)."""

    def register(self, name, repos, cfg_name):
        cfg = self.dir / cfg_name
        cfg.write_text("[repos]\n" + "".join(f'"{slug}" = "{path}"\n' for slug, path in repos.items()))
        env = {"VENTURE_INSTANCE": name, "VENTURE_STATE_DIR": str(self.dir / f"state-{name}"),
               "VENTURE_CONFIG": str(cfg), "VENTURE_SHARED_DIR": str(self.dir / "venture-shared")}
        with mock.patch.dict(os.environ, env):
            self.assertTrue(lead.cmd_instance_register(load_config())["ok"])

    def add_to(self, cfg_name):
        cfg = self.dir / cfg_name
        with mock.patch.object(repos, "clone_repo"):
            return repos.add(load_config(cfg), SLUG, cfg, self.root), cfg

    def test_a_config_of_another_instance_is_refused_before_anything_is_done(self):
        """VEN-88 (S2): the /inspect spec and onboarding.json go to the state dir of the instance of the environment, so
        a `--config` of another instance would hold the wrong lead's tasks: refused, with nothing cloned or written."""
        with mock.patch.object(repos, "clone_repo") as clone, self.assertRaises(repos.RepoError) as caught:
            repos.add(Config(), SLUG, self.dir / "app.toml", self.dir / "new-root")
        self.assertIn("instance 'app'", str(caught.exception))
        self.assertIn("VENTURE_INSTANCE=app", str(caught.exception))
        clone.assert_not_called()
        self.assertFalse((self.dir / "app.toml").exists())
        self.assertFalse((self.dir / "new-root").exists())
        self.assertEqual(lead.load_onboarding(), {})
        self.assertFalse((lead.state_dir() / "inspect").exists())

    def test_the_refusal_for_an_unregistered_instance_names_its_config_and_says_nothing_was_added(self):
        """VEN-95: an instance that is not in the registry yet cannot be reached by VENTURE_INSTANCE alone (its state
        dir and config come from the name), so the hint also gives VENTURE_CONFIG=<the file>."""
        cfg = self.dir / "my-lead.toml"  # a file name that is not `app`: the instance is named after its stem
        with mock.patch.object(repos, "clone_repo") as clone, self.assertRaises(repos.RepoError) as caught:
            repos.add(Config(), SLUG, cfg, self.dir / "new-root")
        text = str(caught.exception)
        self.assertIn("instance 'my-lead'", text)
        self.assertIn("VENTURE_INSTANCE=my-lead", text)
        self.assertIn(f"VENTURE_CONFIG={cfg}", text)
        self.assertIn("nothing was added", text)
        clone.assert_not_called()
        self.assertFalse(cfg.exists())
        self.assertFalse((self.dir / "new-root").exists())

    def test_the_cli_refuses_a_config_of_another_instance(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), mock.patch.object(repos, "clone_repo") as clone:
            code = main(["--config", str(self.dir / "app.toml"), "repo", "add", SLUG, "--root", str(self.root)])
        self.assertEqual(code, 1)
        self.assertIn("VENTURE_INSTANCE=app", err.getvalue())
        clone.assert_not_called()

    def test_a_config_registered_for_the_environments_instance_is_accepted_whatever_its_name(self):
        """The registry names the owner of a file (VEN-88, S3), so a file with another instance's stem is not refused
        when the registry says it is this instance's."""
        self.register("app", {}, "mine.toml")
        self.add_dev()
        with mock.patch.dict(os.environ, {"VENTURE_INSTANCE": "app"}):
            lines, cfg = self.add_to("mine.toml")
        self.assertIn("added", "\n".join(lines))
        self.assertEqual(load_config(cfg).repos, {SLUG: self.checkout})

    def test_the_default_instance_holding_the_repo_blocks_another_configs_add(self):
        self.register("venture", {SLUG: str(self.dir / "elsewhere")}, "orchestrator-peer.toml")
        with mock.patch.dict(os.environ, {"VENTURE_INSTANCE": "app"}), self.assertRaises(repos.RepoError) as caught:
            self.add_to("app.toml")
        self.assertIn("'venture'", str(caught.exception))
        self.assertIn(SLUG, str(caught.exception))
        self.assertFalse((self.dir / "app.toml").exists())  # nothing was written
        self.assertEqual(lead.load_onboarding(), {})

    def test_the_instances_own_earlier_entry_is_not_a_conflict_with_itself(self):
        # app's entry in the registry (from its old config file) lists the repo; this run is app too
        self.register("app", {SLUG: str(self.checkout)}, "app-old.toml")
        self.add_dev()
        with mock.patch.dict(os.environ, {"VENTURE_INSTANCE": "app"}):
            lines, cfg = self.add_to("app.toml")
        self.assertIn("added", "\n".join(lines))
        self.assertEqual(load_config(cfg).repos, {SLUG: self.checkout})

    def test_control_the_same_entry_blocks_a_config_of_another_instance(self):
        """Without this, the test above would also pass if the registry entry were ignored altogether."""
        self.register("app", {SLUG: str(self.checkout)}, "app-old.toml")
        with mock.patch.dict(os.environ, {"VENTURE_INSTANCE": "other"}), self.assertRaises(repos.RepoError) as caught:
            self.add_to("other.toml")
        self.assertIn("'app'", str(caught.exception))

    def test_without_a_config_file_the_environments_instance_is_checked_as_before(self):
        self.register("alpha", {SLUG: str(self.dir / "elsewhere")}, "alpha.toml")
        problems = lead.repo_overlaps(SLUG, self.checkout)
        self.assertEqual(len(problems), 1)
        self.assertIn("'alpha'", problems[0])
        self.assertIn(SLUG, problems[0])
        self.assertEqual(lead.repo_overlaps("acme/lib", self.dir / "lib"), [])

    def test_without_a_config_file_the_environments_own_entry_is_skipped(self):
        self.register("app", {SLUG: str(self.checkout)}, "app-old.toml")
        with mock.patch.dict(os.environ, {"VENTURE_INSTANCE": "app"}):
            self.assertEqual(lead.repo_overlaps(SLUG, self.checkout), [])
        self.assertEqual(len(lead.repo_overlaps(SLUG, self.checkout)), 1)  # the default instance does see it


class SuggestTest(RepoAddBase):
    def test_stack_proposals(self):
        (self.checkout / "package.json").write_text(json.dumps({"scripts": {"test": "jest"}}))
        (self.checkout / "composer.json").write_text("{}")
        (self.checkout / "Makefile").write_text("build:\n\ttrue\n")
        found = repos.suggest_tests(self.checkout)
        self.assertEqual([command for command, _ in found], ["npm test", "composer test"])

    def test_npm_without_test_script_and_make_with_test(self):
        (self.checkout / "package.json").write_text(json.dumps({"scripts": {"build": "x"}}))
        (self.checkout / "Makefile").write_text("test:\n\ttrue\n")
        self.assertEqual([command for command, _ in repos.suggest_tests(self.checkout)], ["make test"])

    def test_proposal_is_printed_not_written(self):
        (self.checkout / "package.json").write_text(json.dumps({"scripts": {"test": "jest"}}))
        (self.checkout / "composer.json").write_text("{}")
        self.add_dev()
        text = "\n".join(self.add())
        self.assertIn(f'"{SLUG}" = ["Bash(composer test:*)"]', text)  # npm test is allowed already
        self.assertIn(f'"{SLUG}" = ["npm test", "composer test"]', text)
        config = load_config(self.config_file)
        self.assertEqual((config.repos_tools, config.automerge.tests), ({}, {}))

    def test_no_known_stack(self):
        self.add_dev()
        self.assertIn("no known stack", "\n".join(self.add()))


class CliTest(RepoAddBase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--config", str(self.config_file), *argv])
        return code, out.getvalue(), err.getvalue()

    def test_repo_add(self):
        code, out, _ = self.run_cli("repo", "add", SLUG, "--root", str(self.root))
        self.assertEqual(code, 0)
        self.assertIn(f"added {SLUG} to [repos]", out)
        self.assertEqual(load_config(self.config_file).repos, {SLUG: self.checkout})

    def test_bad_slug_exits_1(self):
        code, _, err = self.run_cli("repo", "add", "app", "--root", str(self.root))
        self.assertEqual(code, 1)
        self.assertIn("owner/repo", err)


class HoldTest(ParallelBase):
    """A repo in onboarding.json waits for /dev on origin/main."""

    def setUp(self):
        super().setUp()
        lead.set_onboarding(REPO_KEY, {"ref": "INSPECT-II", "spec": "x", "added": lead.iso()})

    def merge_dev_to_main(self):
        (self.dir / "seed" / ".claude" / "skills" / "dev").mkdir(parents=True)
        self.advance_main(".claude/skills/dev/SKILL.md", "dev\n")

    def test_branch_refuses_its_tasks_but_not_the_inspect_task(self):
        out = self.branch("VEN-1", "a")
        self.assertEqual((out["ok"], out["reason"]), (False, "inspect_pending"))
        self.assertIn("INSPECT-II", out["detail"])
        self.assertNotIn("VEN-1", lead.load_registry()["workers"])
        inspect = lead.cmd_branch(self.config, "INSPECT-II", "Inspect", REPO_KEY, prs_file=self.branch_prs_file())
        self.assertEqual(inspect["status"], "prepared")

    def test_plan_lists_them_as_inspect_pending(self):
        plan = self.plan(ready=self.rows(("VEN-1", "a"), ("VEN-2", "b")))
        self.assertEqual(plan["take"], [])
        self.assertEqual([(w["ref"], w["reason"]) for w in plan["wait"]],
                         [("VEN-1", "inspect_pending"), ("VEN-2", "inspect_pending")])

    def test_plan_holds_the_board_for_the_gate(self):
        self.plan(ready=self.rows(("VEN-1", "a")))
        self.assertEqual(lead.load_gate()["held_board"], {"ready": ["VEN-1"], "review": []})

    def test_merged_dev_releases_the_repo_and_drops_the_entry(self):
        self.merge_dev_to_main()
        plan = self.plan(ready=self.rows(("VEN-1", "a")))
        self.assertEqual([row["ref"] for row in plan["take"]], ["VEN-1"])
        self.assertEqual(lead.load_onboarding(), {})
        self.assertEqual(self.branch("VEN-1", "a")["status"], "prepared")

    def test_other_repos_are_not_held(self):
        rows = [{**row, "repo": "other/repo"} for row in self.rows(("VEN-1", "a"))]
        plan = self.plan(ready=rows)
        self.assertEqual([row["ref"] for row in plan["take"]], ["VEN-1"])

    def test_inspect_worker_gets_the_inspect_tools(self):
        lead.cmd_branch(self.config, "INSPECT-II", "Inspect", REPO_KEY, prs_file=self.branch_prs_file())
        lead.cmd_spawn(self.config, "INSPECT-II", self.spec)
        with mock.patch.object(runner, "run_claude", return_value={"status": "COMPLETE"}) as run:
            with contextlib.redirect_stdout(io.StringIO()):
                lead.cmd_worker_run(self.config, "INSPECT-II")
        tools = run.call_args.kwargs["allowed_tools"]
        self.assertTrue(set(runner.INSPECT_TOOLS) <= set(tools))
        self.assertTrue(set(runner.ALLOWED_TOOLS) <= set(tools))


REPO_KEY = "venture/ii"
