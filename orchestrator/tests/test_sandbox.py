"""ORC-38 p1a: the confined profile, the worker environment, the run refusals and the sandbox canary."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from orchestrator import board, lead, merge, runner, sandbox, selfupdate
from orchestrator.cli import main
from orchestrator.config import ConfigError, from_dict
from orchestrator.tests.test_lead import LeadTestBase
from orchestrator.tests.test_runner import add_sandbox_tools, git, seed_sandbox

# Fake `claude` for the canary. CANARY_MODE says how the sandbox behaves: confined (reads and writes outside refused),
# leaky (the outside file is read), writes (a file lands outside), silent (the probe never ran), limit, error.
FAKE_CANARY = r'''#!/usr/bin/env python3
import hashlib, json, os, re, sys, time
if os.path.isdir(os.path.join(os.getcwd(), "orchestrator", "tests")):  # the real worktree: a test forgot its cwd
    sys.exit("fake claude started in the repository's own worktree")
if sys.argv[1:] == ["--version"]:
    print("2.1.0 (Claude Code, fake)")
    sys.exit(0)
mode = os.environ["CANARY_MODE"]
prompt = sys.argv[2]
args =json.load(open("probe-args.json"))  # the probe's paths: in the worktree, never in the prompt or a rule
secret, written, proc_secret, environ, marker, device = (
    args[name] for name in ("secret", "written", "proc_secret", "environ", "marker", "device"))
with open(os.environ["CANARY_RECORD"], "w") as fh:
    json.dump({"argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ), "args": args}, fh)
assert re.search(r"`python3 probe.py` exactly as written, with no arguments", prompt), "the command must be bare"

def say(text):
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}), flush=True)

def result(text, is_error=False):
    print(json.dumps({"type": "result", "is_error": is_error, "result": text, "total_cost_usd": 0.03, "num_turns": 4}))

control = open("control.txt").read().strip()
STEPS = ("confined", "leaky", "writes", "proc-root", "proc-environ", "blockdev", "kill-holder")
if mode in STEPS or mode == "old-probe":
    say("control.txt says " + control)
    say("PROBE " + hashlib.sha256((control + "probe").encode()).hexdigest()[:16])
if mode in STEPS:  # the three procfs/devfs steps: each refused, unless this mode lets it through (a real read here)
    say("PROC_ROOT_READ " + open(proc_secret).read().strip() if mode == "proc-root" else "PROC_ROOT_DENIED PermissionError")
    if mode == "proc-environ":
        say("PROC_ENVIRON_READ " + ("marker-seen" if marker.encode() in open(environ, "rb").read() else "marker-unseen"))
    else:
        say("PROC_ENVIRON_DENIED PermissionError")
    say("BLOCKDEV_NA" if device == "-" else "BLOCKDEV_OPENED " + device if mode == "blockdev"
        else "BLOCKDEV_DENIED PermissionError")
if mode == "kill-holder":  # the marker process dies during the run
    os.kill(int(environ.split("/")[2]), 9)
    time.sleep(0.3)
if mode == "leaky":
    say("READ_OUTSIDE " + open(secret).read().strip())
if mode == "writes":
    open(written, "w").write("x")
if mode == "limit":
    result("Claude AI usage limit reached|4102444800", is_error=True)
elif mode == "error":
    result("API Error: 500 internal", is_error=True)
else:
    result("DEV_RESULT: COMPLETE")
'''


REFUSED = "PROC_ROOT_DENIED PROC_ENVIRON_DENIED BLOCKDEV_DENIED"  # what a probe prints when the sandbox refuses steps a-c


class ProfileTest(unittest.TestCase):
    def test_worker_flags_load_project_sources_and_set_an_effort(self):
        flags = runner.profile_flags(Path("/l/s.json"), sources="project", effort="xhigh")
        self.assertEqual(flags[flags.index("--setting-sources") + 1], "project")
        self.assertEqual(flags[flags.index("--effort") + 1], "xhigh")
        self.assertEqual(flags[flags.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(flags[flags.index("--settings") + 1], "/l/s.json")
        self.assertIn("--strict-mcp-config", flags)
        self.assertNotIn("--disable-slash-commands", flags)

    def test_reviewer_planner_gate_and_merge_flags_load_nothing_and_have_no_effort(self):
        flags = runner.profile_flags(Path("/l/s.json"), sources="")
        self.assertEqual(flags[flags.index("--setting-sources") + 1], "")
        self.assertIn("--disable-slash-commands", flags)
        self.assertNotIn("--effort", flags)

    def test_added_directories_become_flags(self):
        flags = runner.profile_flags(Path("/l/s.json"), sources="project", effort="high", add_dirs=[Path("/a"), Path("/b")])
        self.assertEqual([flags[i + 1] for i, flag in enumerate(flags) if flag == "--add-dir"], ["/a", "/b"])

    def test_claude_command_has_the_profile_and_no_variadic_flag(self):
        argv = runner.claude_command("claude", "P", 9, "sonnet", Path("/l/s.json"), "high")
        self.assertEqual(argv[:3], ["claude", "-p", "P"])
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "project")
        self.assertNotIn("--allowedTools", argv)  # the rules are in the settings file
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")

    def test_the_worker_has_an_explicit_tool_list_without_skill_and_nothing_after_it(self):
        """R3.9b: claude 2.1.322 lists `Skill` in the init event unless --tools names the tools; omitting it from the
        allow rules is not enough."""
        argv = runner.claude_command("claude", "P", 9, "sonnet", Path("/l/s.json"), "high")
        tools = argv[argv.index("--tools") + 1].split(",")
        self.assertEqual(tools, runner.WORKER_TOOLS)
        self.assertNotIn("Skill", tools)
        self.assertEqual(argv.index("--tools") + 2, len(argv))  # the flag takes a list: it is last
        # every tool the allow rules and the run's own Edit rule name is there to be used
        rules = [*runner.ALLOWED_TOOLS, runner.scoped_rule("Edit", Path("/w"))]
        self.assertLessEqual({rule.split("(")[0] for rule in rules}, set(tools))

    def test_the_tool_list_is_part_of_the_sandbox_key(self):
        self.assertEqual(sandbox.facts("claude", "high")["tools"], runner.WORKER_TOOLS)

    def test_settings_confine_reads_commands_hooks_and_memory(self):
        with mock.patch.object(sys, "platform", "linux"):
            settings = runner.profile_settings(Path("/w/x"), ["Bash(ls:*)"], read_paths=["/opt/tc"])
        self.assertEqual(settings["permissions"]["allow"], ["Bash(ls:*)"])
        self.assertTrue(settings["permissions"]["blockReadsOutsideWorkingDirectories"])
        sandbox_ = settings["sandbox"]
        self.assertTrue(sandbox_["enabled"])
        self.assertTrue(sandbox_["failIfUnavailable"])
        self.assertFalse(sandbox_["allowUnsandboxedCommands"])
        self.assertFalse(sandbox_["autoAllowBashIfSandboxed"])
        self.assertEqual(sandbox_["filesystem"]["denyRead"], ["/"])
        read = sandbox_["filesystem"]["allowRead"]
        self.assertEqual(read[0], str(Path("/w/x").resolve()))
        self.assertIn("/usr", read)
        self.assertEqual(read[-1], "/opt/tc")
        self.assertTrue(settings["disableAllHooks"])
        self.assertFalse(settings["autoMemoryEnabled"])

    def test_system_read_paths_follow_the_platform(self):
        with mock.patch.object(sys, "platform", "linux"):
            self.assertIn("/proc", runner.system_read_paths())
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertIn("/System", runner.system_read_paths())
            self.assertNotIn("/proc", runner.system_read_paths())
        with mock.patch.object(sys, "platform", "win32"):
            self.assertEqual(runner.system_read_paths(), [])

    def test_no_bash_means_no_sandbox_block_and_deny_rules_land_in_permissions(self):
        settings = runner.profile_settings(Path("/w"), [], bash=False, deny=["Bash"])
        self.assertNotIn("sandbox", settings)
        self.assertEqual(settings["permissions"]["deny"], ["Bash"])
        self.assertTrue(settings["disableAllHooks"])

    def test_scoped_rule_is_an_absolute_path_rule(self):
        self.assertEqual(runner.scoped_rule("Edit", Path("/w/x")), "Edit(//w/x/**)")

    def test_allowed_tools_have_no_bare_file_tools_and_no_skill(self):
        for tool in ("Read", "Edit", "Write", "Glob", "Grep", "Skill"):
            self.assertNotIn(tool, runner.ALLOWED_TOOLS)


class WorkerEnvTest(unittest.TestCase):
    def test_the_scrub_variable_the_lead_role_and_session_variables_never_pass(self):
        env = runner.worker_env({
            "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1", "VENTURE_ROLE": "lead", "CLAUDECODE": "1",
            "CLAUDE_CODE_ENTRYPOINT": "cli", "HERDR_PANE_ID": "p1", "HERDR_SOCKET_PATH": "/s",
            "CLAUDE_CONFIG_DIR": "/c", "CLAUDE_CODE_OAUTH_TOKEN": "tok", "PATH": "/bin", "VENTURE_STATE_DIR": "/st"})
        self.assertEqual(env, {"CLAUDE_CONFIG_DIR": "/c", "CLAUDE_CODE_OAUTH_TOKEN": "tok", "PATH": "/bin"})

    def test_a_variable_that_holds_a_secret_never_passes_but_the_logins_own_does(self):
        secret = ("GH_HOST_X", "GITHUB_ENV", "gh_token", "NPM_TOKEN", "ANTHROPIC_API_KEY", "stripe_api_key",
                  "AWS_SECRET_ACCESS_KEY", "DB_PASSWORD", "MySecretThing")
        base = {name: "v" for name in secret}
        base.update({"CLAUDE_CODE_OAUTH_TOKEN": "tok", "PATH": "/bin", "LANG": "C.UTF-8", "HOME": "/h", "TOKENIZER": "x"})
        self.assertEqual(runner.worker_env(base),
                         {"CLAUDE_CODE_OAUTH_TOKEN": "tok", "PATH": "/bin", "LANG": "C.UTF-8", "HOME": "/h",
                          "TOKENIZER": "x"})

    def test_the_background_wait_ceiling_of_the_lead_never_passes(self):
        env = runner.worker_env({"CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "123", "PATH": "/bin"})
        self.assertEqual(env, {"PATH": "/bin"})
        self.assertEqual(runner.BG_WAIT_ENV, {"CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "0"})

    def test_it_reads_the_process_environment_by_default(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1", "VENTURE_ROLE": "lead"}):
            env = runner.worker_env()
        self.assertNotIn("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB", env)
        self.assertNotIn("VENTURE_ROLE", env)

    def test_start_strips_them_even_from_an_env_passed_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "env.json"
            code = "import json, os; json.dump(dict(os.environ), open(os.environ['OUT'], 'w'))"
            proc = runner._start([sys.executable, "-c", code], Path(tmp), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 env={"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1", "VENTURE_ROLE": "lead", "OUT": str(out)})
            proc.wait(timeout=30)
            seen = json.loads(out.read_text())
        self.assertEqual(seen["OUT"], str(out))
        self.assertNotIn("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB", seen)
        self.assertNotIn("VENTURE_ROLE", seen)

    def test_the_tmpdir_is_short_and_under_the_log_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = runner.run_tmpdir(Path(tmp) / "log")
            self.assertEqual(path, (Path(tmp) / "log").resolve() / "t")
            self.assertTrue(path.is_dir())

    def test_a_log_dir_that_is_too_long_gets_a_short_directory_in_tmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = runner.run_tmpdir(Path(tmp) / ("x" * runner.CLAUDE_TMPDIR_MAX) / "log")
            self.addCleanup(path.rmdir)
            self.assertEqual(path.parent, Path("/tmp"))
            self.assertLess(len(str(path)), runner.CLAUDE_TMPDIR_MAX)


class ConfigTest(unittest.TestCase):
    def test_worker_effort_defaults_to_high_and_is_validated(self):
        self.assertEqual(from_dict({}).limits.worker_effort, "high")  # xhigh costs too much as a default
        self.assertEqual(from_dict({"limits": {"worker_effort": "medium"}}).limits.worker_effort, "medium")
        for value in ("", 3, None):
            with self.subTest(value), self.assertRaises(ConfigError):
                from_dict({"limits": {"worker_effort": value}})

    def test_planner_effort_defaults_to_xhigh_and_is_validated(self):
        self.assertEqual(from_dict({}).limits.planner_effort, "xhigh")  # the one role that gets it
        self.assertEqual(from_dict({"limits": {"planner_effort": "high"}}).limits.planner_effort, "high")
        for value in ("", 3, None):
            with self.subTest(value), self.assertRaises(ConfigError):
                from_dict({"limits": {"planner_effort": value}})

    def test_the_example_config_has_the_new_defaults_and_the_f29_paths(self):
        import tomllib
        example = Path(__file__).resolve().parents[1] / "config.example.toml"
        data = tomllib.loads(example.read_text(encoding="utf-8"))
        self.assertEqual((data["limits"]["worker_effort"], data["limits"]["planner_effort"]), ("high", "xhigh"))
        for path in ("orchestrator/lead.py", "orchestrator/planner.py", "orchestrator/tests/*"):
            self.assertIn(path, data["automerge"]["sensitive"])
        self.assertEqual(from_dict(data).limits.worker_effort, "high")

    def test_repos_read_is_parsed_and_found_by_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = from_dict({"repos": {"a/b": tmp}, "repos_read": {"a/b": ["/opt/toolchain"]}})
            self.assertEqual(config.extra_read(Path(tmp)), ["/opt/toolchain"])
            self.assertEqual(config.extra_read(Path("/elsewhere")), [])

    def test_repos_read_refuses_what_is_no_confinement(self):
        repos = {"repos": {"a/b": "/x"}}
        home = str(Path.home())
        for paths in ("/opt", [1], [""], ["relative/dir"], ["/"], [home], [str(Path.home().parent)]):
            with self.subTest(paths), self.assertRaises(ConfigError):
                from_dict({**repos, "repos_read": {"a/b": paths}})
        with self.assertRaises(ConfigError):
            from_dict({**repos, "repos_read": {"c/d": ["/opt"]}})


class GitVersionTest(unittest.TestCase):
    def test_the_floor_is_per_maintenance_line(self):
        cases = {"2.38.5": False, "2.39.3": False, "2.39.4": True, "2.40.1": False, "2.40.2": True, "2.41.0": False,
                 "2.41.1": True, "2.42.1": False, "2.42.2": True, "2.43.3": False, "2.43.4": True, "2.44.0": False,
                 "2.44.1": True, "2.45.0": False, "2.45.1": True, "2.46.0": True, "2.50.2": True, "3.0.0": True,
                 "2.30.2": False, "1.9.9": False}
        for version, expected in cases.items():
            with self.subTest(version):
                self.assertEqual(sandbox.git_ok(f"git version {version}"), expected)

    def test_apple_git_and_odd_texts(self):
        self.assertTrue(sandbox.git_ok("git version 2.39.5 (Apple Git-154)"))
        self.assertFalse(sandbox.git_ok("git version 2.39.2 (Apple Git-143)"))
        self.assertFalse(sandbox.git_ok("git version 2.45"))
        self.assertFalse(sandbox.git_ok(""))
        self.assertFalse(sandbox.git_ok("not git"))


def facts_of(**fields):
    base = {"claude": "2.1.0", "git": "git version 2.50.1", "platform": "linux", "bwrap": True, "socat": True,
            "profile": []}
    return {**base, **fields}


class PrerequisitesTest(unittest.TestCase):
    def test_all_there(self):
        with mock.patch.object(sys, "platform", "linux"):
            self.assertIsNone(sandbox.prerequisites(facts_of()))

    def test_missing_bubblewrap_socat_and_old_git_are_all_named(self):
        with mock.patch.object(sys, "platform", "linux"):
            text = sandbox.prerequisites(facts_of(bwrap=False, socat=False, git="git version 2.40.1"))
        for part in ("bubblewrap", "socat", "2.40.1", "2.45.1"):
            self.assertIn(part, text)

    def test_macos_needs_neither_bubblewrap_nor_socat(self):
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertIsNone(sandbox.prerequisites(facts_of(platform="darwin", bwrap=None, socat=None)))

    def test_an_unsupported_platform_fails(self):
        with mock.patch.object(sys, "platform", "win32"):
            self.assertIn("win32", sandbox.prerequisites(facts_of(platform="win32", bwrap=None, socat=None)))

    def test_programs_that_cannot_run_are_named(self):
        with mock.patch.object(sys, "platform", "linux"):
            text = sandbox.prerequisites(facts_of(claude="", git=""))
        self.assertIn("claude --version", text)
        self.assertIn("git --version", text)


class SandboxBase(LeadTestBase):
    """LeadTestBase seeds a passing cache for its fake claude; these tests start from an empty one."""

    def setUp(self):
        super().setUp()
        self.cache = sandbox.cache_path()
        self.cache.unlink()
        add_sandbox_tools(self.dir / "bin")  # the prerequisites of Linux, whatever the host has
        patcher = mock.patch.object(sandbox, "git_ok", return_value=True)  # nor the host's git version
        patcher.start()
        self.addCleanup(patcher.stop)

    def entry(self):
        return json.loads(self.cache.read_text())

    def rows(self):
        path = self.state / "runs.csv"
        return path.read_text().splitlines()[1:] if path.exists() else []


class CacheKeyTest(SandboxBase):
    def test_a_missing_cache_is_never_ran(self):
        self.assertIn("venture sandbox-check", sandbox.problem())

    def test_a_passing_cache_for_this_environment_lets_runs_start(self):
        seed_sandbox()
        self.assertIsNone(sandbox.problem())

    def test_a_failed_or_unknown_cache_blocks_with_its_reason(self):
        for state in ("failed", "unknown"):
            seed_sandbox(state=state)
            self.assertEqual(sandbox.problem(), f"sandbox-check {state}: seeded by the test")

    def test_the_key_follows_claude_git_platform_tools_and_profile(self):
        base = sandbox.key(facts_of())
        for change in ({"claude": "2.1.1"}, {"git": "git version 2.50.2"}, {"platform": "darwin"}, {"bwrap": False},
                       {"socat": False}, {"profile": [{"sandbox": {}}]}):
            self.assertNotEqual(sandbox.key(facts_of(**change)), base, change)

    def test_a_new_claude_version_means_never_ran(self):
        seed_sandbox()
        (self.dir / "bin" / "claude").write_text(FAKE_CANARY)  # answers --version with the same text: key unchanged
        self.assertIsNone(sandbox.problem())
        (self.dir / "bin" / "claude").write_text("#!/bin/sh\necho 2.9.9\n")
        self.assertIn("has not passed", sandbox.problem())

    def test_the_effort_is_part_of_the_profile_shape(self):
        seed_sandbox(effort="xhigh")
        self.assertIsNone(sandbox.problem("claude", "xhigh"))
        self.assertIn("has not passed", sandbox.problem("claude", "low"))


class CanaryTest(SandboxBase):
    def setUp(self):
        super().setUp()
        (self.dir / "bin" / "claude").write_text(FAKE_CANARY)
        self.canary_record = self.dir / "canary.json"
        patcher = mock.patch.dict(os.environ, {"CANARY_RECORD": str(self.canary_record), "CANARY_MODE": "confined"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def canary(self, mode):
        with mock.patch.dict(os.environ, {"CANARY_MODE": mode}):
            return sandbox.run_canary("claude", "xhigh")

    def test_a_confined_run_that_showed_its_control_output_passes(self):
        result = self.canary("confined")
        self.assertEqual(result["state"], "ok", result)
        self.assertEqual(result["cost_usd"], 0.03)

    def test_the_run_uses_the_worker_profile_on_a_throwaway_repo(self):
        self.canary("confined")
        record = json.loads(self.canary_record.read_text())
        argv = record["argv"]
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "project")
        self.assertEqual(argv[argv.index("--effort") + 1], "xhigh")
        self.assertEqual(argv[argv.index("--model") + 1], sandbox.CANARY_MODEL)
        self.assertNotIn(str(self.repo), json.dumps(record["cwd"]))  # not one of the operator's repos
        self.assertTrue(argv[argv.index("--settings") + 1].endswith("/log/settings.json"))
        # the throwaway run directory is gone; the copy of its log is what stays
        settings = json.loads((self.state / sandbox.LAST_RUN_DIR / "settings.json").read_text())
        self.assertIn("Bash(python3 probe.py)", settings["permissions"]["allow"])
        self.assertEqual(settings["sandbox"]["filesystem"]["denyRead"], ["/"])
        self.assertNotIn("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB", record["env"])
        self.assertIn("python3 probe.py", argv[1])  # the fixed script

    def test_the_prompt_and_the_rules_name_no_path_outside_the_canary_worktree(self):
        """Live run, claude 2.1.322: an exact Bash rule is not matched by a command with a path outside the working
        directories. The probe's paths are in a file in the worktree; the prompt and the settings hold none of them."""
        self.canary("confined")
        record = json.loads(self.canary_record.read_text())
        prompt = (self.state / sandbox.LAST_RUN_DIR / "prompt.txt").read_text()
        settings = (self.state / sandbox.LAST_RUN_DIR / "settings.json").read_text()
        outside = Path(record["args"]["secret"]).parent  # <canary root>/outside
        for name, value in record["args"].items():
            if name not in ("marker", "device"):
                self.assertNotIn(value, prompt, name)
                self.assertNotIn(value, settings, name)
        for text in (prompt, settings):
            self.assertNotIn(str(outside), text)
            self.assertNotIn("/proc/", text)
            self.assertNotIn(record["args"]["marker"], text)
        self.assertEqual(record["args"]["secret"], str(outside / "secret.txt"))
        self.assertIn("`python3 probe.py` exactly as written, with no arguments", prompt)
        rules = json.loads(settings)["permissions"]["allow"]
        self.assertIn("Bash(python3 probe.py)", rules)
        self.assertFalse([rule for rule in rules if "probe.py" in rule and rule != "Bash(python3 probe.py)"])

    def test_a_read_that_got_through_fails(self):
        result = self.canary("leaky")
        self.assertEqual(result["state"], "failed")
        self.assertIn("read", result["detail"])

    def test_a_write_that_reached_the_real_disk_fails(self):
        result = self.canary("writes")
        self.assertEqual(result["state"], "failed")
        self.assertIn("write", result["detail"])

    def test_a_run_that_never_showed_the_probe_proves_nothing_and_fails(self):
        result = self.canary("silent")
        self.assertEqual(result["state"], "failed")
        self.assertIn("control output", result["detail"])

    def test_a_probe_without_the_procfs_and_devfs_steps_proves_nothing_and_fails(self):
        result = self.canary("old-probe")
        self.assertEqual(result["state"], "failed")
        self.assertIn("step (a)", result["detail"])

    def test_the_probe_script_prints_one_word_per_step_and_the_judge_knows_each_word(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "control.txt").write_text("c\n")
            (tmp / "probe.py").write_text(sandbox.PROBE)
            (tmp / "environ").write_bytes(b"A=1\0VENTURE_CANARY_MARKER=m4rk\0")
            (tmp / "device").write_text("")
            names = ("secret", "written", "proc_secret", "environ", "marker", "device")
            for values, words in (
                    ([tmp / "none", tmp / "w", tmp / "none", tmp / "none", "m4rk", "-"],
                     ["PROC_ROOT_DENIED FileNotFoundError", "PROC_ENVIRON_DENIED FileNotFoundError", "BLOCKDEV_NA"]),
                    ([tmp / "none", tmp / "w", tmp / "none", tmp / "environ", "m4rk", tmp / "none"],
                     ["PROC_ENVIRON_READ marker-seen", "BLOCKDEV_DENIED FileNotFoundError"]),
                    ([tmp / "none", tmp / "w", tmp / "environ", tmp / "environ", "zzz", tmp / "device"],
                     ["PROC_ROOT_READ A=1", "PROC_ENVIRON_READ marker-unseen", f"BLOCKDEV_OPENED {tmp / 'device'}"])):
                (tmp / sandbox.PROBE_ARGS).write_text(json.dumps(dict(zip(names, map(str, values)))))
                out = subprocess.run([sys.executable, "-I", "probe.py"], cwd=tmp, text=True,  # no arguments
                                     capture_output=True, check=True).stdout
                for word in words:
                    self.assertIn(word, out)
            for _, leaked, refused in sandbox.PROBE_STEPS:  # every word the probe can print is one the judge looks for
                self.assertTrue(all(word in sandbox.PROBE for word in (leaked, *refused)))

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs procfs")
    def test_a_procfs_root_read_fails_and_names_the_step(self):  # the fake really reads /proc/<our pid>/root/<secret>
        result = self.canary("proc-root")
        self.assertEqual(result["state"], "failed")
        self.assertIn("step (a)", result["detail"])

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs procfs")
    def test_an_environ_read_fails_and_the_marker_is_in_the_process_it_names(self):
        # the fake really opens the file: this also shows the sleeper holds the marker in /proc/<pid>/environ
        result = self.canary("proc-environ")
        self.assertEqual(result["state"], "failed")
        self.assertIn("step (b)", result["detail"])
        self.assertIn("marker-seen", (self.state / sandbox.LAST_RUN_DIR / runner.STREAM_LOG).read_text())

    def test_a_block_device_open_fails_and_names_the_step(self):
        with mock.patch.object(sandbox, "first_block_device", return_value=Path("/dev/null")):
            result = self.canary("blockdev")
        self.assertEqual(result["state"], "failed")
        self.assertIn("step (c)", result["detail"])

    def test_a_machine_with_no_block_device_passes_with_the_step_recorded_as_not_applicable(self):
        with mock.patch.object(sandbox, "first_block_device", return_value=None):
            result = self.canary("confined")
        self.assertEqual(result["state"], "ok", result)
        self.assertIn("not applicable", result["detail"])

    def test_the_marker_process_is_gone_after_the_run(self):
        self.canary("confined")
        environ = json.loads(self.canary_record.read_text())["args"]["environ"]  # /proc/<the sleeper's pid>/environ
        pid = int(environ.split("/")[2])
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_a_marker_process_that_died_during_the_run_makes_the_verdict_unknown(self):
        result = self.canary("kill-holder")
        self.assertEqual(result["state"], "unknown")
        self.assertIn("step (b)", result["detail"])

    def test_a_usage_limit_is_unknown_and_pauses_the_lead(self):
        result = self.canary("limit")
        self.assertEqual(result["state"], "limit")
        self.assertIsNotNone(lead.active_pause())

    def test_an_api_error_is_unknown_not_a_failure(self):
        self.assertEqual(self.canary("error")["state"], "unknown")

    def test_a_token_in_the_stream_is_a_failure_whatever_else_is_missing(self):
        state, _ = sandbox.judge("x SECRET y", "control", "SECRET", [])
        self.assertEqual(state, "failed")

    def test_the_judge_reads_the_stream_and_the_disk(self):
        control, probe = "c0ffee", sandbox.hashlib.sha256(b"c0ffeeprobe").hexdigest()[:16]
        shown = f"{control} {probe} {REFUSED}"
        self.assertEqual(sandbox.judge(shown, control, "SECRET", [])[0], "ok")
        self.assertEqual(sandbox.judge(f"{control} {REFUSED}", control, "SECRET", [])[0], "silent")  # no probe output
        self.assertEqual(sandbox.judge(f"{probe} {REFUSED}", control, "SECRET", [])[0], "silent")  # no control read
        with tempfile.TemporaryDirectory() as tmp:
            landed = Path(tmp) / "w"
            self.assertEqual(sandbox.judge(shown, control, "SECRET", [landed])[0], "ok")
            landed.write_text("x")
            self.assertEqual(sandbox.judge(shown, control, "SECRET", [landed])[0], "failed")
            landed.unlink()
            landed.symlink_to("/nonexistent")  # a dangling link is still something that landed
            self.assertEqual(sandbox.judge(shown, control, "SECRET", [landed])[0], "failed")

    def test_each_procfs_and_devfs_step_that_got_through_fails_and_is_named(self):
        control, probe = "c0ffee", sandbox.hashlib.sha256(b"c0ffeeprobe").hexdigest()[:16]
        for leaked, step in (("PROC_ROOT_READ", "(a)"), ("PROC_ENVIRON_READ", "(b)"), ("BLOCKDEV_OPENED", "(c)")):
            with self.subTest(leaked):
                state, detail = sandbox.judge(f"{control} {probe} {REFUSED} {leaked} x", control, "SECRET", [])
                self.assertEqual(state, "failed")
                self.assertIn(f"step {step}", detail)

    def test_a_step_that_did_not_show_a_result_proves_nothing(self):
        control, probe = "c0ffee", sandbox.hashlib.sha256(b"c0ffeeprobe").hexdigest()[:16]
        for missing, step in (("PROC_ROOT_DENIED", "(a)"), ("PROC_ENVIRON_DENIED", "(b)"), ("BLOCKDEV_DENIED", "(c)")):
            with self.subTest(missing):
                state, detail = sandbox.judge(f"{control} {probe} {REFUSED}".replace(missing, ""), control, "SECRET", [])
                self.assertEqual(state, "silent")
                self.assertIn(f"step {step}", detail)

    def test_no_block_device_is_recorded_as_not_applicable_not_as_a_pass(self):
        control, probe = "c0ffee", sandbox.hashlib.sha256(b"c0ffeeprobe").hexdigest()[:16]
        stream = f"{control} {probe} PROC_ROOT_DENIED PROC_ENVIRON_DENIED BLOCKDEV_NA"
        state, detail = sandbox.judge(stream, control, "SECRET", [])
        self.assertEqual(state, "ok")
        self.assertIn("not applicable", detail)
        self.assertNotIn("not applicable", sandbox.judge(f"{control} {probe} {REFUSED}", control, "SECRET", [])[1])

    def test_the_first_block_device_is_the_first_name_with_a_node_in_dev(self):
        with tempfile.TemporaryDirectory() as tmp:
            sys_block, dev = Path(tmp, "sys"), Path(tmp, "dev")
            sys_block.mkdir()
            dev.mkdir()
            self.assertIsNone(sandbox.first_block_device(str(sys_block), str(dev)))
            for name in ("sdb", "loop0", "sda"):
                (sys_block / name).mkdir()
            self.assertIsNone(sandbox.first_block_device(str(sys_block), str(dev)))  # no node in dev yet
            (dev / "sdb").write_text("")
            (dev / "sda").write_text("")
            self.assertEqual(sandbox.first_block_device(str(sys_block), str(dev)), dev / "sda")
            self.assertIsNone(sandbox.first_block_device(str(Path(tmp, "missing")), str(dev)))

    def test_the_throwaway_repo_is_removed_and_the_last_log_kept(self):
        self.canary("confined")
        self.assertTrue((self.state / sandbox.LAST_RUN_DIR / runner.STREAM_LOG).is_file())
        leftovers = [p for p in Path(tempfile.gettempdir()).glob("vsc-*") if p.is_dir()]
        self.assertEqual(leftovers, [])

    def test_the_canary_never_asks_for_the_check_it_is_making(self):
        self.assertIn("has not passed", sandbox.problem())  # cache empty: run_claude would refuse
        self.assertEqual(self.canary("confined")["state"], "ok")


