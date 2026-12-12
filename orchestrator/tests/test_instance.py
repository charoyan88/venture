"""ORC-35: the instance (names and paths derived from VENTURE_INSTANCE), `venture paths`, the instance registry
(`venture instance-register`) and what a spawned worker's tab is given."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import instance, lead
from orchestrator.config import Config, ConfigError, from_dict, load_config
from orchestrator.tests.test_cli import run
from orchestrator.tests.test_lead import LeadTestBase

INSTANCE_VARS = ("VENTURE_INSTANCE", "VENTURE_STATE_DIR", "VENTURE_CONFIG", "VENTURE_SHARED_DIR")


class EnvBase(unittest.TestCase):
    """A temp HOME and none of the instance variables of the operator who runs the tests."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.home = self.dir / "home"
        self.home.mkdir()
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in INSTANCE_VARS:
            os.environ.pop(name, None)

    def env(self, **values):
        patcher = mock.patch.dict(os.environ, values)
        patcher.start()
        self.addCleanup(patcher.stop)


class NameTest(EnvBase):
    def test_default_is_venture(self):
        self.assertEqual(instance.name(), "venture")

    def test_empty_variable_is_the_default_too(self):
        self.env(VENTURE_INSTANCE="")
        self.assertEqual(instance.name(), "venture")

    def test_name_is_lower_cased(self):
        self.env(VENTURE_INSTANCE="App")
        self.assertEqual(instance.name(), "app")

    def test_capitalised_default_is_still_the_default_instance(self):
        self.env(VENTURE_INSTANCE="Venture")
        self.assertEqual(instance.name(), "venture")
        self.assertEqual(instance.state_dir(), self.home / ".local" / "state" / "venture")

    def test_odd_characters_become_underscores(self):
        self.env(VENTURE_INSTANCE="a.b")
        self.assertEqual(instance.name(), "a_b")
        self.assertEqual(instance.sanitize("Ab c/d"), "ab_c_d")

    def test_dash_and_underscore_inside_are_kept(self):
        self.env(VENTURE_INSTANCE="client-1_x")
        self.assertEqual(instance.name(), "client-1_x")

    def test_shared_is_refused(self):
        # the shared dir is venture-shared next to the state dirs: an instance of that name would collide with it
        for raw in ("shared", "Shared"):
            self.env(VENTURE_INSTANCE=raw)
            with self.assertRaises(instance.InstanceError, msg=raw):
                instance.name()

    def test_orchestrator_is_refused(self):
        # config_path() of an instance of that name would be ~/.config/venture/orchestrator.toml, the default one's
        for raw in ("orchestrator", "Orchestrator"):
            self.env(VENTURE_INSTANCE=raw)
            with self.assertRaises(instance.InstanceError, msg=raw):
                instance.name()

    def test_a_name_that_does_not_start_with_a_letter_or_digit_is_refused(self):
        for raw in ("_x", "-x", "!!!", " ", "---"):
            self.env(VENTURE_INSTANCE=raw)
            with self.assertRaises(instance.InstanceError, msg=raw):
                instance.name()

    def test_every_derived_name_refuses_a_bad_instance(self):
        self.env(VENTURE_INSTANCE="shared")
        for derive in (instance.state_dir, instance.config_path, instance.worktree_root, instance.log_dir,
                       instance.shared_dir, instance.workspace, instance.lead_label, instance.unit, instance.paths):
            with self.assertRaises(instance.InstanceError, msg=derive.__name__):
                derive()


