import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import runner
from orchestrator.config import ConfigError, from_dict, load_config
from orchestrator.tests.test_runner import GIT_ENV, git

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.toml"


class LoadConfigTest(unittest.TestCase):
    def test_missing_file_gives_defaults(self):
        config = load_config(Path("/nonexistent/orchestrator.toml"))
        self.assertEqual(config.repos, {})
        self.assertEqual(config.limits.max_parallel, 2)
        self.assertEqual(config.limits.task_timeout_min, 45)
        self.assertEqual(config.limits.idle_board_check_min, 60)
        self.assertIsNone(config.source)

    def test_empty_file_gives_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "empty.toml"
            path.write_text("")
            config = load_config(path)
            self.assertEqual(config.limits.max_runs_per_day, 20)
            self.assertEqual(config.source, path)

    def test_example_config_loads(self):
        config = load_config(EXAMPLE)
        self.assertEqual(config.repos["owner/venture"], Path("/path/to/venture"))
        self.assertEqual(config.limits.max_parallel, 2)
        self.assertEqual(config.limits.task_timeout_min, 45)
        self.assertFalse(str(config.log_dir).startswith("~"))
        self.assertEqual(config.repos_tools["owner/venture"], [
            "Bash(bash skills/inspect/tests/read-only-bash-hook.test.sh:*)",
            "Bash(bash hooks/tests/orc-opus-reminder.test.sh:*)",
            "Bash(bash hooks/tests/orc-opus-budget.test.sh:*)",
            "Bash(bash hooks/tests/install.test.sh:*)",
            "Bash(bash -n:*)",
        ])

    def test_projects_root_is_an_optional_string(self):
        self.assertIsNone(from_dict({}).projects_root)
        self.assertIsNone(from_dict({"paths": {"projects_root": ""}}).projects_root)
        self.assertEqual(from_dict({"paths": {"projects_root": "/p"}}).projects_root, Path("/p"))
        with self.assertRaisesRegex(ConfigError, "paths.projects_root must be a string"):
            from_dict({"paths": {"projects_root": 5}})

    def test_projects_root_must_be_absolute_and_expands_home(self):
        with self.assertRaisesRegex(ConfigError, "must be an absolute path"):
            from_dict({"paths": {"projects_root": "rel/p"}})
        with self.assertRaisesRegex(ConfigError, "paths.projects_root"):
            from_dict({"paths": {"projects_root": "~no-such-user-xyz/p"}})
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}):
            self.assertEqual(from_dict({"paths": {"projects_root": "~/p"}}).projects_root, Path(home) / "p")

    def test_unknown_key_in_paths_is_refused(self):
        with self.assertRaisesRegex(ConfigError, r"unknown keys in \[paths\]: projects_rot"):
            from_dict({"paths": {"projects_rot": "/p"}})

    def test_models_default_to_sonnet_and_opus(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "limits.toml"
            path.write_text("[limits]\n")
            for config in (load_config(Path("/nonexistent/orchestrator.toml")), load_config(path)):
                self.assertEqual((config.limits.worker_model, config.limits.review_model), ("sonnet", "opus"))

    def test_example_config_has_the_default_models(self):
        limits = load_config(EXAMPLE).limits
        self.assertEqual((limits.worker_model, limits.review_model), ("sonnet", "opus"))

    def test_invalid_toml_raises_config_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.toml"
            path.write_text("[limits\n")
            with self.assertRaises(ConfigError):
                load_config(path)


class ValidationTest(unittest.TestCase):
    def test_rejects_non_positive_limit(self):
        with self.assertRaises(ConfigError):
            from_dict({"limits": {"max_parallel": 0}})

    def test_rejects_bool_limit(self):
        with self.assertRaises(ConfigError):
            from_dict({"limits": {"max_turns": True}})

    def test_rejects_unknown_limit(self):
        with self.assertRaises(ConfigError):
            from_dict({"limits": {"max_paralel": 2}})

    def test_custom_models_pass_through(self):
        limits = from_dict({"limits": {"worker_model": "haiku", "review_model": "claude-x-1"}}).limits
        self.assertEqual((limits.worker_model, limits.review_model), ("haiku", "claude-x-1"))

    def test_rejects_empty_or_non_string_model(self):
        for key in ("worker_model", "review_model"):
            for value in ("", 1, True, ["sonnet"]):
                with self.subTest(key=key, value=value):
                    with self.assertRaises(ConfigError) as caught:
                        from_dict({"limits": {key: value}})
                    self.assertIn(f"limits.{key}", str(caught.exception))

    def test_worker_view_defaults_to_stream_and_accepts_chat(self):
        self.assertEqual(from_dict({}).limits.worker_view, "stream")
        self.assertEqual(from_dict({"limits": {"worker_view": "chat"}}).limits.worker_view, "chat")

    def test_rejects_unknown_worker_view(self):
        for value in ("", "tui", 1, True):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError) as caught:
                    from_dict({"limits": {"worker_view": value}})
                self.assertIn("limits.worker_view", str(caught.exception))

    def test_rejects_empty_repo_path(self):
        with self.assertRaises(ConfigError):
            from_dict({"repos": {"venture/ii": ""}})

    def test_rejects_non_table_section(self):
        with self.assertRaises(ConfigError):
            from_dict({"limits": 5})