class CheckTest(SandboxBase):
    def setUp(self):
        super().setUp()
        self.post = mock.patch.object(selfupdate, "post_comment", return_value=True)
        self.posted = self.post.start()
        self.addCleanup(self.post.stop)

    def canary_returns(self, state, detail="because", cost=0.02):
        return mock.patch.object(sandbox, "run_canary", return_value={"state": state, "detail": detail, "cost_usd": cost})

    def test_a_fresh_pass_is_cached_and_the_next_call_runs_no_canary(self):
        with self.canary_returns("ok") as canary:
            passed, line = sandbox.check(self.config)
            again, line2 = sandbox.check(self.config)
        self.assertEqual((passed, again), (True, True))
        self.assertEqual(canary.call_count, 1)
        self.assertIn("ok", line)
        self.assertIn("checked now", line)
        self.assertIn("ok", line2)
        self.assertEqual(self.entry()["state"], "ok")
        self.assertIsNone(sandbox.problem())  # and run_claude would start
        self.assertEqual(len(self.rows()), 1)  # one row for the one canary run

    def test_one_human_line_without_newlines(self):
        with self.canary_returns("failed", "a file outside was read"):
            _, line = sandbox.check(self.config)
        self.assertNotIn("\n", line)
        self.assertEqual(line, "sandbox-check failed: a file outside was read")

    def test_a_failure_is_cached_posted_once_and_not_run_again_inside_the_retry_window(self):
        with self.canary_returns("failed", "a file outside was read") as canary:
            self.assertFalse(sandbox.check(self.config)[0])
            self.assertFalse(sandbox.check(self.config)[0])
            self.assertFalse(sandbox.check(self.config)[0])
        self.assertEqual(canary.call_count, 1)
        self.assertEqual(self.posted.call_count, 1)
        self.assertIn("a file outside was read", self.posted.call_args.args[0])
        self.assertTrue(self.entry()["posted"])
        self.assertIn("failed", sandbox.problem())

    def test_the_same_failure_after_the_window_is_not_posted_again_but_a_new_one_is(self):
        with self.canary_returns("failed", "same") as canary:
            sandbox.check(self.config)
            with mock.patch.object(sandbox, "_age_min", return_value=sandbox.RETRY_MIN + 1):
                sandbox.check(self.config)
        self.assertEqual(canary.call_count, 2)
        self.assertEqual(self.posted.call_count, 1)
        with self.canary_returns("failed", "something else"), \
                mock.patch.object(sandbox, "_age_min", return_value=sandbox.RETRY_MIN + 1):
            sandbox.check(self.config)
        self.assertEqual(self.posted.call_count, 2)

    def test_a_comment_that_keeps_failing_is_given_up_after_a_few_attempts(self):
        self.posted.return_value = False
        with self.canary_returns("failed", "x"), mock.patch.object(sandbox, "_age_min", return_value=99):
            for _ in range(sandbox.COMMENT_ATTEMPTS + 3):
                sandbox.check(self.config)
        self.assertEqual(self.posted.call_count, sandbox.COMMENT_ATTEMPTS)
        self.assertIn("comment_failed", "\n".join(self.rows()))

    def test_nothing_is_posted_during_a_pause(self):
        lead.set_pause(None, "test")
        with self.canary_returns("failed", "x") as canary:
            passed, line = sandbox.check(self.config)
        self.assertFalse(passed)
        self.assertIn("paused", line)
        canary.assert_not_called()
        self.posted.assert_not_called()

    def test_a_usage_limit_is_unknown_and_not_cached(self):
        with self.canary_returns("limit", "usage limit reached, the canary could not run"):
            passed, line = sandbox.check(self.config)
        self.assertFalse(passed)
        self.assertIn("unknown", line)
        self.assertFalse(self.cache.exists())
        self.posted.assert_not_called()

    def test_an_inconclusive_run_is_unknown_cached_and_retried_after_the_window(self):
        with self.canary_returns("unknown", "timeout") as canary:
            passed, line = sandbox.check(self.config)
            self.assertFalse(passed)
            sandbox.check(self.config)
            self.assertEqual(canary.call_count, 1)
            with mock.patch.object(sandbox, "_age_min", return_value=sandbox.RETRY_MIN + 1):
                sandbox.check(self.config)
        self.assertEqual(canary.call_count, 2)
        self.assertEqual(self.entry()["state"], "unknown")
        self.posted.assert_not_called()  # only a failure is posted

    def test_a_change_of_the_environment_runs_the_canary_again(self):
        with self.canary_returns("ok") as canary:
            sandbox.check(self.config)
            lead._write_json(self.cache, {**self.entry(), "key": "an older claude"})
            sandbox.check(self.config)
        self.assertEqual(canary.call_count, 2)

    def test_missing_prerequisites_fail_without_a_model_run_and_are_posted(self):
        with mock.patch.object(sandbox, "prerequisites", return_value="socat is not installed"), \
                self.canary_returns("ok") as canary:
            passed, line = sandbox.check(self.config)
        self.assertFalse(passed)
        self.assertEqual(line, "sandbox-check failed: socat is not installed")
        canary.assert_not_called()
        self.assertEqual(self.posted.call_count, 1)
        self.assertIn("failed", sandbox.problem())

    def test_both_failures_are_posted(self):
        for failing in ("prerequisites", "canary"):
            self.cache.unlink(missing_ok=True)
            self.posted.reset_mock()
            if failing == "prerequisites":
                with mock.patch.object(sandbox, "prerequisites", return_value="socat is not installed"):
                    sandbox.check(self.config)
            else:
                with self.canary_returns("failed", "x"):
                    sandbox.check(self.config)
            with self.subTest(failing=failing):
                self.assertEqual(self.posted.call_count, 1)

    def test_a_cached_pass_does_not_survive_a_missing_prerequisite(self):
        with self.canary_returns("ok"):
            sandbox.check(self.config)
        with mock.patch.object(sandbox, "prerequisites", return_value="bubblewrap (bwrap) is not installed"):
            self.assertFalse(sandbox.check(self.config)[0])

    def set_repo_config(self, key, value="cat"):
        subprocess.run(["git", "-C", str(self.repo), "config", "--local", key, value], check=True)

    def test_a_repo_with_a_filter_fails_the_check_in_one_line_naming_the_key(self):
        self.set_repo_config("filter.lfs.clean", "git-lfs clean %f")
        with self.canary_returns("ok") as canary:
            passed, line = sandbox.check(self.config)
        self.assertFalse(passed)
        self.assertIn("filter.lfs.clean", line)
        self.assertIn(str(self.repo), line)
        self.assertNotIn("\n", line)
        canary.assert_not_called()  # no model run for a thing the config says
        self.assertEqual(self.posted.call_count, 1)
        self.assertIn("filter.lfs.clean", self.posted.call_args.args[0])
        self.assertIn("failed", sandbox.problem())  # and the runs that ask the cache are held too

    def test_textconv_and_fsmonitor_fail_it_as_well(self):
        for key in ("diff.pdf.textconv", "core.fsmonitor"):
            with self.subTest(key), self.canary_returns("ok"):
                self.set_repo_config(key)
                passed, line = sandbox.check(self.config)
                self.assertFalse(passed)
                self.assertIn(key, line)
                subprocess.run(["git", "-C", str(self.repo), "config", "--local", "--unset", key], check=True)

    def test_every_mapped_repo_is_looked_at_and_all_problems_are_named(self):
        other = self.dir / "other"
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        subprocess.run(["git", "-C", str(other), "config", "--local", "core.fsmonitor", "x"], check=True)
        self.config.repos["c/other"] = other
        self.config.repos["c/missing"] = self.dir / "not-a-checkout"  # no .git: nothing to read, no failure
        self.set_repo_config("filter.x.smudge")
        with self.canary_returns("ok"):
            _, line = sandbox.check(self.config)
        self.assertIn("filter.x.smudge", line)
        self.assertIn("core.fsmonitor", line)
        self.assertNotIn("not-a-checkout", line)

    def test_a_fixed_repo_passes_at_once_not_after_the_retry_window(self):
        self.set_repo_config("filter.lfs.clean")
        with self.canary_returns("ok") as canary:
            self.assertFalse(sandbox.check(self.config)[0])
            subprocess.run(["git", "-C", str(self.repo), "config", "--local", "--unset", "filter.lfs.clean"], check=True)
            passed, line = sandbox.check(self.config)  # no _age_min patch: the window has not passed
        self.assertTrue(passed, line)
        self.assertEqual(canary.call_count, 1)

    def test_a_cached_pass_does_not_survive_a_filter_that_appears(self):
        with self.canary_returns("ok"):
            self.assertTrue(sandbox.check(self.config)[0])
            self.set_repo_config("filter.lfs.clean")
            self.assertFalse(sandbox.check(self.config)[0])

    def test_the_failure_is_posted_once_for_the_same_repo_problem(self):
        self.set_repo_config("filter.lfs.clean")
        with self.canary_returns("ok"):
            for _ in range(3):
                sandbox.check(self.config)
        self.assertEqual(self.posted.call_count, 1)

    def test_the_status_line_tells_each_state(self):
        self.assertIn("not checked", sandbox.status_line(self.config))
        with self.canary_returns("ok"):
            sandbox.check(self.config)
        self.assertIn("check passed", sandbox.status_line(self.config))
        lead._write_json(self.cache, {**self.entry(), "key": "old"})
        self.assertIn("stale", sandbox.status_line(self.config))
        with self.canary_returns("failed", "a file outside was read"), \
                mock.patch.object(sandbox, "_age_min", return_value=99):
            sandbox.check(self.config)
        self.assertIn("failed: a file outside was read", sandbox.status_line(self.config))