class DerivationTest(EnvBase):
    def test_the_default_instance_keeps_the_legacy_names(self):
        state = self.home / ".local" / "state" / "venture"
        self.assertEqual(instance.state_dir(), state)
        self.assertEqual(instance.config_path(), self.home / ".config" / "venture" / "orchestrator.toml")
        self.assertEqual(instance.worktree_root(), state / "worktrees")
        self.assertEqual(instance.log_dir(), state / "logs")
        self.assertEqual(instance.shared_dir(), self.home / ".local" / "state" / "venture-shared")
        self.assertEqual((instance.workspace(), instance.lead_label(), instance.unit()),
                         ("venture", "lead", "venture-lead"))

    def test_another_instance_has_everything_of_its_own(self):
        self.env(VENTURE_INSTANCE="app")
        state = self.home / ".local" / "state" / "venture-app"
        self.assertEqual(instance.state_dir(), state)
        self.assertEqual(instance.config_path(), self.home / ".config" / "venture" / "app.toml")
        self.assertEqual(instance.worktree_root(), state / "worktrees")
        self.assertEqual(instance.log_dir(), state / "logs")
        self.assertEqual((instance.workspace(), instance.lead_label(), instance.unit()),
                         ("venture_app", "lead_app", "venture-lead@app"))

    def test_the_shared_dir_is_the_same_for_every_instance(self):
        shared = instance.shared_dir()
        for name in ("app", "other"):
            self.env(VENTURE_INSTANCE=name)
            self.assertEqual(instance.shared_dir(), shared)
        self.assertEqual(shared.name, "venture-shared")
        self.assertNotEqual(shared, instance.state_dir())

    def test_two_instances_share_no_state_worktree_or_log_path(self):
        self.env(VENTURE_INSTANCE="alpha")
        alpha = (instance.state_dir(), instance.worktree_root(), instance.log_dir(), instance.config_path())
        self.env(VENTURE_INSTANCE="beta")
        beta = (instance.state_dir(), instance.worktree_root(), instance.log_dir(), instance.config_path())
        for a, b in zip(alpha, beta):
            self.assertNotEqual(a, b)
            self.assertFalse(a.is_relative_to(b) or b.is_relative_to(a), (a, b))

    def test_state_dir_override_moves_worktrees_logs_and_the_shared_dir(self):
        self.env(VENTURE_STATE_DIR=str(self.dir / "elsewhere" / "st"))
        self.assertEqual(instance.state_dir(), self.dir / "elsewhere" / "st")
        self.assertEqual(instance.worktree_root(), self.dir / "elsewhere" / "st" / "worktrees")
        self.assertEqual(instance.log_dir(), self.dir / "elsewhere" / "st" / "logs")
        self.assertEqual(instance.shared_dir(), self.dir / "elsewhere" / "venture-shared")

    def test_state_dir_override_wins_over_the_instance_name_but_names_follow_the_instance(self):
        self.env(VENTURE_INSTANCE="app", VENTURE_STATE_DIR=str(self.dir / "st"))
        self.assertEqual(instance.state_dir(), self.dir / "st")
        self.assertEqual(instance.workspace(), "venture_app")
        self.assertEqual(instance.config_path(), self.home / ".config" / "venture" / "app.toml")

    def test_overrides_are_expanded(self):
        self.env(VENTURE_STATE_DIR="~/st", VENTURE_CONFIG="~/c.toml", VENTURE_SHARED_DIR="~/sh")
        self.assertEqual(instance.state_dir(), self.home / "st")
        self.assertEqual(instance.config_path(), self.home / "c.toml")
        self.assertEqual(instance.shared_dir(), self.home / "sh")

    def test_config_override_wins_over_the_instance_name(self):
        self.env(VENTURE_INSTANCE="app", VENTURE_CONFIG=str(self.dir / "mine.toml"))
        self.assertEqual(instance.config_path(), self.dir / "mine.toml")

    def test_shared_dir_override_wins_over_the_state_sibling(self):
        self.env(VENTURE_STATE_DIR=str(self.dir / "st"), VENTURE_SHARED_DIR=str(self.dir / "common"))
        self.assertEqual(instance.shared_dir(), self.dir / "common")

    def test_the_state_derivations_create_nothing(self):
        self.env(VENTURE_INSTANCE="app")
        instance.paths()
        self.assertEqual(list(self.home.iterdir()), [])


