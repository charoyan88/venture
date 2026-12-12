import fcntl
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UP = ROOT / "orchestrator" / "herdr-up.sh"

# Fake herdr: the server's state is a JSON file; every call but the liveness probes is logged.
FAKE_HERDR = r'''#!/usr/bin/env python3
import json, os, sys
path = os.environ["FAKE_HERDR_STATE"]
args = sys.argv[1:]
world = json.load(open(path))

def save():
    json.dump(world, open(path, "w"))

if args == ["server"]:
    world["calls"].append(args)
    world["up"] = not world.get("server_broken")
    world["server_env"] = {k: v for k, v in os.environ.items()
                           if k in ("VENTURE_INSTANCE", "VENTURE_STATE_DIR", "VENTURE_CONFIG", "VENTURE_SHARED_DIR")}
    save()
    sys.exit(0)
if not world["up"] and world.get("up_on_probe"):  # another instance's run starts the server meanwhile
    world["probes"] = world.get("probes", 0) + 1
    if world["probes"] >= world["up_on_probe"]:
        world["up"] = True
    save()
if not world["up"]:
    print('{"error": {"code": "no_server"}}', file=sys.stderr)
    sys.exit(1)
if args[:2] == ["workspace", "list"]:
    world["list_calls"] = world.get("list_calls", 0) + 1
    save()
    if world["list_calls"] >= world.get("workspace_list_broken_from", 10 ** 9):  # the first call is the liveness probe
        print('{"error": {"code": "boom"}}', file=sys.stderr)
        sys.exit(1)
    print(world["workspace_list_text"] if "workspace_list_text" in world
          else json.dumps({"result": {"workspaces": world["workspaces"]}}))
    sys.exit(0)
world["calls"].append(args)
if args[:2] == ["workspace", "create"] and world.get("workspace_create_broken"):
    save()
    print('{"error": {"code": "boom"}}', file=sys.stderr)
    sys.exit(1)
elif args[:2] == ["workspace", "create"]:
    label = args[args.index("--label") + 1]
    world["workspaces"].append({"workspace_id": "w9", "label": label})
    world["panes"] = [{"pane_id": "w9:p1", "workspace_id": "w9"}]
    print(json.dumps({"result": {"workspace": {"workspace_id": "w9"}, "root_pane": {"pane_id": "w9:p1"}}}))
elif args[:2] == ["pane", "list"] and world.get("pane_list_broken"):
    save()
    print('{"error": {"code": "boom"}}', file=sys.stderr)
    sys.exit(1)
elif args[:2] == ["pane", "list"]:
    print(world["pane_list_text"] if "pane_list_text" in world else json.dumps({"result": {"panes": world["panes"]}}))
elif args[:2] == ["tab", "list"]:
    if world.get("tab_list_broken"):
        save()
        print('{"error": {"code": "boom"}}', file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"result": {"tabs": world.get("tabs", [])}}))
elif args[:2] == ["tab", "create"] and world.get("tab_create_broken"):
    save()
    print('{"error": {"code": "boom"}}', file=sys.stderr)
    sys.exit(1)
elif args[:2] == ["tab", "create"]:
    # the new tab is listed from now on, as the live herdr does; its pane has no label until `pane rename`
    n = 2 + sum(1 for c in world["calls"] if c[:2] == ["tab", "create"]) - 1
    ws = args[args.index("--workspace") + 1]
    pane = {"pane_id": f"w9:p{n}", "tab_id": f"w9:t{n}", "workspace_id": ws}
    world["panes"].append(pane)
    world.setdefault("tabs", []).append({"tab_id": f"w9:t{n}", "workspace_id": ws, "agent_status": "idle",
                                         "label": args[args.index("--label") + 1]})
    print(world["tab_create_text"] if "tab_create_text" in world
          else json.dumps({"result": {"tab": {"tab_id": pane["tab_id"]}, "root_pane": pane}}))
elif args[:2] == ["pane", "run"] and world.get("pane_run_broken"):
    save()
    print('{"error": {"code": "boom"}}', file=sys.stderr)
    sys.exit(1)
elif args[:2] == ["pane", "rename"] and world.get("pane_rename_broken"):
    save()
    print('{"error": {"code": "boom"}}', file=sys.stderr)
    sys.exit(1)
elif args[:2] == ["pane", "rename"]:
    for p in world["panes"]:
        if p["pane_id"] == args[2]:
            p["label"] = None if args[3] == "--clear" else args[3]
    print("{}")
elif args[:2] == ["tab", "close"] and world.get("tab_close_broken"):
    save()
    print('{"error": {"code": "boom"}}', file=sys.stderr)
    sys.exit(1)
elif args[:2] == ["tab", "close"]:
    world["tabs"] = [t for t in world.get("tabs", []) if t["tab_id"] != args[2]]
    world["panes"] = [p for p in world["panes"] if p.get("tab_id") != args[2]]
    print("{}")
else:
    print("{}")
save()
'''


class HerdrUpBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.state = self.dir / "state"
        self.state.mkdir()
        self.world = self.dir / "herdr.json"
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        (bin_dir / "herdr").write_text(FAKE_HERDR)
        (bin_dir / "herdr").chmod(0o755)
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(self.dir),
                    "VENTURE_STATE_DIR": str(self.state), "VENTURE_HERDR_WAIT": "2",
                    "FAKE_HERDR_STATE": str(self.world)}
        for name in ("VENTURE_INSTANCE", "VENTURE_CONFIG", "VENTURE_SHARED_DIR"):  # an operator's own: the default
            self.env.pop(name, None)  # instance is under test

    def set_world(self, up=True, workspaces=(), panes=(), **extra):
        for pane in panes:  # the live herdr names the workspace of every pane
            pane.setdefault("workspace_id", pane["pane_id"].split(":")[0])
        self.world.write_text(json.dumps({"up": up, "workspaces": list(workspaces), "panes": list(panes),
                                          "calls": [], **extra}))

    def up(self):
        return subprocess.run(["bash", str(UP)], env=self.env, capture_output=True, text=True, timeout=30)

    def calls(self, *prefix):
        calls = json.loads(self.world.read_text())["calls"]
        return [c for c in calls if c[:len(prefix)] == list(prefix)]

    def venture(self):
        return {"workspace_id": "w3", "label": "venture"}