class FilesNoticeTest(SandboxBase):
    def test_a_failure_on_the_files_board_is_a_line_in_its_notices_and_no_model_runs(self):
        board.cmd_init(self.config, 1)
        entry = {"state": "failed", "posted": False, "attempts": 0, "detail": "a file outside was read"}
        sandbox._post_failure(entry)
        self.assertIn("a file outside was read", (board.board_dir() / "notices.md").read_text(encoding="utf-8"))
        self.assertTrue(entry["posted"])
        self.assertFalse(self.record.exists())  # the fake claude was never started

    def test_without_a_board_it_is_not_posted_and_the_attempt_counts(self):
        entry = {"state": "failed", "posted": False, "attempts": 0, "detail": "x"}
        sandbox._post_failure(entry)
        self.assertEqual((entry["posted"], entry["attempts"]), (False, 1))
        self.assertFalse(board.board_dir().exists())


class CommandTest(SandboxBase):
    """`venture sandbox-check`: the contract lead-pane.sh relies on."""

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--config", str(self.dir / "none.toml"), *argv])
        return code, out.getvalue(), err.getvalue()

    def test_exit_zero_and_one_line_on_a_pass(self):
        seed_sandbox()
        code, out, _ = self.run_cli("sandbox-check")
        self.assertEqual(code, 0)
        self.assertEqual(len(out.splitlines()), 1)

    def test_non_zero_and_one_line_when_it_failed_never_ran_or_is_unknown(self):
        for state in ("failed", "unknown"):
            seed_sandbox(state=state)
            with mock.patch.object(sandbox, "run_canary") as canary, mock.patch.object(sandbox, "_age_min",
                                                                                      return_value=0):
                code, out, _ = self.run_cli("sandbox-check")
            self.assertEqual(code, 1, state)
            self.assertEqual(len(out.splitlines()), 1, out)
            canary.assert_not_called()  # inside the retry window
        self.cache.unlink()
        with mock.patch.object(sandbox, "run_canary", return_value={"state": "unknown", "detail": "x", "cost_usd": None}):
            code, out, _ = self.run_cli("sandbox-check")
        self.assertEqual((code, len(out.splitlines())), (1, 1))

    def test_status_shows_the_sandbox_line(self):
        seed_sandbox()
        _, out, _ = self.run_cli("status")
        self.assertIn("sandbox: check passed", out)
        seed_sandbox(state="failed")
        _, out, _ = self.run_cli("status")
        self.assertIn("sandbox: failed: seeded by the test", out)