class ForConfigTest(EnvBase):
    """VEN-80: `instance.for_config`: which instance (name, state dir) a `--config` file belongs to."""

    def state_of(self, name):
        return self.home / ".local" / "state" / f"venture-{name}"

    def test_no_file_is_the_environments_instance(self):
        self.assertEqual(instance.for_config(None), ("venture", self.home / ".local" / "state" / "venture"))
        self.env(VENTURE_INSTANCE="alpha", VENTURE_STATE_DIR=str(self.dir / "st"))
        self.assertEqual(instance.for_config(None), ("alpha", self.dir / "st"))

    def test_this_instances_own_config_is_the_environments_instance_with_its_state_dir(self):
        self.env(VENTURE_INSTANCE="app", VENTURE_STATE_DIR=str(self.dir / "st"))
        own = self.home / ".config" / "venture" / "app.toml"
        for spelling in (own, str(own), "~/.config/venture/app.toml",
                         str(self.home / ".config" / "venture" / ".." / "venture" / "app.toml")):
            self.assertEqual(instance.for_config(spelling), ("app", self.dir / "st"), spelling)

    def test_a_config_override_is_this_instances_config_whatever_its_name(self):
        self.env(VENTURE_INSTANCE="app", VENTURE_CONFIG=str(self.dir / "mine.toml"),
                 VENTURE_STATE_DIR=str(self.dir / "st"))
        self.assertEqual(instance.for_config(self.dir / "mine.toml"), ("app", self.dir / "st"))

    def test_another_instances_config_gives_that_instances_default_state_dir(self):
        cfg = self.home / ".config" / "venture" / "app.toml"
        self.assertEqual(instance.for_config(cfg), ("app", self.state_of("app")))
        self.assertEqual(instance.for_config(str(cfg)), ("app", self.state_of("app")))
        # not the environment's state dir (a test, or a lead, with its own VENTURE_STATE_DIR)
        self.env(VENTURE_INSTANCE="alpha", VENTURE_STATE_DIR=str(self.dir / "st"))
        self.assertEqual(instance.for_config(cfg), ("app", self.state_of("app")))

    def register(self, name, config, state):
        shared = instance.shared_dir()
        shared.mkdir(parents=True, exist_ok=True)
        path = shared / "instances.json"
        data = json.loads(path.read_text()) if path.exists() else {}
        data[name] = {"config": str(config), "state": str(state), "repos": {}, "board": "files:x"}
        path.write_text(json.dumps(data))

    def test_a_registered_config_gives_the_registered_instance_whatever_its_file_is_called(self):
        """VEN-88 (S3): instances.json holds the `config` of each instance; the file's name is only the fallback."""
        self.register("app", self.dir / "weird-name.toml", self.dir / "app-state")
        self.register("beta", self.dir / "orchestrator.toml", self.dir / "beta-state")
        self.assertEqual(instance.for_config(self.dir / "weird-name.toml"), ("app", self.dir / "app-state"))
        self.assertEqual(instance.for_config(str(self.dir / "sub" / ".." / "weird-name.toml")),
                         ("app", self.dir / "app-state"))
        self.assertEqual(instance.for_config(self.dir / "orchestrator.toml"), ("beta", self.dir / "beta-state"))
        # a file that no entry names still goes by its name, and so does one when the registry is unreadable
        self.assertEqual(instance.for_config(self.dir / "gamma.toml"), ("gamma", self.state_of("gamma")))
        (instance.shared_dir() / "instances.json").write_text("{not json")
        self.assertEqual(instance.for_config(self.dir / "weird-name.toml"),
                         ("weird-name", self.state_of("weird-name")))

    def test_this_instances_own_config_wins_over_a_registry_entry_for_the_same_file(self):
        self.env(VENTURE_INSTANCE="alpha", VENTURE_STATE_DIR=str(self.dir / "st"))
        own = instance.config_path()
        self.register("app", own, self.dir / "app-state")  # a stale entry of a renamed instance
        self.assertEqual(instance.for_config(own), ("alpha", self.dir / "st"))

    def test_the_name_is_taken_from_the_stem_like_an_instance_name(self):
        self.assertEqual(instance.for_config(self.dir / "App.toml"), ("app", self.state_of("app")))
        self.assertEqual(instance.for_config(self.dir / "my.client.toml"), ("my_client", self.state_of("my_client")))

    def test_orchestrator_toml_is_the_default_instance_even_when_the_environment_says_another(self):
        self.env(VENTURE_INSTANCE="other", VENTURE_STATE_DIR=str(self.dir / "st"))
        self.assertEqual(instance.for_config(self.dir / "orchestrator.toml"),
                         ("venture", self.home / ".local" / "state" / "venture"))

    def test_a_reserved_stem_falls_back_to_the_environments_instance(self):
        self.env(VENTURE_INSTANCE="alpha", VENTURE_STATE_DIR=str(self.dir / "st"))
        self.assertEqual(instance.for_config(self.dir / "shared.toml"), ("alpha", self.dir / "st"))

    def test_a_stem_that_is_no_instance_name_falls_back_to_the_environments_instance(self):
        self.env(VENTURE_INSTANCE="alpha", VENTURE_STATE_DIR=str(self.dir / "st"))
        for file in (".toml", "_x.toml", "-x.toml", "---.toml", "!!.toml"):
            self.assertEqual(instance.for_config(self.dir / file), ("alpha", self.dir / "st"), file)

    def test_nothing_is_created(self):
        instance.for_config(self.home / ".config" / "venture" / "app.toml")
        self.assertEqual(list(self.home.iterdir()), [])

    def test_state_dir_itself_is_unchanged(self):
        self.assertEqual(instance.state_dir(), self.home / ".local" / "state" / "venture")
        self.env(VENTURE_INSTANCE="app")
        self.assertEqual(instance.state_dir(), self.state_of("app"))
        self.env(VENTURE_STATE_DIR="~/st")
        self.assertEqual(instance.state_dir(), self.home / "st")  # the override wins over the name


class PermissionRootTest(unittest.TestCase):
    def test_under_home_is_tilde_relative(self):
        self.assertEqual(instance.permission_root(Path("/h/.local/state/venture-x"), Path("/h")),
                         "~/.local/state/venture-x")

    def test_outside_home_is_a_double_slash_absolute_path(self):
        self.assertEqual(instance.permission_root(Path("/var/lib/venture"), Path("/h")), "//var/lib/venture")

    def test_a_sibling_of_home_with_the_same_prefix_is_outside(self):
        self.assertEqual(instance.permission_root(Path("/home2/x"), Path("/home")), "//home2/x")