class HerdrUpTest(HerdrUpBase):
    def test_cold_start_brings_up_everything(self):
        self.set_world(up=False)
        proc = self.up()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.calls("server"), [["server"]])
        create = self.calls("workspace", "create")[0]
        self.assertEqual(create[create.index("--label") + 1], "venture")
        self.assertEqual(self.calls("pane", "rename"), [["pane", "rename", "w9:p1", "lead"]])
        run = self.calls("pane", "run")[0]
        self.assertEqual(run[2], "w9:p1")
        self.assertTrue(run[3].endswith("orchestrator/lead-pane.sh"))

    def test_running_lead_means_nothing_to_do(self):
        self.set_world(workspaces=[self.venture()], panes=[{"pane_id": "w3:p1", "label": "lead"}])
        with open(self.state / "lead.lock", "wb") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            first, second = self.up(), self.up()
        self.assertEqual((first.returncode, second.returncode), (0, 0), first.stderr)
        self.assertIn("already running", second.stdout)
        # only reads (the stale-tab sweep): no pane is started, renamed or closed
        self.assertEqual({tuple(c[:2]) for c in self.calls()}, {("pane", "list"), ("tab", "list")})

    def test_a_failing_flock_on_lead_lock_is_not_taken_for_a_running_lead(self):
        """VEN-88 (M2): only exit 75 of `flock -n -E 75` is "another wrapper holds lead.lock". A flock that is broken
        or missing (any other exit) fails the run loudly instead of "lead is already running" and exit 0."""
        real = shutil.which("flock")
        fake = self.dir / "bin" / "flock"
        fake.write_text(f'#!/bin/sh\ncase "$*" in *lead.lock*) exit 1;; esac\nexec {shlex.quote(real)} "$@"\n')
        fake.chmod(0o755)
        self.set_world(workspaces=[self.venture()], panes=[{"pane_id": "w3:p1", "label": "lead"}])
        proc = self.up()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("flock failed (exit 1", proc.stderr)
        self.assertNotIn("already running", proc.stdout)
        self.assertEqual(self.calls("pane", "run"), [])  # and no start was attempted either

    def test_a_missing_flock_on_herdr_up_lock_fails_the_run_instead_of_stepping_aside(self):
        """VEN-95: only exit 75 of `flock -n -E 75` on herdr-up.lock is "another run is in progress". With no flock
        (exit 127) the run used to say that, exit 0 and do nothing every five minutes; now it fails loudly."""
        fake = self.dir / "bin" / "flock"
        fake.write_text('#!/bin/sh\nexit 127\n')  # what a shell's exit is for a command that is not there
        fake.chmod(0o755)
        self.set_world(up=False)
        proc = self.up()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("flock failed (exit 127; is flock installed?)", proc.stderr)
        self.assertIn("herdr-up.lock", proc.stderr)
        self.assertNotIn("in progress", proc.stdout)
        self.assertEqual(json.loads(self.world.read_text())["calls"], [])  # herdr was asked for nothing
        self.assertFalse(json.loads(self.world.read_text())["up"])  # not even the server was started

    def test_a_flock_that_fails_on_herdr_up_lock_for_another_reason_is_not_a_busy_lock_either(self):
        real = shutil.which("flock")
        fake = self.dir / "bin" / "flock"
        fake.write_text(f'#!/bin/sh\ncase "$*" in "-n -E 75 9") exit 1;; esac\nexec {shlex.quote(real)} "$@"\n')
        fake.chmod(0o755)
        self.set_world(up=False)
        proc = self.up()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("flock failed (exit 1; is flock installed?)", proc.stderr)
        self.assertEqual(json.loads(self.world.read_text())["calls"], [])

    def test_restored_workspace_reuses_first_pane(self):
        panes = [{"pane_id": "w3:p1"}, {"pane_id": "w3:p6"}]
        self.set_world(workspaces=[{"workspace_id": "w1", "label": "ii"}, self.venture()], panes=panes)
        self.assertEqual(self.up().returncode, 0)
        self.assertEqual(self.calls("workspace", "create"), [])
        self.assertEqual(self.calls("server"), [])
        self.assertEqual(self.calls("pane", "list"), [["pane", "list", "--workspace", "w3"]])
        self.assertEqual(self.calls("pane", "run")[0][2], "w3:p1")

    def test_labelled_pane_wins_over_first(self):
        panes = [{"pane_id": "w3:p1", "label": "misc"}, {"pane_id": "w3:p2", "label": "lead"}]
        self.set_world(workspaces=[self.venture()], panes=panes)
        self.assertEqual(self.up().returncode, 0)
        self.assertEqual(self.calls("pane", "run")[0][2], "w3:p2")

    def test_resumed_agent_is_never_typed_into(self):
        panes = [{"pane_id": "w3:p1", "label": "lead", "agent": "claude"}]
        self.set_world(workspaces=[self.venture()], panes=panes)
        self.assertEqual(self.up().returncode, 0)
        self.assertEqual(self.calls("pane", "rename"), [["pane", "rename", "w9:p2", "lead"]])
        self.assertEqual([c[2] for c in self.calls("pane", "run")], ["w9:p2"])

    def test_stop_keeps_herdr_but_not_the_lead(self):
        self.set_world(up=False)
        (self.state / "STOP").touch()
        proc = self.up()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.calls("server"), [["server"]])
        self.assertEqual(self.calls("pane", "run"), [])
        self.assertIn("lead stays down", proc.stdout)

    def test_server_that_never_answers_fails(self):
        self.set_world(up=False, server_broken=True)
        proc = self.up()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("did not answer", proc.stderr)

    def test_concurrent_run_steps_aside(self):
        self.set_world()
        with open(self.state / "herdr-up.lock", "wb") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            proc = self.up()
        self.assertEqual(proc.returncode, 0)
        self.assertIn("in progress", proc.stdout)
        self.assertEqual(json.loads(self.world.read_text())["calls"], [])

    def test_a_busy_herdr_up_lock_is_exit_zero_with_the_message_and_no_error(self):
        """VEN-95: the busy lock (exit 75) is still the quiet "another run" of before, next to the loud failure."""
        self.set_world()
        with open(self.state / "herdr-up.lock", "wb") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            proc = self.up()
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "herdr-up: another run is in progress\n", ""))
        self.assertEqual(json.loads(self.world.read_text())["calls"], [])