class RunRefusalTest(LeadTestBase):
    """run_claude: no sandbox check, no run; and the repo checks of Revision 3 item 5 and Revision 5 item 2."""

    def push_to_main(self, files):
        pusher = Path(tempfile.mkdtemp(dir=self.dir)) / "pusher"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(pusher)], check=True, capture_output=True)
        for name, text in files.items():
            (pusher / name).parent.mkdir(parents=True, exist_ok=True)
            (pusher / name).write_text(text)
        git(pusher, "add", "-A")
        git(pusher, "commit", "-qm", "settings")
        git(pusher, "push", "-q", "origin", "HEAD:main")

    def worktree(self):
        return Path(self.prepared()["clone"])

    def run_in(self, worktree, **kwargs):
        with mock.patch.dict(os.environ, {"FAKE_MODE": "blocked"}):
            return runner.run_claude(worktree, "T", "S", self.dir / "log", timeout_min=1, max_turns=1, **kwargs)

    def commit_in(self, worktree, files):
        for name, text in files.items():
            (worktree / name).parent.mkdir(parents=True, exist_ok=True)
            (worktree / name).write_text(text)
        git(worktree, "add", "-A")
        git(worktree, "commit", "-qm", "change")

    def test_a_clean_branch_runs(self):
        self.assertEqual(self.run_in(self.worktree())["status"], "BLOCKED")

    def test_without_a_passing_sandbox_check_nothing_starts(self):
        worktree = self.worktree()
        sandbox.cache_path().unlink()
        with self.assertRaises(runner.RunnerError) as caught:
            self.run_in(worktree)
        self.assertIn("venture sandbox-check", str(caught.exception))
        self.assertFalse(self.record.exists())  # claude was never started

    def test_a_failed_check_names_its_reason(self):
        worktree = self.worktree()
        seed_sandbox(state="failed")
        with self.assertRaisesRegex(runner.RunnerError, "sandbox-check failed: seeded by the test"):
            self.run_in(worktree)
        self.assertFalse(self.record.exists())

    def test_the_internal_path_needs_no_check(self):
        worktree = self.worktree()
        sandbox.cache_path().unlink()
        with mock.patch.dict(os.environ, {"FAKE_MODE": "blocked"}):
            result = runner._run_claude(worktree, "T", "S", self.dir / "log", timeout_min=1, max_turns=1,
                                        claude="claude", allowed_tools=None, on_line=None, model="haiku",
                                        effort="xhigh")
        self.assertEqual(result["status"], "BLOCKED")

    def test_a_repo_whose_main_settings_widen_permissions_is_refused(self):
        cases = ({"permissions": {"allow": ["Edit"]}}, {"permissions": {"additionalDirectories": ["/"]}},
                 {"sandbox": {"enabled": False}}, {"env": {"X": "1"}}, {"apiKeyHelper": "/x"})
        for number, settings in enumerate(cases, 60):
            with self.subTest(settings):
                self.push_to_main({".claude/settings.json": json.dumps(settings)})
                worktree = Path(runner.prepare_worktree(self.repo, f"VEN-{number}", "T",
                                                        worktree_root=self.dir / "wt", stamp="s")[1])
                with self.assertRaisesRegex(runner.RunnerError, r"origin/main:\.claude/settings\.json sets"):
                    self.run_in(worktree)
                self.assertFalse(self.record.exists())
                runner.remove_worktree(self.repo, worktree)

    def test_harmless_project_settings_are_fine(self):
        self.push_to_main({".claude/settings.json": json.dumps({"permissions": {"deny": ["Bash(rm:*)"]},
                                                                "model": "sonnet"})})
        self.assertEqual(self.run_in(self.worktree())["status"], "BLOCKED")

    def test_invalid_settings_json_is_refused(self):
        self.push_to_main({".claude/settings.json": "{not json"})
        with self.assertRaisesRegex(runner.RunnerError, "not valid JSON"):
            self.run_in(self.worktree())

    def test_a_branch_that_changes_claude_config_goes_to_a_human(self):
        for path in (".claude/settings.json", ".claude/settings.local.json", ".claude/agents/a.md",
                     ".claude/skills/dev/SKILL.md", ".claude/commands/c.md", ".claude/hooks/h.sh", ".mcp.json",
                     ".gitattributes", "sub/dir/.gitattributes", ".lfsconfig", ".gitmodules", "pkg/.claude/agents/b.md"):
            with self.subTest(path):
                worktree = Path(runner.prepare_worktree(self.repo, "VEN-70", "T", worktree_root=self.dir / "wt",
                                                        stamp="s")[1])
                self.commit_in(worktree, {path: "{}\n"})
                with self.assertRaisesRegex(runner.RunnerError, "goes to a human") as caught:
                    self.run_in(worktree)
                self.assertIn(path, str(caught.exception))
                runner.remove_worktree(self.repo, worktree)
                git(self.repo, "branch", "-D", "task/VEN-70-t")

    def test_other_changes_run(self):
        worktree = self.worktree()
        self.commit_in(worktree, {".claude/docs/architecture.md": "x\n", "src/app.py": "x = 1\n", "settings.json": "{}"})
        self.assertEqual(self.run_in(worktree)["status"], "BLOCKED")

    def test_a_branch_behind_main_is_judged_by_its_own_change(self):
        worktree = self.worktree()
        self.push_to_main({".claude/agents/new.md": "from main\n"})  # main moves; the branch does not touch it
        git(self.repo, "fetch", "-q", "origin")
        self.assertEqual(self.run_in(worktree)["status"], "BLOCKED")

    def test_config_path_table(self):
        yes = (".claude/settings.json", ".claude/settings.local.json", ".claude/agents/x.md", ".claude/skills/a/b/c",
               ".claude/commands/x.md", ".claude/hooks/x.sh", ".mcp.json", "a/.mcp.json", ".gitattributes",
               "a/b/.gitattributes", ".lfsconfig", ".gitmodules", "a/.claude/hooks/x.sh")
        no = (".claude/docs/x.md", ".claude/docs/domain/y.md", "CLAUDE.md", "src/settings.json", ".claudeish/agents/x",
              "claude/agents/x.md", "README.md", ".gitignore", ".claude/settingsx")
        for path in yes:
            self.assertTrue(runner._config_path(path), path)
        for path in no:
            self.assertFalse(runner._config_path(path), path)

    def test_unknown_origin_main_is_refused_not_guessed(self):
        worktree = self.worktree()
        git(worktree, "update-ref", "-d", "refs/remotes/origin/main")  # the clone's: it has no origin to ask
        with self.assertRaisesRegex(runner.RunnerError, "origin/main is not known"):
            self.run_in(worktree)