class AutomergeTest(unittest.TestCase):
    REPOS = {"a/b": "/tmp/a-b"}

    def parsed(self, **automerge):
        return from_dict({"repos": self.REPOS, "automerge": automerge})

    def refused(self, text, **automerge):
        with self.assertRaises(ConfigError) as caught:
            self.parsed(**automerge)
        self.assertIn(text, str(caught.exception))

    def test_defaults_are_off(self):
        automerge = from_dict({}).automerge
        self.assertIs(automerge.enabled, False)
        self.assertEqual((automerge.sensitive, automerge.tests), ([], {}))

    def test_all_keys(self):
        automerge = self.parsed(enabled=True, sensitive=["hooks/*", ".env"],
                                tests={"a/b": ["python3 -m unittest 'x y'", "bash -n z.sh"]}).automerge
        self.assertIs(automerge.enabled, True)
        self.assertEqual(automerge.sensitive, ["hooks/*", ".env"])
        self.assertEqual(automerge.tests, {"a/b": [["python3", "-m", "unittest", "x y"], ["bash", "-n", "z.sh"]]})

    def test_bad_types(self):
        self.refused("automerge.enabled", enabled="yes")
        self.refused("automerge.enabled", enabled=1)
        self.refused("automerge.sensitive", sensitive="hooks/*")
        self.refused("automerge.sensitive", sensitive=["hooks/*", 1])
        self.refused("[automerge.tests]", tests=["python3"])
        self.refused("must be a list", tests={"a/b": "python3 -m unittest"})
        self.refused("non-empty command", tests={"a/b": [["python3", "-m"]]})
        with self.assertRaises(ConfigError):
            from_dict({"automerge": 5})

    def test_bad_quoting(self):
        self.refused("No closing quotation", tests={"a/b": ["python3 'open"]})

    def test_empty_argv(self):
        for command in ("", "   "):
            with self.subTest(command):
                self.refused("non-empty command", tests={"a/b": [command]})

    def test_unknown_keys(self):
        self.refused("unknown keys in [automerge]: enable", enable=True)

    def test_unknown_repo_in_tests(self):
        self.refused("no such repo", tests={"c/d": ["python3"]})

    def test_empty_list_is_accepted_and_means_no_commands(self):
        config = self.parsed(tests={"a/b": []})
        self.assertEqual(config.automerge.tests, {"a/b": []})
        self.assertEqual(config.merge_tests(Path("/tmp/a-b")), [])

    def test_merge_tests_finds_the_repo_by_resolved_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp, "real").resolve()
            real.mkdir()
            link = Path(tmp, "link")
            link.symlink_to(real)
            config = from_dict({"repos": {"a/b": str(link)}, "automerge": {"tests": {"a/b": ["python3 x"]}}})
            self.assertEqual(config.merge_tests(real), [["python3", "x"]])
            self.assertEqual(config.merge_tests(link), [["python3", "x"]])
            self.assertEqual(config.merge_tests(Path(tmp)), [])

    def test_repos_max_file_mib_is_parsed_found_by_path_and_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = from_dict({"repos": {"a/b": tmp, "c/d": "/x"}, "repos_max_file_mib": {"a/b": 50}})
            self.assertEqual(config.max_file_mib(Path(tmp)), 50)
            self.assertIsNone(config.max_file_mib(Path("/x")))  # no setting: the larger of 20 MiB and the biggest blob
            self.assertIsNone(config.max_file_mib(Path("/elsewhere")))
        repos = {"repos": {"a/b": "/x"}}
        for value in (0, -1, "50", 1.5, True, None):
            with self.subTest(value), self.assertRaises(ConfigError):
                from_dict({**repos, "repos_max_file_mib": {"a/b": value}})
        with self.assertRaises(ConfigError):
            from_dict({**repos, "repos_max_file_mib": {"c/d": 5}})

    def test_sandbox_tests_flag_defaults_to_true_and_is_found_by_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = from_dict({"repos": {"a/b": tmp, "c/d": "/x"}, "repos_sandbox_tests": {"a/b": False}})
            self.assertFalse(config.sandbox_tests(Path(tmp)))
            self.assertTrue(config.sandbox_tests(Path("/x")))  # no setting
            self.assertTrue(config.sandbox_tests(Path("/elsewhere")))  # unmapped
        for value in ("false", 0, None, 1):
            with self.subTest(value), self.assertRaises(ConfigError):
                from_dict({"repos": {"a/b": "/x"}, "repos_sandbox_tests": {"a/b": value}})
        with self.assertRaises(ConfigError):
            from_dict({"repos": {"a/b": "/x"}, "repos_sandbox_tests": {"c/d": False}})

    def test_outside_table_is_parsed_and_found_by_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = from_dict({"repos": {"a/b": tmp, "c/d": "/x"}, "outside": {"a/b": {
                "app-pytest": {"command": "app-pytest -x 'a b'"},
                "docker-ps": {"command": "docker ps", "runs_repo_files": False, "timeout_min": 2}}}})
            found = config.outside_commands(Path(tmp))
            self.assertEqual(sorted(found), ["app-pytest", "docker-ps"])
            self.assertEqual((found["app-pytest"].argv, found["app-pytest"].runs_repo_files,
                              found["app-pytest"].timeout_min), (["app-pytest", "-x", "a b"], True, 30))
            self.assertEqual((found["docker-ps"].argv, found["docker-ps"].runs_repo_files, found["docker-ps"].timeout_min),
                             (["docker", "ps"], False, 2))
            self.assertEqual(config.outside_commands(Path("/x")), {})
            self.assertEqual(config.outside_commands(Path("/elsewhere")), {})

    def test_outside_table_is_validated(self):
        repos = {"repos": {"a/b": "/x"}}
        good = {"command": "x"}
        bad = [
            ({"c/d": {"x": good}}, "no such repo"),
            ({"a/b": "x"}, "table of named commands"),
            ({"a/b": {"x": "docker ps"}}, "must be a table"),
            ({"a/b": {"x": {}}}, "non-empty command"),
            ({"a/b": {"x": {"command": ""}}}, "non-empty command"),
            ({"a/b": {"x": {"command": ["docker"]}}}, "non-empty command"),
            ({"a/b": {"x": {"command": "docker 'ps"}}}, "No closing quotation"),
            ({"a/b": {"x": {**good, "shell": True}}}, "unknown keys"),
            ({"a/b": {"x": {**good, "runs_repo_files": "no"}}}, "runs_repo_files"),
            ({"a/b": {"x": {**good, "timeout_min": 0}}}, "timeout_min"),
            ({"a/b": {"x": {**good, "timeout_min": True}}}, "timeout_min"),
            ({"a/b": {"X": good}}, "the name must be"),
            ({"a/b": {"a b": good}}, "the name must be"),
            ({"a/b": {"-x": good}}, "the name must be"),
            ({"a/b": {"x;rm": good}}, "the name must be"),
            ({"a/b": {"x" * 41: good}}, "the name must be"),
        ]
        for outside, message in bad:
            with self.subTest(outside), self.assertRaisesRegex(ConfigError, message):
                from_dict({**repos, "outside": outside})

    def test_example_config_documents_both_and_loads_with_them_unset(self):
        config = load_config(EXAMPLE)
        self.assertEqual((config.repos_sandbox_tests, config.outside), ({}, {}))
        text = EXAMPLE.read_text()
        for part in ("[repos_sandbox_tests]", "[outside]", "runs_repo_files", "venture run-outside"):
            self.assertIn(part, text)

    def test_example_config_outside_entry_parses_when_uncommented(self):
        lines = EXAMPLE.read_text().splitlines()
        start = lines.index('# [outside."owner/app".app-pytest]')
        block = [line[2:] for line in lines[start:start + 4]]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.toml"
            path.write_text('[repos]\n"owner/app" = "/x"\n' + "\n".join(block) + "\n")
            command = load_config(path).outside["owner/app"]["app-pytest"]
        self.assertEqual((command.argv, command.runs_repo_files, command.timeout_min), (["app-pytest"], True, 30))

    def test_example_config_is_off_and_tests_the_repo(self):
        automerge = load_config(EXAMPLE).automerge
        self.assertIs(automerge.enabled, False)
        self.assertIn(["python3", "-m", "unittest", "discover", "orchestrator/tests"],
                      automerge.tests["owner/venture"])