class InstanceUpTest(HerdrUpBase):
    """ORC-35: `herdr-up.sh <instance>`."""

    def instance_env(self, **extra):
        """No state-dir override: the instance's own default state dir, under the temp HOME."""
        env = {k: v for k, v in self.env.items() if k != "VENTURE_STATE_DIR"}
        return {**env, **extra}

    def up_as(self, *args, env=None):
        return subprocess.run(["bash", str(UP), *args], env=env or self.instance_env(), capture_output=True,
                              text=True, timeout=30)

    def state_of(self, name):
        return self.dir / ".local" / "state" / f"venture-{name}"

    def app(self, **fields):
        return {"workspace_id": "w3", "label": "venture_app", **fields}

    def test_cold_start_of_an_instance_uses_its_names(self):
        self.set_world(up=False)
        proc = self.up_as("app")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        create = self.calls("workspace", "create")[0]
        self.assertEqual(create[create.index("--label") + 1], "venture_app")
        self.assertEqual(self.calls("pane", "rename"), [["pane", "rename", "w9:p1", "lead_app"]])
        self.assertEqual(self.calls("tab", "create"), [])  # the workspace's first pane is the lead's

    def test_the_pane_command_carries_the_four_instance_variables(self):
        self.set_world(up=False)
        self.assertEqual(self.up_as("app").returncode, 0)
        run = self.calls("pane", "run")[0]
        state, shared = self.state_of("app"), self.dir / ".local" / "state" / "venture-shared"
        config = self.dir / ".config" / "venture" / "app.toml"
        self.assertEqual(run[2], "w9:p1")
        # `env` first (VEN-59): the pane's shell may not be a POSIX one, and `VAR=x cmd` is not valid there (fish)
        self.assertEqual(run[3], f"env VENTURE_INSTANCE=app VENTURE_STATE_DIR={state} VENTURE_CONFIG={config} "
                                 f"VENTURE_SHARED_DIR={shared} bash {ROOT / 'orchestrator' / 'lead-pane.sh'}")

    def test_the_variables_are_quoted_for_the_pane_shell(self):
        self.set_world(up=False)
        spaced = self.dir / "my state"
        env = self.instance_env(VENTURE_STATE_DIR=str(spaced))
        self.assertEqual(self.up_as("app", env=env).returncode, 0)
        run = self.calls("pane", "run")[0][3]
        self.assertIn(f"VENTURE_STATE_DIR={str(spaced).replace(' ', chr(92) + ' ')} ", run)
        # the pane's shell reads the assignments as one word each, spaces and all
        self.assertTrue(run.startswith("env VENTURE_INSTANCE="), run)
        shown = subprocess.run(["bash", "-c", "export " + run.removeprefix("env ").rsplit(" bash ", 1)[0]
                                + '; printf %s "$VENTURE_STATE_DIR"'], capture_output=True, text=True).stdout
        self.assertEqual(shown, str(spaced))

    def test_the_instance_may_come_from_the_environment_too(self):
        self.set_world(up=False)
        proc = self.up_as(env=self.instance_env(VENTURE_INSTANCE="app"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.calls("workspace", "create")[0][-3:-1], ["--label", "venture_app"])
        self.assertTrue(self.calls("pane", "run")[0][3].startswith("env VENTURE_INSTANCE=app "))

    def test_the_argument_beats_the_environment(self):
        self.set_world(up=False)
        self.assertEqual(self.up_as("app", env=self.instance_env(VENTURE_INSTANCE="other")).returncode, 0)
        self.assertTrue(self.calls("pane", "run")[0][3].startswith("env VENTURE_INSTANCE=app "))

    def test_a_pane_labelled_for_the_instance_wins_over_the_first_pane(self):
        panes = [{"pane_id": "w3:p1", "label": "lead"}, {"pane_id": "w3:p2", "label": "lead_app"}]
        self.set_world(workspaces=[self.app()], panes=panes)  # w3:p1 is the default lead's label, not app's
        self.assertEqual(self.up_as("app").returncode, 0)
        self.assertEqual(self.calls("pane", "run")[0][2], "w3:p2")

    def test_the_default_leads_workspace_is_not_the_instances(self):
        self.set_world(workspaces=[self.venture()], panes=[{"pane_id": "w3:p1", "label": "lead"}])
        self.assertEqual(self.up_as("app").returncode, 0)
        create = self.calls("workspace", "create")[0]
        self.assertEqual(create[create.index("--label") + 1], "venture_app")
        self.assertEqual(self.calls("pane", "run")[0][2], "w9:p1")  # not the default lead's pane

    def test_the_instances_workspace_is_found_and_not_created_again(self):
        self.set_world(workspaces=[self.venture(), self.app(workspace_id="w5")],
                       panes=[{"pane_id": "w5:p1", "label": "lead_app"}])
        self.assertEqual(self.up_as("app").returncode, 0)
        self.assertEqual(self.calls("workspace", "create"), [])
        self.assertEqual(self.calls("pane", "list"), [["pane", "list", "--workspace", "w5"]])
        self.assertEqual(self.calls("pane", "run")[0][2], "w5:p1")

    def test_a_resumed_agent_pane_gets_a_new_tab_labelled_for_the_instance(self):
        panes = [{"pane_id": "w3:p1", "label": "lead_app", "agent": "claude"}]
        self.set_world(workspaces=[self.app()], panes=panes)
        self.assertEqual(self.up_as("app").returncode, 0)
        create = self.calls("tab", "create")[0]
        self.assertEqual(create[create.index("--label") + 1], "lead_app")
        self.assertEqual(self.calls("pane", "rename")[-1], ["pane", "rename", "w9:p2", "lead_app"])

    def test_the_default_instance_keeps_its_names_by_argument_and_by_capitalised_name(self):
        for args in ((), ("venture",), ("Venture",)):
            self.set_world(up=False)
            proc = self.up_as(*args)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            create = self.calls("workspace", "create")[0]
            self.assertEqual(create[create.index("--label") + 1], "venture", args)
            self.assertEqual(self.calls("pane", "rename"), [["pane", "rename", "w9:p1", "lead"]], args)
            self.assertTrue(self.calls("pane", "run")[0][3].startswith("env VENTURE_INSTANCE=venture "), args)

    def test_the_state_dir_of_an_instance_is_its_own_and_stop_is_per_instance(self):
        self.set_world(up=False)
        (self.state_of("other")).mkdir(parents=True)
        (self.state_of("other") / "STOP").touch()  # another instance's STOP does not stop this one
        self.assertEqual(self.up_as("app").returncode, 0)
        self.assertEqual(len(self.calls("pane", "run")), 1)
        self.set_world()
        (self.state_of("app") / "STOP").touch()
        proc = self.up_as("app")
        self.assertEqual(self.calls("pane", "run"), [])
        self.assertIn("lead stays down", proc.stdout)

    def test_a_running_wrapper_of_another_instance_does_not_count(self):
        self.set_world(workspaces=[self.app()], panes=[{"pane_id": "w3:p1", "label": "lead_app"}])
        other = self.state_of("other")
        other.mkdir(parents=True)
        with open(other / "lead.lock", "wb") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(self.up_as("app").returncode, 0)
        self.assertEqual(len(self.calls("pane", "run")), 1)

    def test_a_bad_instance_name_fails_before_any_herdr_command(self):
        for name in ("shared", "_x"):
            self.set_world(up=False)
            proc = self.up_as(name)
            self.assertNotEqual(proc.returncode, 0, name)
            self.assertIn("venture paths failed", proc.stderr, name)
            self.assertEqual(json.loads(self.world.read_text())["calls"], [], name)
        self.assertFalse((self.dir / ".local").exists())  # no directory was made for it

    def test_server_start_takes_the_shared_server_lock(self):
        self.set_world(up=False)
        self.assertEqual(self.up_as("app").returncode, 0)
        self.assertEqual(self.calls("server"), [["server"]])
        self.assertTrue((self.dir / ".local" / "state" / "venture-shared" / "herdr-server.lock").exists())

    def test_the_server_gets_no_instance_variables(self):
        self.set_world(up=False)
        env = self.instance_env(VENTURE_INSTANCE="app", VENTURE_STATE_DIR=str(self.state),
                                VENTURE_CONFIG=str(self.dir / "c.toml"), VENTURE_SHARED_DIR=str(self.dir / "sh"))
        self.assertEqual(self.up_as("app", env=env).returncode, 0)
        self.assertEqual(json.loads(self.world.read_text())["server_env"], {})
        self.assertTrue((self.dir / "sh" / "herdr-server.lock").exists())  # the override decides where it is

    def test_a_server_that_another_instance_started_while_we_waited_is_not_started_again(self):
        # the first probe fails, then the lock is taken, and the next probe finds the server up
        self.set_world(up=False, up_on_probe=2)
        proc = self.up_as("app")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.calls("server"), [])
        self.assertNotIn("starting herdr server", proc.stdout)
        self.assertEqual(len(self.calls("pane", "run")), 1)

    def test_the_lock_is_waited_for_and_the_server_started_once_when_still_down(self):
        self.set_world(up=False)
        lock = self.dir / ".local" / "state" / "venture-shared" / "herdr-server.lock"
        lock.parent.mkdir(parents=True)
        with open(lock, "wb") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            proc = subprocess.Popen(["bash", str(UP), "app"], env=self.instance_env(), stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True)
            try:
                proc.wait(timeout=2)
                self.fail("the run did not wait for herdr-server.lock")
            except subprocess.TimeoutExpired:
                pass
        out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(self.calls("server"), [["server"]])