class PathsTest(EnvBase):
    KEYS = {"instance", "state", "config", "worktrees", "shared", "journal", "pr", "comments", "findings",
            "prs_json", "workspace", "lead_label", "unit", "state_rule"}

    def test_keys_and_values_of_the_default_instance(self):
        paths = instance.paths()
        state = self.home / ".local" / "state" / "venture"
        self.assertEqual(set(paths), self.KEYS)
        self.assertEqual(paths["instance"], "venture")
        self.assertEqual(paths["state"], str(state))
        self.assertEqual(paths["config"], str(self.home / ".config" / "venture" / "orchestrator.toml"))
        self.assertEqual(paths["worktrees"], str(state / "worktrees"))
        self.assertEqual(paths["shared"], str(self.home / ".local" / "state" / "venture-shared"))
        self.assertEqual(paths["journal"], str(state / "lead-journal.md"))
        self.assertEqual(paths["pr"], str(state / "pr"))
        self.assertEqual(paths["comments"], str(state / "comments"))
        self.assertEqual(paths["findings"], str(state / "findings"))
        self.assertEqual(paths["prs_json"], str(state / "prs.json"))
        self.assertEqual((paths["workspace"], paths["lead_label"], paths["unit"]),
                         ("venture", "lead", "venture-lead"))
        self.assertEqual(paths["state_rule"], "~/.local/state/venture")

    def test_keys_and_values_of_another_instance(self):
        self.env(VENTURE_INSTANCE="app")
        paths = instance.paths()
        state = self.home / ".local" / "state" / "venture-app"
        self.assertEqual(set(paths), self.KEYS)
        self.assertEqual(paths["instance"], "app")
        self.assertEqual(paths["state"], str(state))
        self.assertEqual(paths["config"], str(self.home / ".config" / "venture" / "app.toml"))
        self.assertEqual(paths["prs_json"], str(state / "prs.json"))
        self.assertEqual((paths["workspace"], paths["lead_label"], paths["unit"]),
                         ("venture_app", "lead_app", "venture-lead@app"))
        self.assertEqual(paths["state_rule"], "~/.local/state/venture-app")

    def test_state_rule_for_a_state_dir_outside_home(self):
        self.env(VENTURE_STATE_DIR=str(self.dir / "outside" / "st"))
        self.assertEqual(instance.paths()["state_rule"], "/" + str(self.dir / "outside" / "st"))
        self.assertTrue(instance.paths()["state_rule"].startswith("//"))


class OverlapsTest(unittest.TestCase):
    def entry(self, repos=None, board="", config="/c/x.toml"):
        return {"repos": repos or {}, "board": board, "config": config}

    def test_a_clean_instance_has_no_problem(self):
        mine = self.entry({"acme/app": "/r/app"}, "files:/s/mine/board")
        others = {"other": self.entry({"acme/lib": "/r/lib"}, "files:/s/other/board")}
        self.assertEqual(instance.overlaps("me", mine, others), [])

    def test_no_other_instance_is_no_problem(self):
        self.assertEqual(instance.overlaps("me", self.entry({"acme/app": "/r/app"}, "files:/b"), {}), [])

    def test_the_same_slug_is_a_problem_that_names_the_other_instance(self):
        mine = self.entry({"acme/app": "/r/app"})
        others = {"other": self.entry({"acme/app": "/elsewhere/app"}, config="/c/other.toml")}
        problems = instance.overlaps("me", mine, others)
        self.assertEqual(len(problems), 1)
        self.assertIn("acme/app", problems[0])
        self.assertIn("'other'", problems[0])
        self.assertIn("/c/other.toml", problems[0])

    def test_the_same_checkout_under_another_slug_is_a_problem(self):
        mine = self.entry({"acme/app": "/r/app"})
        others = {"other": self.entry({"acme/renamed": "/r/app"})}
        problems = instance.overlaps("me", mine, others)
        self.assertEqual(len(problems), 1)
        self.assertIn("under another name", problems[0])
        self.assertIn("/r/app", problems[0])

    def test_the_same_short_name_under_another_owner_is_a_problem(self):
        mine = self.entry({"acme/app": "/r/mine"})
        others = {"other": self.entry({"someone/app": "/r/theirs"})}
        problems = instance.overlaps("me", mine, others)
        self.assertEqual(len(problems), 1)
        self.assertIn("short name", problems[0])
        self.assertIn("someone/app", problems[0])

    def test_the_short_name_is_compared_after_sanitising(self):
        mine = self.entry({"Acme/App": "/r/mine"})
        others = {"other": self.entry({"someone/app": "/r/theirs"})}
        self.assertEqual(len(instance.overlaps("me", mine, others)), 1)

    def test_two_short_names_inside_one_instance_are_not_a_problem(self):
        mine = self.entry({"acme/app": "/r/a", "someone/app": "/r/b"})
        others = {"other": self.entry({"acme/lib": "/r/lib"})}
        self.assertEqual(instance.overlaps("me", mine, others), [])

    def test_the_same_board_is_a_problem(self):
        mine = self.entry(board="files:/b/one")
        others = {"other": self.entry(board="files:/b/one")}
        problems = instance.overlaps("me", mine, others)
        self.assertEqual(len(problems), 1)
        self.assertIn("files:/b/one", problems[0])
        self.assertIn("'other'", problems[0])

    def test_different_boards_are_not(self):
        mine = self.entry(board="files:/b/one")
        self.assertEqual(instance.overlaps("me", mine, {"other": self.entry(board="files:/b/two")}), [])

    def test_no_board_on_both_sides_is_not_the_same_board(self):
        self.assertEqual(instance.overlaps("me", self.entry(), {"other": self.entry()}), [])

    def test_every_other_instance_that_overlaps_is_named(self):
        mine = self.entry({"acme/app": "/r/app"})
        others = {"b": self.entry({"acme/app": "/x"}), "a": self.entry({"acme/app": "/y"}), "c": self.entry({})}
        problems = instance.overlaps("me", mine, others)
        self.assertEqual(len(problems), 2)
        self.assertIn("'a'", problems[0])  # sorted by name
        self.assertIn("'b'", problems[1])

    def test_it_does_not_touch_its_arguments(self):
        mine = self.entry({"acme/app": "/r/app"}, "b")
        others = {"o": self.entry({"acme/app": "/r/app"}, "b")}
        before = json.dumps([mine, others], sort_keys=True)
        instance.overlaps("me", mine, others)
        self.assertEqual(json.dumps([mine, others], sort_keys=True), before)