class BaseBranchTest(unittest.TestCase):
    """VEN-51: [repos_base_branch] and [automerge] github_mcp."""

    def parsed(self, branch, repos=None):
        return from_dict({"repos": repos or {"a/b": "/tmp/a-b"}, "repos_base_branch": {"a/b": branch}})

    def test_valid_branch_names_are_accepted(self):
        for branch in ("venture-integration", "release/1.x", "dev", "a_b.c-d"):
            with self.subTest(branch):
                self.assertEqual(self.parsed(branch).repos_base_branch, {"a/b": branch})

    def test_invalid_branch_names_are_refused(self):
        bad = ["", "a..b", "dev/", "dev.lock", "task/x", "task/", "-dev", "--force", "a b", "a;rm", "/dev",
               ".hidden", "a~1", "a:b", 1, True, None, ["dev"]]
        for branch in bad:
            with self.subTest(branch), self.assertRaisesRegex(ConfigError, "repos_base_branch"):
                self.parsed(branch)

    def test_a_trailing_newline_is_refused(self):
        """`$` matches before a final newline: "main\\n" would pass the pattern and then differ from "main" in every
        comparison and go into `refs/heads/<it>` as written."""
        for branch in ("main\n", "dev\n", "release/1.x\n", "dev\n\n"):
            with self.subTest(repr(branch)), self.assertRaisesRegex(ConfigError, "repos_base_branch"):
                self.parsed(branch)

    def test_a_github_mcp_repo_with_a_newline_after_main_does_not_load(self):
        """The newline must not read as a base other than main: that would let the MCP merge into a repo's main."""
        with self.assertRaisesRegex(ConfigError, "repos_base_branch"):
            from_dict({"repos": {"c/d": "/y"}, "repos_base_branch": {"c/d": "main\n"},
                       "automerge": {"github_mcp": ["c/d"]}})

    def test_what_git_refuses_as_a_branch_name_is_refused(self):
        """M1: HEAD, an empty component, a component starting with `.` or ending in `.lock`, a trailing `.`."""
        for branch in ("HEAD", "a//b", "a/.b", "dev.", "a/b.", "a.lock/b", "a/b.lock/c", "a/./b"):
            with self.subTest(branch), self.assertRaisesRegex(ConfigError, "repos_base_branch"):
                self.parsed(branch)
        for branch in ("head", "HEADS", "a/head", "a.b/c.d", "a/b.locked"):
            with self.subTest(branch):
                self.assertEqual(self.parsed(branch).repos_base_branch, {"a/b": branch})

    def test_unknown_repo_is_refused(self):
        with self.assertRaisesRegex(ConfigError, "repos_base_branch.*no such repo"):
            from_dict({"repos": {"a/b": "/x"}, "repos_base_branch": {"c/d": "dev"}})

    def test_non_table_section_is_refused(self):
        with self.assertRaises(ConfigError):
            from_dict({"repos": {"a/b": "/x"}, "repos_base_branch": "dev"})

    def test_base_branch_defaults_to_main_and_is_found_by_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            other = Path(tmp, "other")
            other.mkdir()
            mapped = Path(tmp, "mapped")
            mapped.mkdir()
            link = Path(tmp, "link")
            link.symlink_to(mapped)
            config = from_dict({"repos": {"a/b": str(mapped), "c/d": str(other)},
                                "repos_base_branch": {"a/b": "venture-integration"}})
            self.assertEqual(config.base_branch(mapped), "venture-integration")
            self.assertEqual(config.base_branch(link), "venture-integration")
            self.assertEqual(config.base_branch(other), "main")  # mapped, no entry
            self.assertEqual(config.base_branch(Path(tmp)), "main")  # unmapped
            self.assertEqual(from_dict({}).base_branch(Path("/elsewhere")), "main")
            self.assertEqual(from_dict({}).repos_base_branch, {})

    def test_github_mcp_defaults_to_empty_and_is_parsed(self):
        self.assertEqual(from_dict({}).automerge.github_mcp, [])
        config = from_dict({"repos": {"a/b": "/x", "c/d": "/y"}, "repos_base_branch": {"c/d": "venture-integration"},
                            "automerge": {"github_mcp": ["c/d"]}})
        self.assertEqual(config.automerge.github_mcp, ["c/d"])

    def test_a_github_mcp_repo_on_main_is_refused(self):
        """B1: nothing automatic merges into a repo's main. No entry in [repos_base_branch] means main."""
        repos = {"a/b": "/x", "c/d": "/y"}
        for base in ({}, {"c/d": "main"}, {"a/b": "venture-integration"}):
            with self.subTest(base), self.assertRaisesRegex(ConfigError, r"github_mcp.*'c/d'.*integration branch.*main"):
                from_dict({"repos": repos, "repos_base_branch": base, "automerge": {"github_mcp": ["c/d"]}})

    def test_a_github_mcp_repo_with_its_own_base_loads_next_to_one_on_main_without_mcp(self):
        config = from_dict({"repos": {"a/b": "/x", "c/d": "/y"}, "repos_base_branch": {"c/d": "dev"},
                            "automerge": {"github_mcp": ["c/d"]}})
        self.assertEqual((config.base_branch(Path("/x")), config.automerge.github_mcp), ("main", ["c/d"]))

    def test_github_mcp_is_validated(self):
        repos = {"a/b": "/x"}
        for value, message in (("a/b", "list of strings"), (["a/b", 1], "list of strings"), (5, "list of strings"),
                               ([["a/b"]], "list of strings"), (["c/d"], "no such repo")):
            with self.subTest(value), self.assertRaisesRegex(ConfigError, message):
                from_dict({"repos": repos, "automerge": {"github_mcp": value}})

    def test_merge_via_mcp_is_true_only_for_a_listed_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            listed, unlisted = Path(tmp, "listed"), Path(tmp, "unlisted")
            listed.mkdir()
            unlisted.mkdir()
            config = from_dict({"repos": {"a/b": str(listed), "c/d": str(unlisted)},
                                "repos_base_branch": {"a/b": "venture-integration"},
                                "automerge": {"github_mcp": ["a/b"]}})
            self.assertTrue(config.merge_via_mcp(listed))
            self.assertFalse(config.merge_via_mcp(unlisted))
            self.assertFalse(config.merge_via_mcp(Path(tmp)))  # unmapped
            self.assertFalse(from_dict({}).merge_via_mcp(listed))

    def test_example_config_has_no_base_branch_and_no_mcp_repo_and_documents_both(self):
        config = load_config(EXAMPLE)
        self.assertEqual((config.repos_base_branch, config.automerge.github_mcp), ({}, []))
        self.assertEqual(config.base_branch(Path("/path/to/venture")), "main")
        text = EXAMPLE.read_text()
        for part in ("[repos_base_branch]", "github_mcp"):
            self.assertIn(part, text)

    def test_example_config_entries_parse_when_uncommented(self):
        lines = EXAMPLE.read_text().splitlines()
        base = next(line[2:] for line in lines if line.startswith('# "owner/app" = "'))
        mcp = next(line[2:] for line in lines if line.startswith('# github_mcp = ['))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.toml"
            path.write_text(f'[repos]\n"owner/app" = "/x"\n[repos_base_branch]\n{base}\n'
                            f'[automerge]\n{mcp}\n')
            config = load_config(path)
        self.assertEqual(config.repos_base_branch, {"owner/app": "integration"})
        self.assertEqual(config.automerge.github_mcp, ["owner/app"])