class StaleLeadTabsTest(HerdrUpBase):
    """ORC-49: tabs of old lead sessions (herdr resumes them with `claude --resume`) are closed by herdr-up.sh.
    The fake herdr answers `tab list` and `pane list` with every workspace's entries, as the worst case of a herdr
    that ignores `--workspace`, and in the JSON shapes of the live herdr."""

    def tab(self, tab_id, label=None, ws="w3", status="idle"):
        return {"agent_status": status, "focused": False, "label": label or tab_id, "number": 1, "pane_count": 1,
                "tab_id": tab_id, "workspace_id": ws}

    def pane(self, pane_id, tab_id, label=None, agent=None, ws="w3", status="idle"):
        pane = {"agent_session": None, "agent_status": status, "cwd": "/x", "focused": False, "foreground_cwd": "/x",
                "label": label, "pane_id": pane_id, "revision": 1, "scroll": 0, "tab_id": tab_id,
                "terminal_id": "t", "terminal_title": "", "terminal_title_stripped": "", "workspace_id": ws}
        if agent:
            pane["agent"] = agent
        return pane

    def closed(self):
        return [c[2] for c in self.calls("tab", "close")]

    def pane_labels(self):
        return {p["pane_id"]: p.get("label") for p in json.loads(self.world.read_text())["panes"]}

    def hold_lock_and_up(self):
        with open(self.state / "lead.lock", "wb") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            return self.up()

    def test_a_restart_closes_the_old_lead_tabs_and_nothing_else(self):
        panes = [self.pane("w3:p1", "w3:t1", "lead", "claude"),  # resumed, labelled pane
                 self.pane("w3:p5", "w3:t5"),  # its pane lost the label, the tab keeps it
                 self.pane("w3:p6", "w3:t6", "lead_other"),  # another project's lead
                 self.pane("w3:p7", "w3:t7", agent="claude"),  # a worker's tab
                 self.pane("w3:p8", "w3:t8")]  # a tab nobody labelled
        tabs = [self.tab("w3:t1", "1"), self.tab("w3:t5", "lead"), self.tab("w3:t6", "lead_other"),
                self.tab("w3:t7", "VEN-9"), self.tab("w3:t8", "1")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=tabs)
        proc = self.up()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(sorted(self.closed()), ["w3:t1", "w3:t5"])
        self.assertEqual([c[2] for c in self.calls("pane", "run")], ["w9:p2"])  # the new lead's tab survives

    def test_the_tab_of_the_chosen_free_pane_is_kept(self):
        panes = [self.pane("w3:p1", "w3:t1", "lead"), self.pane("w3:p2", "w3:t2", "lead")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=[self.tab("w3:t1", "lead"), self.tab("w3:t2", "lead")])
        self.assertEqual(self.up().returncode, 0)
        self.assertEqual(self.calls("pane", "run")[0][2], "w3:p1")
        self.assertEqual(self.closed(), ["w3:t2"])

    def test_a_running_wrapper_keeps_its_tab_and_the_rest_are_closed(self):
        panes = [self.pane("w3:p1", "w3:t1", "lead", "claude"),  # the wrapper's own
                 self.pane("w3:p2", "w3:t2", "lead", "claude"),
                 self.pane("w3:p3", "w3:t3", "lead_other")]
        tabs = [self.tab("w3:t1", "lead"), self.tab("w3:t2", "lead"), self.tab("w3:t3", "lead_other")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=tabs)
        (self.state / "lead-pane").write_text("w3:p1\n")
        proc = self.hold_lock_and_up()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("already running", proc.stdout)
        self.assertEqual(self.closed(), ["w3:t2"])
        self.assertEqual(self.calls("pane", "run"), [])

    def test_a_running_wrapper_of_unknown_pane_closes_nothing(self):
        panes = [self.pane("w3:p1", "w3:t1", "lead"), self.pane("w3:p2", "w3:t2", "lead"), self.pane("w3:p3", "w3:t3")]
        tabs = [self.tab("w3:t1", "lead"), self.tab("w3:t2", "lead")]
        for record in (None, "w3:p9\n", "w3:p3\n"):  # no record, a pane that is gone, a pane without the lead label
            self.set_world(workspaces=[self.venture()], panes=panes, tabs=tabs)
            (self.state / "lead-pane").unlink(missing_ok=True)
            if record:
                (self.state / "lead-pane").write_text(record)
            self.assertEqual(self.hold_lock_and_up().returncode, 0)
            self.assertEqual(self.closed(), [], record)

    def unknown_wrapper_line(self, proc):
        lines = [line for line in proc.stdout.splitlines() if "stale lead tabs are not closed" in line]
        self.assertEqual(len(lines), 1, proc.stdout)
        self.assertTrue(lines[0].startswith("herdr-up: "), lines[0])
        return lines[0]

    def test_a_running_lead_with_an_unrecognised_record_says_so_and_closes_nothing(self):
        """VEN-90: the record must equal herdr's `pane_id`; when it does not, the sweep used to do nothing in silence."""
        panes = [self.pane("w3:p1", "w3:t1", "lead"), self.pane("w3:p2", "w3:t2", "lead"), self.pane("w3:p3", "w3:t3")]
        tabs = [self.tab("w3:t1", "lead"), self.tab("w3:t2", "lead")]
        cases = [("p1\n", "is not a pane of workspace w3", '"p1"'),  # not the list's format (`w3:p1`)
                 ("w3:p3\n", "does not have the label lead", '"w3:p3"'),  # a pane of this workspace without the label
                 ("w1:p5\n", "is not a pane of workspace w3", '"w1:p5"'),
                 (None, "no pane id is recorded", None)]
        for record, reason, shown in cases:
            with self.subTest(record):
                self.set_world(workspaces=[self.venture()], panes=panes, tabs=tabs)
                (self.state / "lead-pane").unlink(missing_ok=True)
                if record:
                    (self.state / "lead-pane").write_text(record)
                proc = self.hold_lock_and_up()
                self.assertEqual(proc.returncode, 0, proc.stderr)
                line = self.unknown_wrapper_line(proc)
                self.assertIn(reason, line)
                if shown:
                    self.assertIn(shown, line)
                self.assertEqual(self.closed(), [])
                self.assertEqual(self.calls("pane", "run"), [])

    def test_a_running_lead_with_a_recognised_record_logs_no_unknown_wrapper_line(self):
        panes = [self.pane("w3:p1", "w3:t1", "lead", "claude"), self.pane("w3:p2", "w3:t2", "lead", "claude")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=[self.tab("w3:t1", "lead"), self.tab("w3:t2", "lead")])
        (self.state / "lead-pane").write_text("w3:p1\n")
        proc = self.hold_lock_and_up()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("not closed", proc.stdout)
        self.assertNotIn("is not known", proc.stdout)
        self.assertEqual(self.closed(), ["w3:t2"])

    def test_stop_closes_nothing(self):
        panes = [self.pane("w3:p1", "w3:t1", "lead")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=[self.tab("w3:t1", "lead")])
        (self.state / "STOP").touch()
        self.assertEqual(self.up().returncode, 0)
        self.assertEqual(self.closed(), [])

    def test_the_tab_label_alone_marks_a_stale_lead_tab(self):
        panes = [self.pane("w3:p1", "w3:t1", "lead", "claude")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=[self.tab("w3:t1", "lead")])
        self.assertEqual(self.up().returncode, 0)
        self.assertEqual(self.closed(), ["w3:t1"])  # the tab label alone is enough; the new tab is the kept one

    def test_an_instance_closes_only_its_own_label_in_its_own_workspace(self):
        env = {k: v for k, v in self.env.items() if k != "VENTURE_STATE_DIR"}
        panes = [self.pane("w3:p1", "w3:t1", "lead_app", "claude"),
                 self.pane("w3:p2", "w3:t2", "lead")]  # the default lead's label
        tabs = [self.tab("w3:t1", "lead_app"), self.tab("w3:t2", "lead")]
        self.set_world(workspaces=[{"workspace_id": "w3", "label": "venture_app"}], panes=panes, tabs=tabs)
        proc = subprocess.run(["bash", str(UP), "app"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.closed(), ["w3:t1"])

    def test_nothing_of_another_workspace_is_closed(self):
        # the live herdr's other workspace (herdr-now.txt), plus a tab and a pane there with the exact lead label
        panes = [self.pane("w3:p0", "w3:t0", "lead", "claude"),
                 self.pane("w1:pP", "w1:tP", ws="w1"), self.pane("w1:pQ", "w1:tQ", ws="w1"),
                 self.pane("w1:p3B", "w1:t3B", ws="w1", agent="claude"), self.pane("w1:p4N", "w1:t4N", ws="w1", status="working"),
                 self.pane("w1:p5", "w1:t5", "lead", ws="w1")]
        tabs = [self.tab("w1:tP", "apq", "w1", "unknown"), self.tab("w1:tQ", "codex", "w1", "unknown"),
                self.tab("w1:t3B", "lead_other", "w1"), self.tab("w1:t4N", "lead_venture", "w1", "working"),
                self.tab("w1:t5", "lead", "w1"), self.tab("w1:t6", "lead", "w1"), self.tab("w3:t0", "lead")]
        for running, record in ((False, None), (True, None), (True, "w3:p0\n")):  # the last: a valid keep
            self.set_world(workspaces=[self.venture()], panes=panes, tabs=tabs)
            (self.state / "lead-pane").unlink(missing_ok=True)
            if record:
                (self.state / "lead-pane").write_text(record)
            proc = self.hold_lock_and_up() if running else self.up()
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual([t for t in self.closed() if t.startswith("w1:")], [], (running, record))

    def test_tab_list_is_asked_for_this_workspace_only(self):
        self.set_world(workspaces=[self.venture()], panes=[self.pane("w3:p1", "w3:t1", "lead")], tabs=[self.tab("w3:t1", "lead")])
        self.assertEqual(self.up().returncode, 0)
        self.assertEqual(self.calls("tab", "list"), [["tab", "list", "--workspace", "w3"]])
        self.assertEqual(self.calls("pane", "list"), [["pane", "list", "--workspace", "w3"]])

    def test_a_record_naming_a_pane_of_another_workspace_closes_nothing(self):
        panes = [self.pane("w3:p1", "w3:t1", "lead"), self.pane("w3:p2", "w3:t2", "lead"),
                 self.pane("w1:p5", "w1:t5", "lead", ws="w1")]
        tabs = [self.tab("w3:t1", "lead"), self.tab("w3:t2", "lead"), self.tab("w1:t5", "lead", "w1")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=tabs)
        (self.state / "lead-pane").write_text("w1:p5\n")
        self.assertEqual(self.hold_lock_and_up().returncode, 0)
        self.assertEqual(self.closed(), [])

    def test_a_failing_tab_list_still_sweeps_by_pane_labels(self):
        panes = [self.pane("w3:p1", "w3:t1", "lead"), self.pane("w3:p2", "w3:t2", "lead"), self.pane("w3:p3", "w3:t3")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=[self.tab("w3:t3", "lead")], tab_list_broken=True)
        proc = self.up()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.closed(), ["w3:t2"])  # w3:t1 is the kept one; the unlabelled pane's tab is not found
        self.assertIn("tab list failed, sweeping by pane labels only", proc.stdout)

    def test_a_working_or_blocked_stale_session_is_left_open(self):
        panes = [self.pane("w3:p1", "w3:t1", "lead"), self.pane("w3:p2", "w3:t2", "lead", "claude", status="idle"),
                 self.pane("w3:p4", "w3:t4", "lead", "claude", status="working")]  # busy by its pane, idle tab
        tabs = [self.tab("w3:t1", "lead"), self.tab("w3:t2", "lead", status="idle"),
                self.tab("w3:t3", "lead", status="working"), self.tab("w3:t4", "lead", status="idle"),
                self.tab("w3:t5", "lead", status="blocked"), self.tab("w3:t6", "lead", status="unknown"),
                self.tab("w3:t7", "lead", status="done")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=tabs)
        proc = self.up()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(sorted(self.closed()), ["w3:t2", "w3:t6", "w3:t7"])
        for tab, status in (("w3:t3", "working"), ("w3:t4", "working"), ("w3:t5", "blocked")):
            self.assertIn(f"stale lead tab {tab} is {status}, left open", proc.stdout)

    def test_a_foreign_label_on_the_fallback_pane_is_not_cleared(self):
        # the first pane (resumed, labelled by someone else, in no stale tab) is the fallback: its label is not ours
        panes = [self.pane("w3:p1", "w3:t1", "misc", "claude"), self.pane("w3:p2", "w3:t2")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=[self.tab("w3:t1", "1"), self.tab("w3:t2", "lead")])
        self.assertEqual(self.up().returncode, 0)
        order = [c[:3] for c in json.loads(self.world.read_text())["calls"] if c[:2] in (["tab", "close"], ["pane", "rename"])]
        self.assertEqual(order, [["tab", "close", "w3:t2"], ["pane", "rename", "w9:p2"]])
        self.assertEqual(self.pane_labels()["w3:p1"], "misc")

    def test_the_old_pane_in_a_stale_tab_keeps_its_label(self):
        panes = [self.pane("w3:p1", "w3:t1", "lead", "claude")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=[self.tab("w3:t1", "1")])
        self.assertEqual(self.up().returncode, 0)
        self.assertEqual(self.closed(), ["w3:t1"])
        self.assertEqual([c[2] for c in self.calls("pane", "rename")], ["w9:p2"])  # no --clear of w3:p1

    def test_a_failed_close_leaves_the_label_and_the_next_run_tries_again(self):
        panes = [self.pane("w3:p1", "w3:t1", "lead", "claude")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=[self.tab("w3:t1", "1")], tab_close_broken=True)
        for _ in range(2):
            proc = self.up()
            self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.closed(), ["w3:t1", "w3:t1"])  # the second run still selects the tab
        self.assertEqual([c for c in self.calls("pane", "rename") if "--clear" in c], [])
        # two panes carry the label now: the old one (agent) and the new one (no agent). The second run takes the new
        # one and opens no third tab, and the new tab is the one it keeps.
        self.assertEqual(len(self.calls("tab", "create")), 1)
        self.assertEqual([c[2] for c in self.calls("pane", "run")], ["w9:p2", "w9:p2"])
        self.assertEqual(self.pane_labels(), {"w3:p1": "lead", "w9:p2": "lead"})

    def test_a_working_old_lead_tab_is_left_open_with_its_label(self):
        panes = [self.pane("w3:p1", "w3:t1", "lead", "claude", status="working")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=[self.tab("w3:t1", "1", status="working")])
        proc = self.up()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.closed(), [])
        self.assertIn("stale lead tab w3:t1 is working, left open", proc.stdout)
        self.assertEqual([c for c in self.calls("pane", "rename") if "--clear" in c], [])

    def test_a_just_started_wrapper_is_not_answered_with_another_tab(self):
        # S1/m5: the old tab stays open (working), so two panes carry the label. The run that follows a first run
        # before lead.lock is taken finds the first run's pane (label, no agent): it is the free one, not the old one.
        panes = [self.pane("w3:p1", "w3:t1", "lead", "claude", status="working"), self.pane("w3:p2", "w3:t2", "lead")]
        tabs = [self.tab("w3:t1", "1", status="working"), self.tab("w3:t2", "lead")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=tabs)
        for _ in range(2):  # and the same on every later timer run, whatever the wrapper does
            proc = self.up()
            self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.calls("tab", "create"), [])
        self.assertEqual([c[2] for c in self.calls("pane", "run")], ["w3:p2", "w3:p2"])
        self.assertEqual(self.closed(), [])  # neither the busy old tab nor the new wrapper's tab
        self.assertIn("stale lead tab w3:t1 is working, left open", proc.stdout)

    def test_a_free_pane_with_the_label_beats_an_earlier_labelled_pane_with_an_agent(self):
        panes = [self.pane("w3:p1", "w3:t1", "lead", "claude", status="working"), self.pane("w3:p2", "w3:t2", "lead"),
                 self.pane("w3:p3", "w3:t3", "lead", "claude")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=[])
        self.assertEqual(self.up().returncode, 0)
        self.assertEqual([c[2] for c in self.calls("pane", "run")], ["w3:p2"])
        self.assertEqual(self.calls("tab", "create"), [])

    def test_a_failing_jq_is_logged_and_nothing_is_closed(self):
        # m4: a tab list that is an array of non-objects passes the array check and fails the sweep's jq
        panes = [self.pane("w3:p1", "w3:t1", "lead", "claude"), self.pane("w3:p2", "w3:t2", "lead", "claude")]
        for running in (False, True):
            self.set_world(workspaces=[self.venture()], panes=panes, tabs=[1])
            (self.state / "lead-pane").write_text("w3:p1\n")
            proc = self.hold_lock_and_up() if running else self.up()
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("herdr-up: stale lead tab sweep failed (jq), nothing closed", proc.stdout, running)
            self.assertEqual(self.closed(), [], running)
            self.assertEqual(self.pane_labels()["w3:p1"], "lead", running)

    def test_a_pane_list_that_is_not_json_is_logged_and_nothing_is_closed(self):
        self.set_world(workspaces=[self.venture()], panes=[], tabs=[self.tab("w3:t1", "lead")], pane_list_text="not json")
        (self.state / "lead-pane").write_text("w3:p1\n")
        proc = self.hold_lock_and_up()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("stale lead tab sweep failed (jq)", proc.stdout)
        # No tab is closed by construction (keep_tab comes from the same list and is empty), so `closed() == []` would
        # hold for any sweep. What can go wrong is a run that goes on to start a lead: only the two reads may happen.
        self.assertEqual({tuple(c[:2]) for c in self.calls()}, {("pane", "list"), ("tab", "list")})

    def test_a_pane_that_cannot_be_renamed_in_a_new_tab_is_not_started_and_the_tab_is_closed(self):
        # M3: the old tab stays (working), so the new pane is only found again by its label. Without the label the
        # next run would open one more tab and close the one that the first run started the wrapper in.
        panes = [self.pane("w3:p1", "w3:t1", "lead", "claude", status="working")]
        tabs = [self.tab("w3:t1", "lead", status="working")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=tabs, pane_rename_broken=True)
        for n in (1, 2):
            proc = self.up()
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("herdr-up: renaming pane", proc.stderr)
            self.assertEqual(self.calls("pane", "run"), [], n)  # nothing is typed into an unlabelled pane
            self.assertEqual(len(self.calls("tab", "create")), n)
            self.assertEqual(self.closed(), [f"w9:t{i}" for i in range(2, n + 2)], n)  # the new tab, each time
        self.assertEqual(set(self.pane_labels()), {"w3:p1"})  # no new pane is left behind

    def test_a_pane_that_cannot_be_renamed_is_still_started_when_no_tab_was_opened(self):
        self.set_world(workspaces=[self.venture()], panes=[self.pane("w3:p1", "w3:t1")], tabs=[], pane_rename_broken=True)
        proc = self.up()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("herdr-up: renaming pane w3:p1 to lead failed", proc.stderr)
        self.assertEqual([c[2] for c in self.calls("pane", "run")], ["w3:p1"])
        self.assertEqual(self.calls("tab", "create"), [])

    def test_a_failing_herdr_on_the_start_path_is_logged_with_the_script_name(self):
        # M5: the path where the lead is not running; herdr's own stderr (the reason) goes to the log with the script's
        # prefix, jq's does not reach it. VEN-92: the same for `pane run`, `workspace list` and `workspace create`.
        old = [self.pane("w3:p1", "w3:t1", "lead", "claude")]
        reason = "herdr-up: herdr: "  # herdr's reason: the fake's `{"error": {"code": "boom"}}`
        cases = [(dict(panes=old, pane_list_broken=True), 1, "pane list failed", True),
                 (dict(panes=old, tab_create_broken=True), 1, "tab create failed", True),
                 (dict(panes=old, pane_rename_broken=True), 1, "renaming pane", True),
                 (dict(panes=[self.pane("w3:p1", "w3:t1")], pane_run_broken=True), 1, "herdr pane run w3:p1 failed", True),
                 (dict(panes=[], workspaces=[], workspace_create_broken=True), 1, "workspace create failed", True),
                 (dict(panes=[self.pane("w3:p1", "w3:t1")], workspace_list_broken_from=2), 1,
                  "herdr workspace list failed", True),
                 (dict(panes=[], pane_list_text="not json"), 0, "starting lead in", False)]
        for world, code, text, has_reason in cases:
            with self.subTest(world):
                self.set_world(**{"workspaces": [self.venture()], "tabs": [], **world})
                proc = self.up()
                self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
                self.assertIn(text, proc.stdout + proc.stderr)
                if has_reason:
                    self.assertIn(reason + '{"error": {"code": "boom"}}', proc.stderr)
                for line in (proc.stdout + proc.stderr).splitlines():
                    self.assertTrue(line.startswith("herdr-up: "), line)

    def test_a_new_tab_whose_output_has_no_tab_id_is_not_started_when_the_pane_cannot_be_renamed(self):
        # VEN-92 (F1): `tab create` exits 0 but the output has no tab id. The run opened a tab all the same: a failed
        # rename must not be taken for "a reused pane, only logged", which started the wrapper in a pane without the
        # label (the race of VEN-84 point 3). The tab's id is unknown, so nothing is closed. (Output with no pane id
        # either stops earlier: VEN-103, test_a_new_tab_without_a_pane_id_….)
        old = [self.pane("w3:p1", "w3:t1", "lead", "claude", status="working")]
        tabs = [self.tab("w3:t1", "lead", status="working")]
        for text in ('{"result": {"root_pane": {"pane_id": "w9:p2"}}}',):
            with self.subTest(text):
                self.set_world(workspaces=[self.venture()], panes=old, tabs=tabs, pane_rename_broken=True,
                               tab_create_text=text)
                proc = self.up()
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("herdr-up: renaming pane", proc.stderr)
                self.assertIn("the new tab's id is unknown", proc.stderr)
                self.assertEqual(len(self.calls("tab", "create")), 1)
                self.assertEqual(self.calls("pane", "run"), [])
                self.assertEqual(self.closed(), [])

    def test_a_failing_workspace_list_does_not_create_a_second_workspace(self):
        # VEN-103 (m2): the server answered the liveness probe, the next `workspace list` fails or cannot be read. The
        # workspace is there all the same: creating one would give a second workspace with the same label.
        unreadable = "herdr workspace list gave output that is not the expected JSON"
        cases = [(dict(workspace_list_broken_from=2), "herdr workspace list failed", True),
                 (dict(workspace_list_text="not json"), unreadable, False),
                 (dict(workspace_list_text='{"result": {}}'), unreadable, False)]
        for world, text, has_reason in cases:
            with self.subTest(world):
                self.set_world(workspaces=[self.venture()], panes=[self.pane("w3:p1", "w3:t1")], tabs=[], **world)
                proc = self.up()
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("herdr-up: " + text, proc.stderr)
                self.assertEqual("herdr-up: herdr: " in proc.stderr, has_reason, proc.stderr)  # the reason is herdr's only
                self.assertEqual(self.calls("workspace", "create"), [])
                self.assertEqual(self.calls("pane", "run"), [])
                for line in (proc.stdout + proc.stderr).splitlines():
                    self.assertTrue(line.startswith("herdr-up: "), line)

    def test_a_new_tab_without_a_pane_id_is_not_started_and_is_closed_when_its_id_is_known(self):
        # VEN-103 (m3): `tab create` exits 0, the output has no `root_pane.pane_id` (or is not JSON). An empty id must not
        # reach `pane rename` and `pane run`: herdr may read it as the current pane.
        old = [self.pane("w3:p1", "w3:t1", "lead", "claude", status="working")]
        tabs = [self.tab("w3:t1", "lead", status="working")]
        cases = [('{"result": {"tab": {"tab_id": "w9:t2"}}}', ["w9:t2"], "closing the new tab w9:t2, the lead is not started"),
                 ('{"result": {"root_pane": {}}}', [], "the new tab's id is unknown"),
                 ("not json", [], "the new tab's id is unknown")]
        for text, closed, line in cases:
            with self.subTest(text):
                self.set_world(workspaces=[self.venture()], panes=old, tabs=tabs, tab_create_text=text)
                proc = self.up()
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("herdr-up: herdr tab create gave no pane id", proc.stderr)
                self.assertIn(line, proc.stderr)
                self.assertEqual(len(self.calls("tab", "create")), 1)
                self.assertEqual(self.calls("pane", "rename"), [])
                self.assertEqual(self.calls("pane", "run"), [])
                self.assertEqual(self.closed(), closed)
                for out in (proc.stdout + proc.stderr).splitlines():
                    self.assertTrue(out.startswith("herdr-up: "), out)

    def test_a_failing_close_of_the_new_tab_is_logged(self):
        # VEN-92 (F5): the log said "closing the new tab" and nothing after it when the close failed
        panes = [self.pane("w3:p1", "w3:t1", "lead", "claude", status="working")]
        tabs = [self.tab("w3:t1", "lead", status="working")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=tabs, pane_rename_broken=True, tab_close_broken=True)
        proc = self.up()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("herdr-up: closing the new tab w9:t2, the lead is not started", proc.stderr)
        self.assertIn("herdr-up: closing the new tab w9:t2 failed", proc.stderr)
        self.assertEqual(self.calls("pane", "run"), [])
        for line in (proc.stdout + proc.stderr).splitlines():
            self.assertTrue(line.startswith("herdr-up: "), line)

    def test_the_wrappers_own_working_session_is_kept_without_a_word(self):
        # F6: the lead is in a session (its pane is working); the tab of the wrapper is skipped before the status check
        panes = [self.pane("w3:p1", "w3:t1", "lead", "claude", status="working"),
                 self.pane("w3:p2", "w3:t2", "lead", "claude")]
        tabs = [self.tab("w3:t1", "lead", status="working"), self.tab("w3:t2", "lead")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=tabs)
        (self.state / "lead-pane").write_text("w3:p1\n")
        proc = self.hold_lock_and_up()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.closed(), ["w3:t2"])
        self.assertNotIn("w3:t1", proc.stdout)

    def test_lists_over_the_argument_limit_are_still_swept(self):
        # F8: one argument of ~128 KB or more keeps jq from starting; the lists go in as files
        panes = [self.pane("w3:p1", "w3:t1", "lead", "claude"), self.pane("w3:p2", "w3:t2", "lead", "claude")]
        panes += [self.pane(f"w3:q{i}", f"w3:u{i}") for i in range(800)]
        tabs = [self.tab("w3:t1", "lead"), self.tab("w3:t2", "lead")] + [self.tab(f"w3:u{i}", str(i)) for i in range(800)]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=tabs)
        self.assertGreater(len(json.dumps({"result": {"panes": panes}})), 200_000)
        (self.state / "lead-pane").write_text("w3:p1\n")
        proc = self.hold_lock_and_up()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("failed", proc.stdout)
        self.assertEqual(self.closed(), ["w3:t2"])

    def test_the_lead_pane_is_chosen_among_this_workspaces_panes_only(self):
        # F9: a pane list that holds another workspace's panes (herdr ignoring `--workspace`)
        panes = [self.pane("w1:p5", "w1:t5", "lead", ws="w1"), self.pane("w3:p1", "w3:t1")]
        self.set_world(workspaces=[self.venture()], panes=panes, tabs=[])
        self.assertEqual(self.up().returncode, 0)
        self.assertEqual([c[2] for c in self.calls("pane", "run")], ["w3:p1"])
        self.set_world(workspaces=[self.venture()], panes=[self.pane("w1:p5", "w1:t5", "lead", ws="w1")], tabs=[])
        self.assertEqual(self.up().returncode, 0)
        self.assertEqual(len(self.calls("tab", "create")), 1)  # nothing of w3: a new tab, not w1's pane
        self.assertEqual(self.calls("pane", "run")[0][2], "w9:p2")

    def test_every_log_line_starts_with_the_script_name(self):
        panes = [self.pane("w3:p1", "w3:t1", "lead", "claude", status="working"), self.pane("w3:p2", "w3:t2", "lead", "claude"),
                 self.pane("w3:p3", "w3:t3", "lead")]
        tabs = [self.tab("w3:t1", "lead", status="working"), self.tab("w3:t2", "lead"), self.tab("w3:t3", "lead")]
        (self.state / "lead-pane").write_text("w3:p1\n")
        worlds = [dict(up=False), dict(workspaces=[self.venture()], panes=panes, tabs=tabs),
                  dict(workspaces=[self.venture()], panes=panes, tabs=tabs, tab_list_broken=True),
                  dict(workspaces=[self.venture()], panes=panes, tabs=[1]),
                  dict(workspaces=[self.venture()], panes=panes, tabs=tabs, tab_close_broken=True),
                  dict(workspaces=[self.venture()], panes=[self.pane("w3:p1", "w3:t1", "lead", "claude")], tabs=[])]
        seen = set()
        for world in worlds:
            for running in (False, True):
                self.set_world(**world)
                proc = self.hold_lock_and_up() if running else self.up()
                self.assertEqual(proc.returncode, 0, proc.stderr)
                for line in (proc.stdout + proc.stderr).splitlines():
                    self.assertTrue(line.startswith("herdr-up: "), line)
                    seen.add(line.split()[1])
        self.assertTrue({"starting", "creating", "closing", "stale", "tab", "no", "lead"} <= seen, seen)