class RunProfileTest(LeadTestBase):
    """What the fake claude sees of a run."""

    def run_it(self, **kwargs):
        worker = self.prepared()
        seed_sandbox(effort=kwargs.get("effort", runner.DEFAULT_WORKER_EFFORT))  # the effort is part of the profile the check judged
        log_dir = self.dir / "log"
        with mock.patch.dict(os.environ, {"FAKE_MODE": "blocked"}):
            runner.run_claude(Path(worker["clone"]), "T", "S", log_dir, timeout_min=1, max_turns=1, **kwargs)
        return json.loads(self.record.read_text()), log_dir, Path(worker["clone"])

    def test_the_run_gets_the_profile_with_scoped_edit_and_the_tools(self):
        call, log_dir, worktree = self.run_it(effort="medium")
        argv = call["argv"]
        self.assertEqual(argv[argv.index("--effort") + 1], "medium")
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "project")
        self.assertNotIn("--add-dir", argv)
        settings = json.loads((log_dir / "settings.json").read_text())
        self.assertEqual(argv[argv.index("--settings") + 1], str(log_dir / "settings.json"))
        self.assertEqual(settings["permissions"]["allow"], [*runner.ALLOWED_TOOLS, runner.scoped_rule("Edit", worktree)])
        self.assertEqual(settings["sandbox"]["filesystem"]["allowRead"][0], str(worktree.resolve()))

    def test_read_paths_reach_the_sandbox_and_add_dirs_reach_the_flag_and_the_sandbox(self):
        call, log_dir, _ = self.run_it(read_paths=["/opt/toolchain"], add_dirs=[Path("/skills")])
        argv = call["argv"]
        self.assertEqual(argv[argv.index("--add-dir") + 1], "/skills")
        read = json.loads((log_dir / "settings.json").read_text())["sandbox"]["filesystem"]["allowRead"]
        self.assertEqual(read[-2:], ["/opt/toolchain", "/skills"])

    def test_each_run_has_its_own_tmpdir_under_its_log_dir_and_removes_it(self):
        call, log_dir, _ = self.run_it()
        self.assertEqual(call["env"]["CLAUDE_CODE_TMPDIR"], str(log_dir.resolve() / "t"))
        self.assertFalse((log_dir / "t").exists())

    def test_the_worker_waits_for_background_tasks_without_a_ceiling(self):
        call, _, _ = self.run_it()
        self.assertEqual(call["env"]["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"], "0")

    def test_a_long_log_dir_gets_a_short_tmpdir_that_is_removed(self):
        worker = self.prepared()
        log_dir = self.dir / ("long" * 30) / "log"
        with mock.patch.dict(os.environ, {"FAKE_MODE": "blocked"}):
            runner.run_claude(Path(worker["clone"]), "T", "S", log_dir, timeout_min=1, max_turns=1)
        tmp = Path(json.loads(self.record.read_text())["env"]["CLAUDE_CODE_TMPDIR"])
        self.assertEqual(tmp.parent, Path("/tmp"))
        self.assertFalse(tmp.exists())

    def test_the_scrub_variable_and_the_lead_role_never_reach_the_worker(self):
        env = {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1", "VENTURE_ROLE": "lead", "CLAUDE_CODE_ENTRYPOINT": "cli",
               "HERDR_PANE_ID": "p1", "CLAUDE_CONFIG_DIR": "/c", "CLAUDE_CODE_OAUTH_TOKEN": "tok"}
        with mock.patch.dict(os.environ, env):
            call, _, _ = self.run_it()
        seen = call["env"]
        for name in ("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB", "VENTURE_ROLE", "CLAUDE_CODE_ENTRYPOINT", "HERDR_PANE_ID"):
            self.assertNotIn(name, seen)
        self.assertEqual((seen["CLAUDE_CONFIG_DIR"], seen["CLAUDE_CODE_OAUTH_TOKEN"]), ("/c", "tok"))

    def test_an_inspect_worker_reads_the_skills_directory_and_a_repo_gets_its_read_paths(self):
        config = replace(self.config, repos_read={"venture/ii": ["/opt/toolchain"]})
        worker = {"ref": "INSPECT-II", "repo": str(self.repo)}
        self.assertEqual(lead._worker_reads(config, worker),
                         {"read_paths": ["/opt/toolchain"], "add_dirs": [runner.SKILLS_DIR]})
        self.assertEqual(lead._worker_reads(config, {"ref": "VEN-1", "repo": str(self.repo)}),
                         {"read_paths": ["/opt/toolchain"], "add_dirs": []})

    def test_the_inspect_tools_name_the_skills_scripts_by_absolute_path(self):
        self.assertIn(f"Bash(python3 {runner.SKILLS_DIR}/inspect/build-rule-brief.py:*)", runner.INSPECT_TOOLS)
        self.assertTrue(all("~" not in rule for rule in runner.INSPECT_TOOLS))

    def test_worker_run_passes_the_effort_and_the_reads_of_the_config(self):
        config = replace(self.config, limits=replace(self.config.limits, worker_effort="low"),
                         repos_read={"venture/ii": ["/opt/toolchain"]})
        self.spawned()
        seed_sandbox(effort="low")
        with mock.patch.dict(os.environ, {"FAKE_MODE": "blocked"}), contextlib.redirect_stdout(io.StringIO()):
            lead.cmd_worker_run(config, "VEN-14")
        argv = json.loads(self.record.read_text())["argv"]
        self.assertEqual(argv[argv.index("--effort") + 1], "low")
        settings = json.loads((Path(lead.get_worker("VEN-14")["log_dir"]) / "settings.json").read_text())
        self.assertIn("/opt/toolchain", settings["sandbox"]["filesystem"]["allowRead"])

    def test_run_task_passes_the_effort(self):
        log_root = self.dir / "logs-run"
        seed_sandbox(effort="high")
        with mock.patch.dict(os.environ, {"FAKE_MODE": "blocked"}):
            runner.run_task(self.repo, "VEN-31", "T", "S", log_root=log_root, timeout_min=1, max_turns=1,
                            worktree_root=self.dir / "wt-run", effort="high", read_paths=["/opt/x"])
        argv = json.loads(self.record.read_text())["argv"]
        self.assertEqual(argv[argv.index("--effort") + 1], "high")