class OwnRepoBaseTest(unittest.TestCase):
    """The orchestrator's own repo stays on main (`venture update` follows origin/main): the config refuses another
    base for it, as `runner.ensure_base` does at run time. Origins are https URLs: nothing here reaches a network."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        patcher = mock.patch.dict(os.environ, GIT_ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ours = self.checkout("ours", "https://github.com/o/x.git")
        patcher = mock.patch.object(runner, "ORCHESTRATOR_REPO", self.ours)
        patcher.start()
        self.addCleanup(patcher.stop)

    def checkout(self, name, origin=None) -> Path:
        path = self.dir / name
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        if origin:
            git(path, "remote", "add", "origin", origin)
        return path

    def parsed(self, repo, base):
        return from_dict({"repos": {"o/x": str(repo)}, "repos_base_branch": {"o/x": base}})

    def test_the_own_repo_with_a_base_other_than_main_is_refused(self):
        for base in ("dev", "venture-integration", "release/1.x"):
            with self.subTest(base), self.assertRaisesRegex(ConfigError, r"repos_base_branch.*own repo must use base main"):
                self.parsed(self.ours, base)

    def test_the_own_repo_through_a_symlink_is_refused_too(self):
        link = self.dir / "link"
        link.symlink_to(self.ours)
        with self.assertRaisesRegex(ConfigError, "own repo must use base main"):
            self.parsed(link, "dev")

    def test_another_checkout_with_the_same_owner_and_name_is_refused_ignoring_case(self):
        origins = ("https://github.com/o/x.git", "https://github.com/O/X.git", "https://github.com/o/x")
        for number, origin in enumerate(origins):
            with self.subTest(origin):
                other = self.checkout(f"other-{number}", origin)
                with self.assertRaisesRegex(ConfigError, "own repo must use base main"):
                    self.parsed(other, "dev")

    def test_the_own_repo_on_main_loads_whether_the_entry_is_there_or_not(self):
        other = self.checkout("other", "https://github.com/O/X.git")
        for repo in (self.ours, other):
            with self.subTest(repo.name):
                self.assertEqual(self.parsed(repo, "main").base_branch(repo), "main")
                self.assertEqual(from_dict({"repos": {"o/x": str(repo)}}).base_branch(repo), "main")

    def test_a_repo_that_is_not_the_orchestrators_loads_with_any_base(self):
        another_name = self.checkout("another-name", "https://github.com/o/y.git")
        another_owner = self.checkout("another-owner", "https://github.com/p/x.git")
        no_origin = self.checkout("no-origin")
        local_origin = self.checkout("local-origin", str(self.dir / "somewhere.git"))
        for repo in (another_name, another_owner, no_origin, local_origin):
            with self.subTest(repo.name):
                self.assertEqual(self.parsed(repo, "dev").base_branch(repo), "dev")

    def test_a_path_that_is_no_checkout_is_not_the_orchestrators(self):
        self.assertEqual(self.parsed(self.dir / "missing", "dev").repos_base_branch, {"o/x": "dev"})


class BoardBackendTest(unittest.TestCase):
    def test_files_is_the_default_and_may_be_written_out(self):
        from_dict({})
        from_dict({"board": {}})
        from_dict({"board": {"backend": "files"}})

    def test_the_removed_notion_backend_is_an_error_that_says_so(self):
        with self.assertRaisesRegex(ConfigError, 'Notion support was removed; use backend = "files"'):
            from_dict({"board": {"backend": "notion"}})

    def test_a_notion_table_is_an_error_that_says_so(self):
        for table in ({"data_source_id": "ds-1"}, {}, {"rules_page": "page-1"}):
            with self.subTest(table), self.assertRaisesRegex(
                    ConfigError, r"Notion support was removed; delete the \[notion\] section"):
                from_dict({"notion": table})

    def test_any_other_value_or_key_is_an_error(self):
        for value in ("trello", "", "Files", 1, True, None):
            with self.subTest(value), self.assertRaisesRegex(ConfigError, 'board.backend must be "files"'):
                from_dict({"board": {"backend": value}})
        with self.assertRaisesRegex(ConfigError, "unknown keys in .board.: path"):
            from_dict({"board": {"path": "/x"}})

    def test_the_example_config_marks_the_board_module_sensitive(self):
        config = load_config(EXAMPLE)
        self.assertIn("orchestrator/board.py", config.automerge.sensitive)
        self.assertIn("orchestrator/board_schema.py", config.automerge.sensitive)
        self.assertNotIn("orchestrator/board_import.py", config.automerge.sensitive)

    def test_the_example_config_marks_the_instance_module_sensitive(self):
        """VEN-59: instance.py decides every per-lead path and name, so a PR that touches it goes to a human."""
        self.assertIn("orchestrator/instance.py", load_config(EXAMPLE).automerge.sensitive)


class UpdateAutoTest(unittest.TestCase):
    def test_off_by_default(self):
        self.assertFalse(from_dict({}).update_auto)
        self.assertFalse(from_dict({"update": {}}).update_auto)

    def test_auto_true_and_false(self):
        self.assertTrue(from_dict({"update": {"auto": True}}).update_auto)
        self.assertFalse(from_dict({"update": {"auto": False}}).update_auto)

    def test_a_value_that_is_no_boolean_is_an_error(self):
        for value in ("true", 1, 0, None):
            with self.subTest(value), self.assertRaisesRegex(ConfigError, "update.auto must be true or false"):
                from_dict({"update": {"auto": value}})

    def test_an_unknown_key_is_an_error(self):
        with self.assertRaisesRegex(ConfigError, "unknown keys in .update.: branch"):
            from_dict({"update": {"auto": True, "branch": "main"}})

    def test_the_example_config_has_it_off(self):
        self.assertFalse(load_config(EXAMPLE).update_auto)


if __name__ == "__main__":
    unittest.main()