class UnitFilesTest(unittest.TestCase):
    def test_service_survives_its_oneshot_and_runs_with_a_lead_environment(self):
        text = (ROOT / "orchestrator" / "systemd" / "venture-lead.service").read_text()
        self.assertIn("KillMode=process", text)
        self.assertIn("ExecStart=/bin/bash @REPO@/orchestrator/herdr-up.sh", text)
        self.assertIn("/root/.local/bin", text)  # claude and gh

    def test_the_default_units_do_not_name_an_instance(self):
        text = (ROOT / "orchestrator" / "systemd" / "venture-lead.service").read_text()
        self.assertNotIn("%i", text)
        self.assertNotIn("VENTURE_INSTANCE", text)
        self.assertTrue((ROOT / "orchestrator" / "systemd" / "venture-lead.timer").exists())
        self.assertNotIn("%i", (ROOT / "orchestrator" / "systemd" / "venture-lead.timer").read_text())

    def test_instance_service_template(self):
        text = (ROOT / "orchestrator" / "systemd" / "venture-lead@.service").read_text()
        for line in ("KillMode=process", "TimeoutStartSec=120", "Environment=VENTURE_INSTANCE=%i", "Type=oneshot",
                     "ExecStart=/bin/bash @REPO@/orchestrator/herdr-up.sh %i"):
            self.assertIn(line, text.splitlines())
        self.assertIn("/root/.local/bin", text)  # claude and gh, as in the default unit

    def test_instance_service_gets_the_same_environment_as_the_default(self):
        default = (ROOT / "orchestrator" / "systemd" / "venture-lead.service").read_text().splitlines()
        template = (ROOT / "orchestrator" / "systemd" / "venture-lead@.service").read_text().splitlines()
        env = [line for line in default if line.startswith("Environment=")]
        self.assertTrue(env)
        for line in env:
            self.assertIn(line, template)

    def test_instance_timer_template(self):
        text = (ROOT / "orchestrator" / "systemd" / "venture-lead@.timer").read_text()
        self.assertIn("WantedBy=timers.target", text.splitlines())
        self.assertIn("OnBootSec=", text)
        self.assertIn("OnUnitActiveSec=", text)
        # a timer of an instance starts that instance's service (same name before the suffix: no Unit= needed)
        self.assertNotIn("Unit=venture-lead.service", text)

    def test_autostart_install_script_parses(self):
        script = ROOT / "orchestrator" / "autostart-install.sh"
        for shell in ("sh", "bash"):
            proc = subprocess.run([shell, "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"{shell}: {proc.stderr}")

    def test_autostart_install_script_installs_both_kinds_of_units(self):
        text = (ROOT / "orchestrator" / "autostart-install.sh").read_text()
        for name in ("venture-lead.service", "venture-lead.timer", "venture-lead@.service", "venture-lead@.timer"):
            self.assertIn(name, text)


class AutostartInstallTest(unittest.TestCase):
    """VEN-59 (M6): autostart-install.sh run for real, in a copy of the checkout layout whose unit directory is a temp
    dir (the script writes /etc/systemd/system) and with a fake `systemctl` that logs its calls."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.units = self.dir / "units"
        self.units.mkdir()
        orchestrator = self.dir / "checkout" / "orchestrator"
        orchestrator.mkdir(parents=True)
        text = (ROOT / "orchestrator" / "autostart-install.sh").read_text()
        self.assertIn("units=/etc/systemd/system\n", text)  # what the copy redirects: fails loudly if it is renamed
        self.script = orchestrator / "autostart-install.sh"
        self.script.write_text(text.replace("units=/etc/systemd/system\n", f"units={self.units}\n"))
        (orchestrator / "systemd").symlink_to(ROOT / "orchestrator" / "systemd")
        (orchestrator / "bin").symlink_to(ROOT / "orchestrator" / "bin")  # the real `venture`, run from its own checkout
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        self.log = self.dir / "systemctl.log"
        (bin_dir / "systemctl").write_text(f'#!/bin/sh\necho "$*" >>{self.log}\n')
        (bin_dir / "systemctl").chmod(0o755)
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("VENTURE_")}
        self.env.update(PATH=f"{bin_dir}:{os.environ['PATH']}", HOME=str(self.dir))

    def install(self, *args):
        return subprocess.run(["sh", str(self.script), *args], env=self.env, capture_output=True, text=True,
                              timeout=60, cwd=self.dir)

    def systemctl_calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def installed(self):
        return sorted(p.name for p in self.units.iterdir())

    def assert_instance_units(self, name):
        self.assertEqual(self.installed(), ["venture-lead@.service", "venture-lead@.timer"])
        self.assertIn(f"enable --now venture-lead@{name}.timer", self.systemctl_calls())
        self.assertIn(f"start venture-lead@{name}.service", self.systemctl_calls())

    def assert_default_units(self):
        self.assertEqual(self.installed(), ["venture-lead.service", "venture-lead.timer"])
        self.assertIn("enable --now venture-lead.timer", self.systemctl_calls())
        self.assertIn("start venture-lead.service", self.systemctl_calls())

    def test_the_name_is_normalised_by_venture_paths(self):
        for raw, name in (("App", "app"), ("Ap.p", "ap_p")):
            with self.subTest(raw):
                for old in self.units.iterdir():
                    old.unlink()
                self.log.unlink(missing_ok=True)
                proc = self.install(raw)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assert_instance_units(name)
                self.assertIn(f"venture-lead@{name}.timer enabled", proc.stdout)

    def test_the_capitalised_default_name_installs_the_legacy_units(self):
        for args in (("Venture",), ("venture",), ()):
            with self.subTest(args):
                for old in self.units.iterdir():
                    old.unlink()
                self.log.unlink(missing_ok=True)
                proc = self.install(*args)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assert_default_units()
                self.assertEqual([call for call in self.systemctl_calls() if "@" in call], [])

    def test_a_bad_name_installs_nothing(self):
        for raw in ("shared", "orchestrator", "_x"):
            with self.subTest(raw):
                proc = self.install(raw)
                self.assertEqual(proc.returncode, 1)
                self.assertIn("invalid instance", proc.stderr)
                self.assertEqual(self.installed(), [])
                self.assertEqual(self.systemctl_calls(), [])


if __name__ == "__main__":
    unittest.main()