class ConfigLogDirTest(EnvBase):
    def test_default_log_dir_is_under_the_default_state_dir(self):
        self.assertEqual(load_config().log_dir, self.home / ".local" / "state" / "venture" / "logs")

    def test_default_log_dir_follows_the_instance(self):
        self.env(VENTURE_INSTANCE="app")
        self.assertEqual(load_config().log_dir, self.home / ".local" / "state" / "venture-app" / "logs")
        self.assertEqual(Config().log_dir, self.home / ".local" / "state" / "venture-app" / "logs")

    def test_default_log_dir_follows_the_state_dir_override(self):
        self.env(VENTURE_STATE_DIR=str(self.dir / "st"))
        self.assertEqual(load_config().log_dir, self.dir / "st" / "logs")

    def test_a_config_file_without_paths_takes_the_instances_logs_too(self):
        cfg = self.dir / "c.toml"
        cfg.write_text('[limits]\nmax_turns = 3\n')
        self.env(VENTURE_INSTANCE="app", VENTURE_CONFIG=str(cfg))
        self.assertEqual(load_config().log_dir, self.home / ".local" / "state" / "venture-app" / "logs")

    def test_paths_log_dir_still_wins(self):
        cfg = self.dir / "c.toml"
        cfg.write_text('[paths]\nlog_dir = "~/my-logs"\n')
        self.env(VENTURE_INSTANCE="app", VENTURE_STATE_DIR=str(self.dir / "st"), VENTURE_CONFIG=str(cfg))
        self.assertEqual(load_config().log_dir, self.home / "my-logs")

    def test_from_dict_without_paths_uses_the_instance(self):
        self.env(VENTURE_INSTANCE="app")
        self.assertEqual(from_dict({}).log_dir, self.home / ".local" / "state" / "venture-app" / "logs")

    def test_an_empty_log_dir_is_still_an_error(self):
        with self.assertRaises(ConfigError):
            from_dict({"paths": {"log_dir": ""}})

    def test_the_config_path_is_the_instances(self):
        from orchestrator.config import config_path
        self.env(VENTURE_INSTANCE="app")
        self.assertEqual(config_path(), self.home / ".config" / "venture" / "app.toml")


class PathsCommandTest(EnvBase):
    def test_prints_the_instances_paths_as_json(self):
        code, out, err = run(["paths"], {"VENTURE_INSTANCE": "app"})
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        state = self.home / ".local" / "state" / "venture-app"
        self.assertEqual(data["instance"], "app")
        self.assertEqual(data["state"], str(state))
        self.assertEqual(data["config"], str(self.home / ".config" / "venture" / "app.toml"))
        self.assertEqual(data["log_dir"], str(state / "logs"))
        self.assertEqual(data["lead_label"], "lead_app")
        self.assertEqual(data["shared"], str(self.home / ".local" / "state" / "venture-shared"))

    def test_the_default_instance(self):
        code, out, err = run(["paths"], {})
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual((data["instance"], data["workspace"], data["lead_label"]), ("venture", "venture", "lead"))
        self.assertEqual(data["state"], str(self.home / ".local" / "state" / "venture"))

    def test_get_prints_one_raw_value(self):
        code, out, err = run(["paths", "--get", "state"], {"VENTURE_INSTANCE": "app"})
        self.assertEqual(code, 0, err)
        self.assertEqual(out, str(self.home / ".local" / "state" / "venture-app") + "\n")

    def test_get_state_rule_and_label(self):
        self.assertEqual(run(["paths", "--get", "state_rule"], {"VENTURE_INSTANCE": "app"})[1],
                         "~/.local/state/venture-app\n")
        self.assertEqual(run(["paths", "--get", "lead_label"], {"VENTURE_INSTANCE": "app"})[1], "lead_app\n")

    def test_get_log_dir_comes_from_the_config(self):
        cfg = self.dir / "c.toml"
        cfg.write_text('[paths]\nlog_dir = "/var/log/ven"\n')
        code, out, err = run(["--config", str(cfg), "paths", "--get", "log_dir"], {})
        self.assertEqual((code, out), (0, "/var/log/ven\n"), err)

    def test_an_unknown_key_is_exit_2_with_the_keys_on_stderr(self):
        code, out, err = run(["paths", "--get", "nosuchkey"], {})
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("nosuchkey", err)
        self.assertIn("state", err)

    def test_a_bad_instance_is_exit_2_instance_error(self):
        for raw in ("shared", "_x"):
            code, out, err = run(["paths"], {"VENTURE_INSTANCE": raw})
            self.assertEqual(code, 2, raw)
            self.assertEqual(out, "", raw)
            self.assertIn("instance error", err, raw)

    def test_a_bad_instance_stops_every_other_command_too(self):
        code, _, err = run(["status"], {"VENTURE_INSTANCE": "shared"})
        self.assertEqual(code, 2)
        self.assertIn("instance error", err)

    def test_paths_work_when_the_config_does_not_load(self):
        bad = self.dir / "bad.toml"
        bad.write_text("this is [not toml")
        code, out, err = run(["paths"], {"VENTURE_CONFIG": str(bad), "VENTURE_INSTANCE": "app"})
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertIsNone(data["log_dir"])
        self.assertEqual(data["instance"], "app")
        self.assertEqual(data["state"], str(self.home / ".local" / "state" / "venture-app"))

    def test_get_log_dir_without_a_loadable_config_is_exit_2(self):
        bad = self.dir / "bad.toml"
        bad.write_text("this is [not toml")
        code, out, err = run(["paths", "--get", "log_dir"], {"VENTURE_CONFIG": str(bad)})
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("log_dir", err)

    def test_get_state_works_when_the_config_does_not_load(self):
        bad = self.dir / "bad.toml"
        bad.write_text("this is [not toml")
        code, out, _ = run(["paths", "--get", "state"], {"VENTURE_CONFIG": str(bad), "VENTURE_STATE_DIR": "/x/st"})
        self.assertEqual((code, out), (0, "/x/st\n"))

    def test_paths_creates_nothing(self):
        run(["paths"], {"VENTURE_INSTANCE": "app"})
        self.assertEqual(list(self.home.iterdir()), [])