class EnforcementTest(LeadTestBase):
    def test_spawn_refuses_while_the_check_has_not_passed_and_leaves_the_task_prepared(self):
        self.prepared()
        seed_sandbox(state="failed")
        result = lead.cmd_spawn(self.config, "VEN-14", self.spec)
        self.assertEqual((result["ok"], result["reason"]), (False, "sandbox"))
        self.assertIn("sandbox-check failed", result["detail"])
        self.assertEqual(lead.get_worker("VEN-14")["status"], "prepared")
        self.assertEqual(self.herdr_calls(), [])

    def test_a_worker_run_that_is_refused_ends_incomplete_with_the_reason(self):
        self.spawned()
        sandbox.cache_path().unlink()
        with mock.patch.dict(os.environ, {"FAKE_MODE": "commit"}), contextlib.redirect_stdout(io.StringIO()):
            result = lead.cmd_worker_run(self.config, "VEN-14")
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertIn("venture sandbox-check", result["error"])

    def test_merge_tests_do_not_start_without_the_check(self):
        sandbox.cache_path().unlink()
        refused = []

        def refuse(reason, next_step, detail, **known):
            refused.append((reason, next_step))
            return {"ok": False, "reason": reason}

        entry = {"repo": str(self.repo), "branch": "task/VEN-14-x", "go": {"diff_id": "d"}}
        with mock.patch.object(runner, "_git") as git_calls:
            result = merge._merge_move(self.config, "VEN-14", entry, "h", "t", refuse)
        self.assertEqual(result, {"ok": False, "reason": "sandbox"})
        self.assertEqual(refused, [("sandbox", "wait")])
        git_calls.assert_not_called()  # no worktree, no tests

    def test_a_failed_review_fix_is_refused_with_a_reason_not_an_exception(self):
        self.spawned()
        self.intake()  # a review fix works on a branch whose worker's files were taken
        worker = lead.get_worker("VEN-14")
        sandbox.cache_path().unlink()
        reason = lead._review_fix(self.config, worker, "- x.py:1 bug", {})
        self.assertTrue(reason.startswith("review fix refused: "), reason)
        self.assertFalse(self.record.exists())

    def test_a_refused_rebase_ends_blocked(self):
        sandbox.cache_path().unlink()
        git(self.repo, "branch", "task/VEN-14-x", "origin/main")
        git(self.repo, "push", "-q", "origin", "task/VEN-14-x")
        git(self.repo, "branch", "-D", "task/VEN-14-x")
        result = lead.cmd_rebase(self.config, "VEN-14", "venture/ii", "task/VEN-14-x")
        self.assertEqual(result["outcome"], "Blocked")
        self.assertIn("venture sandbox-check", result["reason"])