class InstanceRegisterTest(LeadTestBase):
    """lead.cmd_instance_register: `self.config` is the instance `venture` (default), peers are written as config
    files and registered in their own environment, the way their wrappers do it."""

    def setUp(self):
        super().setUp()
        self.shared = self.dir / "venture-shared"
        self.cfg_dir = self.dir / "cfg"
        self.cfg_dir.mkdir()

    def peer_config(self, name, repos=None, extra=""):
        path = self.cfg_dir / f"{name}.toml"
        lines = ["[repos]", *(f'"{slug}" = "{where}"' for slug, where in (repos or {}).items())]
        path.write_text("\n".join(lines) + "\n" + extra)
        return path

    def register_peer(self, name, repos=None, extra="", state=None):
        cfg = self.peer_config(name, repos, extra)
        env = {"VENTURE_INSTANCE": name, "VENTURE_STATE_DIR": str(state or self.dir / f"state-{name}"),
               "VENTURE_CONFIG": str(cfg), "VENTURE_SHARED_DIR": str(self.shared)}
        with mock.patch.dict(os.environ, env):
            return lead.cmd_instance_register(load_config()), cfg

    def registry(self):
        return json.loads((self.shared / "instances.json").read_text())

    def test_first_registration_writes_the_registry(self):
        out = lead.cmd_instance_register(self.config)
        self.assertTrue(out["ok"])
        self.assertEqual(out["instance"], "venture")
        entry = self.registry()["venture"]
        self.assertEqual(entry["repos"], {"venture/ii": str(self.repo.resolve())})
        self.assertEqual(entry["state"], str(self.state))
        self.assertEqual(entry["board"], "files:" + os.path.realpath(self.state / "board"))
        self.assertEqual(entry["config"], str(self.dir / ".config" / "venture" / "orchestrator.toml"))
        self.assertEqual(list(self.registry()), ["venture"])
        self.assertTrue((self.shared / "instances.lock").exists())

    def test_the_entry_names_the_config_file_the_instance_was_loaded_from(self):
        cfg = self.peer_config("venture", {"venture/ii": str(self.repo)})
        lead.cmd_instance_register(load_config(cfg))
        self.assertEqual(self.registry()["venture"]["config"], str(cfg))

    def test_registering_again_is_fine_and_keeps_one_entry(self):
        self.assertTrue(lead.cmd_instance_register(self.config)["ok"])
        self.assertTrue(lead.cmd_instance_register(self.config)["ok"])
        self.assertEqual(list(self.registry()), ["venture"])

    def test_reregistering_picks_up_a_changed_repo_list(self):
        lead.cmd_instance_register(self.config)
        self.config.repos = {"venture/other": self.dir / "other"}
        lead.cmd_instance_register(self.config)
        self.assertEqual(list(self.registry()["venture"]["repos"]), ["venture/other"])

    def test_a_peer_with_other_repos_registers_next_to_me(self):
        # my entry survives the peer's registration only while my config file exists (see the "gone" test below)
        mine = instance.config_path()
        mine.parent.mkdir(parents=True)
        mine.write_text(f'[repos]\n"venture/ii" = "{self.repo}"\n')
        lead.cmd_instance_register(load_config())
        out, _ = self.register_peer("alpha", {"acme/lib": str(self.dir / "lib")})
        self.assertTrue(out["ok"], out)
        self.assertEqual(sorted(self.registry()), ["alpha", "venture"])

    def test_the_same_repo_in_another_instance_is_refused_and_nothing_is_written(self):
        out, _ = self.register_peer("alpha", {"venture/ii": str(self.repo)})
        self.assertTrue(out["ok"], out)
        before = (self.shared / "instances.json").read_bytes()
        out = lead.cmd_instance_register(self.config)
        self.assertFalse(out["ok"])
        self.assertEqual((out["reason"], out["instance"]), ("overlap", "venture"))
        self.assertEqual(len(out["problems"]), 1)
        self.assertIn("venture/ii", out["problems"][0])
        self.assertIn("'alpha'", out["problems"][0])
        self.assertEqual(out["detail"], out["problems"][0])
        self.assertEqual((self.shared / "instances.json").read_bytes(), before)
        self.assertNotIn("venture", self.registry())

    def test_the_same_checkout_under_another_slug_is_refused(self):
        self.register_peer("alpha", {"someone/renamed-ii": str(self.repo)})
        out = lead.cmd_instance_register(self.config)
        self.assertEqual((out["ok"], out["reason"]), (False, "overlap"))
        self.assertIn("under another name", out["problems"][0])
        self.assertNotIn("venture", self.registry())

    def test_the_same_checkout_reached_through_a_symlink_is_refused(self):
        link = self.dir / "link-to-repo"
        link.symlink_to(self.repo)
        self.register_peer("alpha", {"someone/linked": str(link)})
        out = lead.cmd_instance_register(self.config)
        self.assertEqual((out["ok"], out["reason"]), (False, "overlap"))

    def test_the_same_short_name_under_another_owner_is_refused(self):
        self.register_peer("alpha", {"someone/ii": str(self.dir / "their-ii")})
        out = lead.cmd_instance_register(self.config)
        self.assertEqual((out["ok"], out["reason"]), (False, "overlap"))
        self.assertIn("short name", out["problems"][0])

    def test_two_short_names_inside_my_own_instance_are_fine(self):
        self.config.repos = {"venture/ii": self.repo, "someone/ii": self.dir / "their-ii"}
        self.assertTrue(lead.cmd_instance_register(self.config)["ok"])
        self.assertTrue(lead.cmd_instance_register(self.config)["ok"])

    def test_one_files_board_reached_from_two_state_dirs_is_refused(self):
        # the peer's board directory is a link to mine: two leads would write one board
        (self.state / "board").mkdir(parents=True)
        peer_state = self.dir / "state-alpha"
        peer_state.mkdir()
        (peer_state / "board").symlink_to(self.state / "board")
        self.register_peer("alpha", state=peer_state)
        out = lead.cmd_instance_register(Config())
        self.assertEqual((out["ok"], out["reason"]), (False, "overlap"))
        self.assertIn("the board", out["problems"][0])

    def test_separate_files_boards_are_fine(self):
        self.register_peer("alpha")
        self.assertTrue(lead.cmd_instance_register(Config())["ok"])

    def test_an_entry_with_my_state_dir_under_another_name_is_replaced_not_checked(self):
        cfg = self.peer_config("old", {"venture/ii": str(self.repo)})
        lead._write_json(lead.instances_path(), {
            "old": {"state": str(self.state), "config": str(cfg), "board": "files:/x",
                    "repos": {"venture/ii": str(self.repo.resolve())}}})
        out = lead.cmd_instance_register(self.config)
        self.assertTrue(out["ok"], out)
        self.assertEqual(list(self.registry()), ["venture"])

    def test_an_entry_of_the_same_name_is_replaced_whatever_its_state_dir(self):
        cfg = self.peer_config("venture", {"venture/ii": str(self.repo)})
        lead._write_json(lead.instances_path(), {
            "venture": {"state": str(self.dir / "old-state"), "config": str(cfg), "board": "files:/x",
                        "repos": {"venture/ii": str(self.repo.resolve())}}})
        self.assertTrue(lead.cmd_instance_register(self.config)["ok"])
        self.assertEqual(self.registry()["venture"]["state"], str(self.state))

    def test_a_peer_that_dropped_the_repo_from_its_config_stops_blocking(self):
        _, cfg = self.register_peer("alpha", {"venture/ii": str(self.repo)})
        self.assertFalse(lead.cmd_instance_register(self.config)["ok"])
        self.peer_config("alpha", {"acme/other": str(self.dir / "other")})  # the config is re-read live
        out = lead.cmd_instance_register(self.config)
        self.assertTrue(out["ok"], out)
        self.assertEqual(list(self.registry()["alpha"]["repos"]), ["acme/other"])

    def test_a_peer_whose_config_file_is_gone_is_forgotten(self):
        _, cfg = self.register_peer("alpha", {"venture/ii": str(self.repo)})
        cfg.unlink()
        out = lead.cmd_instance_register(self.config)
        self.assertTrue(out["ok"], out)
        self.assertEqual(list(self.registry()), ["venture"])

    def test_a_peer_whose_config_no_longer_loads_keeps_its_recorded_repos(self):
        _, cfg = self.register_peer("alpha", {"venture/ii": str(self.repo)})
        cfg.write_text("this is [not toml")
        out = lead.cmd_instance_register(self.config)  # refusing is the safe side
        self.assertEqual((out["ok"], out["reason"]), (False, "overlap"))

    def test_a_corrupt_registry_is_an_error_and_is_not_overwritten(self):
        path = lead.instances_path()
        for text in ("{oops", "[]", '{"a": 1}', '"text"'):
            path.write_text(text)
            with self.assertRaises(lead.LeadError, msg=text):
                lead.cmd_instance_register(self.config)
            self.assertEqual(path.read_text(), text)

    def test_my_missing_config_still_registers_with_no_repos(self):
        self.assertFalse((self.dir / ".config" / "venture" / "orchestrator.toml").exists())
        out = lead.cmd_instance_register(load_config())
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.registry()["venture"]["repos"], {})

    def test_a_peer_with_no_repos_blocks_nothing(self):
        self.register_peer("alpha")
        self.assertTrue(lead.cmd_instance_register(self.config)["ok"])

    def test_the_shared_dir_override_decides_where_the_registry_is(self):
        with mock.patch.dict(os.environ, {"VENTURE_SHARED_DIR": str(self.dir / "common")}):
            lead.cmd_instance_register(self.config)
        self.assertTrue((self.dir / "common" / "instances.json").exists())
        self.assertFalse((self.shared / "instances.json").exists())

    # --- through the CLI: exit 3 for a refusal --------------------------------------------------------------

    def cli(self, name, cfg):
        env = {"VENTURE_INSTANCE": name, "VENTURE_CONFIG": str(cfg), "VENTURE_STATE_DIR": str(self.dir / f"state-{name}")}
        return run(["instance-register"], env)

    def test_cli_success_is_exit_0_with_the_entry(self):
        cfg = self.peer_config("beta", {"acme/beta-app": str(self.dir / "beta-app")})
        code, out, err = self.cli("beta", cfg)
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual((data["ok"], data["instance"]), (True, "beta"))
        self.assertEqual(list(self.registry()), ["beta"])

    def test_cli_refusal_is_exit_3_and_names_the_overlap(self):
        self.register_peer("alpha", {"venture/ii": str(self.repo)})
        before = (self.shared / "instances.json").read_bytes()
        cfg = self.peer_config("beta", {"venture/ii": str(self.repo)})
        code, out, _ = self.cli("beta", cfg)
        self.assertEqual(code, 3)
        data = json.loads(out)
        self.assertEqual((data["ok"], data["reason"], data["instance"]), (False, "overlap", "beta"))
        self.assertIn("'alpha'", data["detail"])
        self.assertEqual((self.shared / "instances.json").read_bytes(), before)

    def test_cli_corrupt_registry_is_exit_1_with_an_error(self):
        lead.instances_path().write_text("{oops")
        cfg = self.peer_config("beta")
        code, out, _ = self.cli("beta", cfg)
        self.assertEqual(code, 1)
        self.assertIn("unreadable", json.loads(out)["error"])