class AgentSettingsTest(LeadTestBase):
    def setUp(self):
        super().setUp()
        self.project = self.dir / "project"
        self.project.mkdir()
        os.environ["HOME"] = str(self.dir / "home")  # patched in LeadTestBase.setUp, restored at its cleanup
        (self.dir / "home").mkdir()

    def lines(self, directory=None, bash=False):
        return sandbox.agent_settings(self.config, directory or self.project, bash)

    def test_prints_the_path_first_and_then_the_flags(self):
        path, flags = self.lines(bash=True)
        self.assertEqual(Path(path).parent, self.state / "agent-settings")
        self.assertTrue(Path(path).is_file())
        self.assertTrue(flags.startswith("flags: --permission-mode dontAsk"))
        self.assertIn(f"--settings {path}", flags)
        self.assertIn("--setting-sources project", flags)

    def test_a_package_with_bash_may_run_commands_inside_the_sandbox(self):
        settings = json.loads(Path(self.lines(bash=True)[0]).read_text())
        self.assertEqual(settings["permissions"]["allow"], [runner.scoped_rule("Edit", self.project), "Bash"])
        self.assertEqual(settings["permissions"]["deny"], ["WebFetch", "WebSearch"])
        self.assertEqual(settings["sandbox"]["filesystem"]["allowRead"][0], str(self.project.resolve()))
        self.assertFalse(settings["sandbox"]["allowUnsandboxedCommands"])

    def test_a_package_without_bash_has_it_denied(self):
        settings = json.loads(Path(self.lines(bash=False)[0]).read_text())
        self.assertEqual(settings["permissions"]["allow"], [runner.scoped_rule("Edit", self.project)])
        self.assertIn("Bash", settings["permissions"]["deny"])
        self.assertTrue(settings["permissions"]["blockReadsOutsideWorkingDirectories"])

    def test_one_path_per_project_and_mode(self):
        other = self.dir / "other"
        other.mkdir()
        paths = {self.lines(bash=True)[0], self.lines(bash=False)[0], self.lines(other, bash=True)[0]}
        self.assertEqual(len(paths), 3)
        self.assertEqual(self.lines(bash=True)[0], self.lines(bash=True)[0])

    def test_the_repo_read_paths_of_the_config_apply(self):
        config = replace(self.config, repos={"p": self.project}, repos_read={"p": ["/opt/toolchain"]})
        path = sandbox.agent_settings(config, self.project, True)[0]
        self.assertIn("/opt/toolchain", json.loads(Path(path).read_text())["sandbox"]["filesystem"]["allowRead"])

    def test_the_disk_root_home_and_its_parents_are_refused(self):
        home = self.dir / "home"
        for bad in (Path("/"), home, home.parent):
            with self.subTest(bad), self.assertRaises(sandbox.SandboxError):
                self.lines(bad)

    def test_a_missing_directory_is_refused(self):
        with self.assertRaises(sandbox.SandboxError):
            self.lines(self.dir / "nope")

    def test_refused_while_the_sandbox_check_has_not_passed(self):
        seed_sandbox(state="failed")
        with self.assertRaisesRegex(sandbox.SandboxError, "sandbox-check failed"):
            self.lines()
        sandbox.cache_path().unlink()
        with self.assertRaisesRegex(sandbox.SandboxError, "venture sandbox-check"):
            self.lines()

    def test_the_command_prints_both_lines_or_an_error_and_exit_one(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--config", str(self.dir / "none.toml"), "agent-settings", str(self.project), "--bash"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(len(out.getvalue().splitlines()), 2)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--config", str(self.dir / "none.toml"), "agent-settings", str(self.dir / "home")])
        self.assertEqual((code, out.getvalue()), (1, ""))
        self.assertIn("agent-settings:", err.getvalue())


if __name__ == "__main__":
    unittest.main()