class SpawnEnvTest(LeadTestBase):
    """The worker's tab runs `venture worker-run` in a shell the herdr server started: it gets the instance by
    `--env`, in the same `tab create` call (no extra herdr call)."""

    def tab_env(self):
        create = self.herdr_calls()[0]
        self.assertEqual(create[:2], ["tab", "create"])
        pairs = [create[i + 1] for i, arg in enumerate(create) if arg == "--env"]
        return dict(pair.split("=", 1) for pair in pairs), pairs

    def test_tab_create_carries_the_instance_variables(self):
        self.spawned()
        env, pairs = self.tab_env()
        self.assertEqual(len(pairs), len(set(pairs)))
        self.assertEqual(env, {
            "VENTURE_ROLE": "worker", "VENTURE_INSTANCE": "venture", "VENTURE_STATE_DIR": str(self.state),
            "VENTURE_CONFIG": str(self.dir / ".config" / "venture" / "orchestrator.toml"),
            "VENTURE_SHARED_DIR": str(self.dir / "venture-shared")})

    def test_still_exactly_two_herdr_calls(self):
        self.spawned()
        self.assertEqual([call[:2] for call in self.herdr_calls()], [["tab", "create"], ["pane", "run"]])

    def test_another_instance_gets_its_own_values(self):
        with mock.patch.dict(os.environ, {"VENTURE_INSTANCE": "app"}):
            self.spawned()
            env, _ = self.tab_env()
        self.assertEqual(env["VENTURE_INSTANCE"], "app")
        self.assertEqual(env["VENTURE_CONFIG"], str(self.dir / ".config" / "venture" / "app.toml"))
        self.assertEqual(env["VENTURE_STATE_DIR"], str(self.state))
        self.assertEqual(env["VENTURE_ROLE"], "worker")

    def test_the_config_file_the_lead_was_loaded_from_is_passed_on(self):
        self.config.source = self.dir / "elsewhere.toml"
        self.spawned()
        env, _ = self.tab_env()
        self.assertEqual(env["VENTURE_CONFIG"], str(self.dir / "elsewhere.toml"))

    def test_the_shared_dir_override_is_passed_on(self):
        with mock.patch.dict(os.environ, {"VENTURE_SHARED_DIR": str(self.dir / "common")}):
            self.spawned()
        env, _ = self.tab_env()
        self.assertEqual(env["VENTURE_SHARED_DIR"], str(self.dir / "common"))

    def test_the_lead_role_is_never_given_to_the_tab(self):
        with mock.patch.dict(os.environ, {"VENTURE_ROLE": "lead"}):
            self.spawned()
        env, pairs = self.tab_env()
        self.assertEqual(env["VENTURE_ROLE"], "worker")
        self.assertNotIn("VENTURE_ROLE=lead", pairs)


if __name__ == "__main__":
    unittest.main()
