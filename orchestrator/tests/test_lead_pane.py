import csv
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import board, cli, lead
from orchestrator.config import Config, load_config
from orchestrator.tests.test_board import make_board, mk_epic, mk_task
from orchestrator.tests.test_runner import add_sandbox_tools, seed_sandbox

PANE = Path(__file__).resolve().parents[1] / "lead-pane.sh"
# The only paths the lead may write or edit (R2-B10): none of them is under board/.
LEAD_PATHS = ["lead-journal.md", "pr/**", "findings/**", "comments/**", "prs.json"]
# The whole Bash allowlist of the lead (ORC-23): its own toolkit, two clocks and four herdr reads. Nothing else.
LEAD_BASH = ["venture:*", "sleep:*", "date:*", "herdr pane list:*", "herdr pane get:*", "herdr agent list:*",
             "herdr tab list:*"]
DEPLOY_OR_SECRET = re.compile(
    r"deploy|release|publish|terraform|kubectl|docker|\bssh\b|\bscp\b|rsync|curl|wget|gh auth|\.env\b|secret|token"
    r"|credential|\baws\b|gcloud", re.IGNORECASE)
GITHUB_RISKY = re.compile(
    r"merge|delete|remove|token|secret|create_(repository|workflow|release|branch|or_update_file)|fork|push|workflow"
    r"|release|dispatch", re.IGNORECASE)

# Fake lead: records argv and role, goes idle, asks the wrapper to stop, prints stream-json.
FAKE_LEAD = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
if os.path.isdir(os.path.join(os.getcwd(), "orchestrator", "tests")):  # the real worktree: a test forgot its cwd
    sys.exit("fake claude started in the repository's own worktree")
if sys.argv[1:] == ["--version"]:  # the sandbox check asks; it is no session
    print("2.1.0 (Claude Code, fake)")
    sys.exit(0)
state = os.environ.get("VENTURE_STATE_DIR") or os.getcwd()
with open(os.path.join(state, "fake-lead.json"), "w") as fh:
    json.dump({"argv": sys.argv[1:], "role": os.environ.get("VENTURE_ROLE")}, fh)
subprocess.run(["venture", "lead-idle"], check=True, capture_output=True)
open(os.path.join(state, "STOP"), "w").close()
print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "nothing to do"}]}}))
print(json.dumps({"type": "result", "subtype": "success", "num_turns": 2, "total_cost_usd": 0.01}))
'''


class LeadPaneTest(unittest.TestCase):
    def run_pane(self, tmp, ready, wake=False):
        """The wrapper once, on a seeded files board. `ready` "0": an empty board, so the gate waits (and the fake
        `sleep` after that wait stops the wrapper); "1": one Ready task, so the gate starts the fake lead. `wake`:
        an empty board and WAKE, so the gate starts the fake lead at once."""
        state, bin_dir = tmp / "state", tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "claude").write_text(FAKE_LEAD)
        (bin_dir / "claude").chmod(0o755)
        add_sandbox_tools(bin_dir)
        if ready == "0" and not wake:
            # Only the idle sleep (`sleep 0`) is faked; the heartbeat's own sleep really sleeps. The real sleep is
            # resolved here, before the fake dir is on PATH.
            (bin_dir / "sleep").write_text(f'#!/bin/sh\n[ "$1" = 0 ] || exec {shlex.quote(shutil.which("sleep"))} "$@"\n'
                                           'touch "$VENTURE_STATE_DIR/STOP"\n')
            (bin_dir / "sleep").chmod(0o755)
        (tmp / "venture.toml").write_text('[board]\nbackend = "files"\n')
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "VENTURE_STATE_DIR": str(state),
               "VENTURE_IDLE_SLEEP": "0", "VENTURE_CONFIG": str(tmp / "venture.toml"), "HOME": str(tmp),
               "VENTURE_NO_UPDATE": "1"}
        env.pop("VENTURE_ROLE", None)
        with mock.patch.dict(os.environ, {"PATH": env["PATH"], "VENTURE_STATE_DIR": str(state), "HOME": str(tmp)}):
            seed_sandbox()  # the pane runs `venture sandbox-check` each cycle: it finds a passing check
            if ready == "1" and not wake:
                make_board([mk_epic(1, status="In progress", tasks=[mk_task(2)])])
            else:
                board.cmd_init(Config(), 1)
            if wake:
                (state / "WAKE").touch()
        # cwd: a temp dir, never this worktree: the fake lead must not run, or leave files, in a real worktree
        return state, subprocess.run(["bash", str(PANE)], env=env, capture_output=True, text=True, timeout=60,
                                     cwd=tmp)

    def test_wrapper_does_not_start_lead_on_empty_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, proc = self.run_pane(Path(tmp), "0")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("gate: wait", proc.stdout)
            self.assertFalse((state / "fake-lead.json").exists())
            rows = list(csv.DictReader((state / "runs.csv").read_text().splitlines()))
            self.assertEqual([(r["event"], r["status"]) for r in rows], [("gate", "READY: 0")])
            self.assertRegex((state / "lead-heartbeat").read_text(), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\n$")

    def test_second_wrapper_exits_without_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            with open(state / "lead.lock", "wb") as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                _, proc = self.run_pane(Path(tmp), "0")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("another wrapper", proc.stdout)
            self.assertFalse((state / "runs.csv").exists())  # no gate ran

    def test_wrapper_records_its_pane_for_herdr_up(self):
        """ORC-49: herdr-up.sh keeps the tab of this pane and closes the instance's other lead tabs."""
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w3:p1"}):
                state, proc = self.run_pane(Path(tmp), "0")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual((state / "lead-pane").read_text(), "w3:p1\n")

    def test_wrapper_outside_herdr_leaves_no_pane_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "state").mkdir()
            (Path(tmp) / "state" / "lead-pane").write_text("w3:p1\n")  # a record of an earlier wrapper
            with mock.patch.dict(os.environ):
                os.environ.pop("HERDR_PANE_ID", None)
                state, proc = self.run_pane(Path(tmp), "0")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse((state / "lead-pane").exists())

    def test_wrapper_runs_lead_session_and_logs_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, proc = self.run_pane(Path(tmp), "1")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("nothing to do", proc.stdout)
            self.assertIn("STOP exists", proc.stdout)

            lead = json.loads((state / "fake-lead.json").read_text())
            argv = lead["argv"]
            self.assertEqual(lead["role"], "lead")
            self.assertEqual(argv[:2], ["-p", "/venture-lead"])
            self.assertEqual(argv[argv.index("--model") + 1], "opus")
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
            self.assertNotIn("--dangerously-skip-permissions", argv)
            settings = json.loads(argv[argv.index("--settings") + 1])
            hook = settings["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
            self.assertTrue(hook.endswith("orchestrator/bin/venture lead-hook"))
            self.assertIn("Bash(venture:*)", settings["permissions"]["allow"])
            self.assertIn("mcp__github__add_issue_comment", settings["permissions"]["allow"])
            self.assertGreaterEqual(int(settings["env"]["BASH_MAX_TIMEOUT_MS"]), 3 * 45 * 60_000)

            rows = list(csv.DictReader((state / "runs.csv").read_text().splitlines()))
            self.assertEqual([(r["event"], r["status"]) for r in rows], [("gate", "READY: 1"), ("lead", "idle")])

    def test_wrapper_writes_only_the_leads_own_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, proc = self.run_pane(Path(tmp), "0", wake=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("gate: start (WAKE file)", proc.stdout)

            lead = json.loads((state / "fake-lead.json").read_text())
            self.assertEqual(lead["argv"][:2], ["-p", "/venture-lead"])
            allow = json.loads(lead["argv"][lead["argv"].index("--settings") + 1])["permissions"]["allow"]
            # HOME is the temp dir and the state dir is <tmp>/state, so the rule prefix is `~/state`
            for tool in ("Write", "Edit"):
                self.assertEqual([rule for rule in allow if rule.startswith(f"{tool}(")],
                                 [f"{tool}(~/state/{path})" for path in LEAD_PATHS])
            self.assertNotIn("Write(~/state/**)", allow)
            self.assertEqual([rule for rule in allow if "board" in rule], [])
            self.assertIn("Bash(venture:*)", allow)

    def test_lead_allowlist_has_no_deploy_and_no_secret_commands(self):
        """docs/operator-guide.md, "What only a human does": deploy and secret handling are never the lead's."""
        with tempfile.TemporaryDirectory() as tmp:
            state, proc = self.run_pane(Path(tmp), "0", wake=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            argv = json.loads((state / "fake-lead.json").read_text())["argv"]
        permissions = json.loads(argv[argv.index("--settings") + 1])["permissions"]
        allow = permissions["allow"]

        bash = [rule for rule in allow if rule == "Bash" or rule.startswith("Bash(")]
        self.assertEqual(sorted(bash), sorted(f"Bash({command})" for command in LEAD_BASH))

        bad = [rule for rule in allow if DEPLOY_OR_SECRET.search(rule)]
        self.assertEqual(bad, [])

        # No GitHub tool that merges, deletes, or creates repositories, tokens, workflows, releases.
        github = [rule for rule in allow if rule.startswith("mcp__")]
        self.assertTrue(github)
        self.assertEqual([rule for rule in github if not rule.startswith("mcp__github__")], [])
        risky = [rule for rule in github if GITHUB_RISKY.search(rule)]
        self.assertEqual(risky, [])
        self.assertNotIn("mcp__github", allow)
        self.assertEqual([rule for rule in allow if "*" in rule and rule.startswith("mcp__")], [])

        self.assertIn("Read(~/.config/venture/.env)", permissions["deny"])

    def test_lead_commands_are_named_for_no_deploy_and_no_secret(self):
        names = list(cli.LEAD_COMMANDS)
        self.assertIn("merge", names)  # the table is the real one, not an empty stand-in
        self.assertEqual([name for name in names if DEPLOY_OR_SECRET.search(name)], [])
        self.assertEqual([name for name in names if set(name.split("-")) & {"env", "deploy", "secret", "token"}], [])


# Fake lead of the instance tests: records what the wrapper gave it, probes update.lock, goes idle and stops.
FAKE_SESSION = r'''#!/usr/bin/env python3
import fcntl, json, os, subprocess, sys, time
if os.path.isdir(os.path.join(os.getcwd(), "orchestrator", "tests")):  # the real worktree: a test forgot its cwd
    sys.exit("fake claude started in the repository's own worktree")
if sys.argv[1:] == ["--version"]:  # the sandbox check asks; it is no session
    mark = os.environ.get("FAKE_VERSION_MARK")  # VEN-88: the first ask of the wrapper's own run is slow, once
    if mark and not os.path.exists(mark):
        open(mark, "w").close()
        time.sleep(float(os.environ["FAKE_VERSION_SLEEP"]))
    print("2.1.0 (Claude Code, fake)")
    sys.exit(0)
state = os.environ["VENTURE_STATE_DIR"]
# an fd of the wrapper's lock that this process inherited (the wrapper starts claude with 7>&-)
inherited = [fd for fd in os.listdir("/proc/self/fd")
             if os.path.realpath(f"/proc/self/fd/{fd}").endswith("update.lock")]
inherited_lead = [fd for fd in os.listdir("/proc/self/fd")  # and the same for lead.lock (VEN-80)
                  if os.path.realpath(f"/proc/self/fd/{fd}").endswith("lead.lock")]
inherited_session = [fd for fd in os.listdir("/proc/self/fd")  # and for lead-session.lock (VEN-88)
                     if os.path.realpath(f"/proc/self/fd/{fd}").endswith("lead-session.lock")]
probe = open(os.path.join(state, "lead-session.lock"), "a")  # held by the `flock` that started this process
try:
    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    session_lock_free = True
except BlockingIOError:
    session_lock_free = False
other = open(os.path.join(os.environ["VENTURE_SHARED_DIR"], "update.lock"), "a")  # its own open file description
try:
    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    exclusive_free = True
except BlockingIOError:
    exclusive_free = False
try:
    fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)  # another session's shared hold is no obstacle
    shared_free = True
except BlockingIOError:
    shared_free = False
names = ("VENTURE_INSTANCE", "VENTURE_STATE_DIR", "VENTURE_CONFIG", "VENTURE_SHARED_DIR", "VENTURE_ROLE",
         "VENTURE_LEAD_PIN")
with open(os.path.join(state, "fake-session.json"), "w") as fh:
    json.dump({"argv": sys.argv[1:], "env": {name: os.environ.get(name) for name in names},
               "exclusive_free": exclusive_free, "shared_free": shared_free, "inherited_lock_fds": inherited,
               "inherited_lead_lock_fds": inherited_lead, "inherited_session_lock_fds": inherited_session,
               "session_lock_free": session_lock_free}, fh)
subprocess.run(["venture", "lead-idle"], check=True, capture_output=True)
open(os.path.join(state, "STOP"), "w").close()
print(json.dumps({"type": "result", "subtype": "success", "num_turns": 1, "total_cost_usd": 0.01}))
'''


# A fake lead session that stays: it records its pid and sleeps, so that its wrapper can be killed under it (VEN-95).
FAKE_SLEEPER = r'''#!/usr/bin/env python3
import os, sys, time
if os.path.isdir(os.path.join(os.getcwd(), "orchestrator", "tests")):  # the real worktree: a test forgot its cwd
    sys.exit("fake claude started in the repository's own worktree")
if sys.argv[1:] == ["--version"]:  # the sandbox check asks; it is no session
    print("2.1.0 (Claude Code, fake)")
    sys.exit(0)
with open(os.path.join(os.environ["VENTURE_STATE_DIR"], "sleeper.pids"), "a") as fh:
    fh.write(f"{os.getpid()}\n")
time.sleep(90)  # the test kills it long before; this only bounds a leak
'''
HEARTBEAT = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\n$")
CYCLE_STEPS = ("update", "sandbox-check", "gate", "lead-start")  # the `venture` steps of a cycle before a session


def children_of(pid):
    """(pid, argv) of the direct children of `pid`, from /proc."""
    found = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            stat = Path(f"/proc/{entry}/stat").read_text()
            argv = Path(f"/proc/{entry}/cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if int(stat.rsplit(")", 1)[1].split()[1]) == pid:
            found.append((int(entry), [part.decode() for part in argv if part]))
    return found


def locks_held_by(pid):
    """The names of the lock files that process `pid` has open (by file name, from /proc/<pid>/fd)."""
    names = set()
    for fd in os.listdir(f"/proc/{pid}/fd"):
        try:
            names.add(os.path.basename(os.path.realpath(f"/proc/{pid}/fd/{fd}")))
        except OSError:
            pass
    return {name for name in names if name.endswith(".lock")}


class InstanceWrapperTest(unittest.TestCase):
    """ORC-35: lead-pane.sh of an instance. A temp HOME; the instance's state dir is the derived default under it
    unless a test overrides it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "claude").write_text(FAKE_SESSION)
        (bin_dir / "claude").chmod(0o755)
        add_sandbox_tools(bin_dir)
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(self.home),
                    "VENTURE_IDLE_SLEEP": "0", "VENTURE_NO_UPDATE": "1"}
        for name in ("VENTURE_ROLE", "VENTURE_INSTANCE", "VENTURE_STATE_DIR", "VENTURE_CONFIG", "VENTURE_SHARED_DIR"):
            self.env.pop(name, None)
        self.shared = self.home / ".local" / "state" / "venture-shared"

    def state_of(self, name):
        return self.home / ".local" / "state" / f"venture-{name}"

    def run_pane(self, state, prepare=True, pane=PANE, **env):
        """The wrapper once, with the instance's WAKE set so that the gate starts the fake lead at once. `pane` is the
        script to run (a copy from `logging_checkout` to see which `venture` steps ran)."""
        env = {**self.env, **env}
        if prepare:
            with mock.patch.dict(os.environ, env, clear=True):
                seed_sandbox()  # the pane runs `venture sandbox-check` each cycle: it finds a passing check
            state.mkdir(parents=True, exist_ok=True)
            (state / "WAKE").touch()
        # cwd: a temp dir, never this worktree: the fake lead must not run, or leave files, in a real worktree
        return subprocess.run(["bash", str(pane)], env=env, capture_output=True, text=True, timeout=60, cwd=self.tmp)

    def logging_checkout(self):
        """A copy of lead-pane.sh in a checkout layout of its own whose `orchestrator/bin/venture` appends the first
        argument of each call to a log and runs the real toolkit (the wrapper puts its own bin/ first on PATH, so a fake
        `venture` on PATH would never be called). Returns (the script, the log): `calls(log)` is the steps that ran."""
        bin_dir = self.tmp / "co" / "orchestrator" / "bin"
        bin_dir.mkdir(parents=True)
        pane = bin_dir.parent / "lead-pane.sh"
        shutil.copy(PANE, pane)
        log = self.tmp / "venture.calls"
        log.touch()
        real = PANE.parent / "bin" / "venture"
        (bin_dir / "venture").write_text(
            f'#!/bin/sh\necho "$1" >>{shlex.quote(str(log))}\nexec {shlex.quote(str(real))} "$@"\n')
        (bin_dir / "venture").chmod(0o755)
        return pane, log

    def calls(self, log):
        return log.read_text().split()

    def settings(self, state):
        argv = json.loads((state / "fake-session.json").read_text())["argv"]
        return json.loads(argv[argv.index("--settings") + 1])

    def test_an_instance_exports_its_names_and_dirs_to_the_lead(self):
        state = self.state_of("app")
        proc = self.run_pane(state, VENTURE_INSTANCE="app")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        record = json.loads((state / "fake-session.json").read_text())
        config = str(self.home / ".config" / "venture" / "app.toml")
        self.assertEqual(record["env"], {
            "VENTURE_INSTANCE": "app", "VENTURE_STATE_DIR": str(state), "VENTURE_CONFIG": config,
            "VENTURE_SHARED_DIR": str(self.shared), "VENTURE_ROLE": "lead",
            "VENTURE_LEAD_PIN": f"app|{state}|{config}|{self.shared}"})  # VEN-58: what the lead's venture is held to

    def test_an_instance_may_write_only_its_own_state_dir_files(self):
        state = self.state_of("app")
        self.assertEqual(self.run_pane(state, VENTURE_INSTANCE="app").returncode, 0)
        allow = self.settings(state)["permissions"]["allow"]
        for tool in ("Write", "Edit"):
            self.assertEqual([rule for rule in allow if rule.startswith(f"{tool}(")],
                             [f"{tool}(~/.local/state/venture-app/{path})" for path in LEAD_PATHS])
        self.assertEqual([rule for rule in allow if "/state/venture/" in rule], [])  # nothing of the default instance
        self.assertNotIn("Write(~/.local/state/venture-app/**)", allow)  # never the whole state dir
        self.assertIn("Bash(venture:*)", allow)

    def test_the_lead_hook_still_runs_this_checkouts_venture(self):
        state = self.state_of("app")
        self.run_pane(state, VENTURE_INSTANCE="app")
        hook = self.settings(state)["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
        self.assertTrue(hook.endswith("orchestrator/bin/venture lead-hook"))

    def test_the_session_runs_with_update_lock_held_shared(self):
        state = self.state_of("app")
        self.assertEqual(self.run_pane(state, VENTURE_INSTANCE="app").returncode, 0)
        record = json.loads((state / "fake-session.json").read_text())
        self.assertFalse(record["exclusive_free"])  # an update cannot start under a session
        self.assertTrue(record["shared_free"])  # and sessions of other instances do not wait for each other

    def test_the_session_does_not_inherit_the_update_lock(self):
        """VEN-59 (M3): only the wrapper holds update.lock; claude and what it starts do not keep it alive."""
        state = self.state_of("app")
        self.assertEqual(self.run_pane(state, VENTURE_INSTANCE="app").returncode, 0)
        self.assertEqual(json.loads((state / "fake-session.json").read_text())["inherited_lock_fds"], [])

    def start_pane_in_background(self, state, wrapper_env=None, pane=PANE, out_name="pane.out", **env):
        """The wrapper, left running: stdout goes to a file the test polls. Returns (process, stdout path).
        `wrapper_env` is for the wrapper only: the test's own `seed_sandbox` does not see it. `pane` and `out_name` are
        for a second wrapper in one test."""
        env = {**self.env, **env}
        with mock.patch.dict(os.environ, env, clear=True):
            seed_sandbox()
        state.mkdir(parents=True, exist_ok=True)
        out = self.tmp / out_name
        with open(out, "w") as sink:
            proc = subprocess.Popen(["bash", str(pane)], env={**env, **(wrapper_env or {})}, stdout=sink,
                                    stderr=subprocess.STDOUT, text=True, cwd=self.tmp, start_new_session=True)

        def stop():
            try:
                os.killpg(proc.pid, 9)  # the whole group, also what outlived a wrapper that the test killed itself
            except ProcessLookupError:
                pass
            proc.wait()

        self.addCleanup(stop)
        return proc, out

    def wait_for(self, predicate, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.1)
        return predicate()

    def first_stamp(self, heartbeat, seconds):
        """The first non-empty value of the heartbeat file, or None. The value is taken inside the poll itself: a second
        read after the poll could find a different one (or, with a write in place, an empty one), and the later
        comparison must be against a stamp that was really there."""
        seen = []

        def poll():
            if heartbeat.exists():
                text = heartbeat.read_text()
                if text.strip():
                    seen.append(text)
            return bool(seen)

        self.wait_for(poll, seconds)
        return seen[0] if seen else None

    def test_the_wrapper_does_not_ask_the_gate_while_update_lock_is_held_exclusively(self):
        """VEN-59 (S2): another instance's `venture update` holds update.lock exclusively while it tests a new commit;
        this wrapper must not ask the gate (and so start a session) before that is over. That the lock also comes
        before the HEAD check is pinned by test_update's WrapperSharedCheckoutTest, which can move a checkout's HEAD."""
        state = self.state_of("app")
        state.mkdir(parents=True)
        (state / "WAKE").touch()
        self.shared.mkdir(parents=True)
        with open(self.shared / "update.lock", "wb") as updating:
            fcntl.flock(updating, fcntl.LOCK_EX)
            proc, out = self.start_pane_in_background(state, VENTURE_INSTANCE="app")
            self.assertTrue(self.wait_for(lambda: (state / "lead-heartbeat").exists(), 20), out.read_text())
            # Best effort: a wrong order is caught only on a host fast enough to reach the gate within the 4 s window;
            # a correct wrapper never fails it.
            self.assertFalse(self.wait_for(lambda: "gate:" in out.read_text(), 4), out.read_text())
            self.assertIsNone(proc.poll())
            self.assertFalse((state / "fake-session.json").exists())
        proc.wait(timeout=30)  # the update is over: the wrapper goes on, and starts the session
        self.assertEqual(proc.returncode, 0, out.read_text())
        self.assertIn("gate: start", out.read_text())
        self.assertTrue((state / "fake-session.json").exists())

    def test_a_failing_flock_does_not_make_the_wrapper_spin(self):
        """VEN-59 (S-b): a shared lock that fails at once ends the cycle with a message and a sleep, not a hot loop of
        `venture update`. The 3 s window below is best effort: a hot loop is caught only on a host fast enough to
        repeat the message within it, and a correct wrapper never fails it."""
        real = shutil.which("flock")
        bin_dir = self.tmp / "bin"
        (bin_dir / "flock").write_text(
            f'#!/bin/sh\ncase " $* " in *" -s "*) exit 1;; esac\nexec {shlex.quote(real)} "$@"\n')
        (bin_dir / "flock").chmod(0o755)
        state = self.state_of("app")
        state.mkdir(parents=True)
        (state / "WAKE").touch()
        proc, out = self.start_pane_in_background(state, VENTURE_INSTANCE="app")
        message = "the shared update.lock was not taken"
        self.assertTrue(self.wait_for(lambda: message in out.read_text(), 20), out.read_text())
        self.assertFalse(self.wait_for(lambda: out.read_text().count(message) > 1, 3), out.read_text())
        self.assertIsNone(proc.poll())
        self.assertNotIn("gate:", out.read_text())
        self.assertFalse((state / "fake-session.json").exists())

    def test_the_heartbeat_is_rewritten_while_the_wrapper_waits_for_update_lock(self):
        """VEN-80: the wait for another instance's update is in slices (VENTURE_LOCK_POLL), and the heartbeat is
        rewritten after each, so supervision does not take a waiting wrapper for a dead one."""
        state = self.state_of("app")
        state.mkdir(parents=True)
        (state / "WAKE").touch()
        self.shared.mkdir(parents=True)
        heartbeat = state / "lead-heartbeat"
        with open(self.shared / "update.lock", "wb") as updating:
            fcntl.flock(updating, fcntl.LOCK_EX)
            proc, out = self.start_pane_in_background(state, VENTURE_INSTANCE="app", VENTURE_LOCK_POLL="1")
            # a non-empty first value, captured by the poll that found it (VEN-88, M5; VEN-95: not read again after it)
            first = self.first_stamp(heartbeat, 20)
            self.assertTrue(first, out.read_text())
            # the stamps have a resolution of one second: a rewrite shows as a different value within a few slices
            self.assertTrue(self.wait_for(lambda: heartbeat.read_text() != first, 15), out.read_text())
            self.assertIsNone(proc.poll())  # still blocked on the lock
            self.assertNotIn("gate:", out.read_text())
            self.assertFalse((state / "fake-session.json").exists())
        proc.wait(timeout=30)  # the update is over: the wrapper goes on
        self.assertEqual(proc.returncode, 0, out.read_text())
        self.assertIn("gate: start", out.read_text())

    def test_a_failing_flock_on_lead_lock_is_not_taken_for_another_wrapper(self):
        """VEN-80: `flock -n` that fails for another reason than a busy lock (exit 1: no flock, a bad fd) exits 1 with its
        own message, and a start is not refused as "another wrapper"."""
        real = shutil.which("flock")
        bin_dir = self.tmp / "bin"
        (bin_dir / "flock").write_text(
            f'#!/bin/sh\ncase " $* " in *" -n "*) exit 1;; esac\nexec {shlex.quote(real)} "$@"\n')
        (bin_dir / "flock").chmod(0o755)
        state = self.state_of("app")
        proc = self.run_pane(state, VENTURE_INSTANCE="app")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("flock failed", proc.stdout)
        self.assertIn("exit 1", proc.stdout)
        self.assertNotIn("another wrapper", proc.stdout)
        self.assertFalse((state / "fake-session.json").exists())
        self.assertFalse((state / "lead-heartbeat").exists())  # the loop never began

    def test_a_held_lead_lock_ends_the_wrapper_with_exit_zero_and_no_gate(self):
        state = self.state_of("app")
        state.mkdir(parents=True)
        with open(state / "lead.lock", "wb") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            proc = self.run_pane(state, VENTURE_INSTANCE="app")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("another wrapper", proc.stdout)
        self.assertNotIn("flock failed", proc.stdout)
        self.assertFalse((state / "fake-session.json").exists())
        self.assertFalse((state / "lead-heartbeat").exists())

    def test_the_session_does_not_inherit_the_lead_lock(self):
        """VEN-80: fd 9 (lead.lock) is closed for claude as fd 7 (update.lock) is, so a descendant that outlives the
        wrapper cannot keep the lead looking alive."""
        state = self.state_of("app")
        self.assertEqual(self.run_pane(state, VENTURE_INSTANCE="app").returncode, 0)
        record = json.loads((state / "fake-session.json").read_text())
        self.assertEqual(record["inherited_lead_lock_fds"], [])
        self.assertEqual(record["inherited_lock_fds"], [])

    def test_text_pin_both_lock_fds_are_closed_for_claude_and_lead_log(self):
        """A text pin, not a behaviour test: `venture lead-log` is the real toolkit on the right side of the pipe, so no
        fake can probe its fds. The fake session above covers claude; this pins the pipe's other end."""
        text = PANE.read_text()
        self.assertRegex(text, r"--verbose 7>&- 9>&- \| venture lead-log 7>&- 9>&-")
        self.assertEqual(len(re.findall(r"^\s*claude -p ", text, re.MULTILINE)), 1)
        # VEN-88: and the one `claude` start is under the `flock` that holds lead-session.lock for the session
        self.assertRegex(text, r'flock -n -E 75 -o "\$state/lead-session\.lock" \\\n\s+claude -p ')

    def test_the_session_holds_lead_session_lock_and_does_not_leak_it(self):
        """VEN-88 (S1): the `flock` that starts `claude` holds lead-session.lock until the session ends (and `-o` keeps
        it out of `claude`), so the next wrapper can tell a live session from none."""
        state = self.state_of("app")
        self.assertEqual(self.run_pane(state, VENTURE_INSTANCE="app").returncode, 0)
        record = json.loads((state / "fake-session.json").read_text())
        self.assertFalse(record["session_lock_free"])
        self.assertEqual(record["inherited_session_lock_fds"], [])
        with open(state / "lead-session.lock", "a") as other:  # and it is free once the session is over
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_a_session_that_outlived_its_wrapper_is_not_joined_by_a_second_one(self):
        """VEN-88 (S1): lead.lock is free when only the wrapper died, but its session (holding lead-session.lock) goes
        on: the new wrapper must not start a second lead on the same board beside it, and must not lose WAKE."""
        state = self.state_of("app")
        state.mkdir(parents=True)
        (state / "WAKE").touch()
        with open(state / "lead-session.lock", "wb") as orphan:  # what the surviving `flock` of the old session holds
            fcntl.flock(orphan, fcntl.LOCK_EX)
            proc, out = self.start_pane_in_background(state, VENTURE_INSTANCE="app", VENTURE_IDLE_SLEEP="1")
            self.assertTrue(self.wait_for(lambda: "still running" in out.read_text(), 20), out.read_text())
            self.assertNotIn("gate:", out.read_text())  # no gate was asked, so nothing was spent on one
            self.assertFalse((state / "fake-session.json").exists())
            self.assertTrue((state / "WAKE").exists())
            self.assertIsNone(proc.poll())
        proc.wait(timeout=30)  # the old session is over: the next cycle starts the session
        self.assertEqual(proc.returncode, 0, out.read_text())
        self.assertIn("gate: start", out.read_text())
        self.assertTrue((state / "fake-session.json").exists())

    def flock_log(self):
        """A `flock` first on PATH that logs its arguments and runs the real one. Returns the log's path."""
        log = self.tmp / "flock.log"
        (self.tmp / "bin" / "flock").write_text(
            f'#!/bin/sh\necho "$*" >>{shlex.quote(str(log))}\nexec {shlex.quote(shutil.which("flock"))} "$@"\n')
        (self.tmp / "bin" / "flock").chmod(0o755)
        return log

    def test_a_lock_poll_that_is_no_whole_number_of_seconds_is_60(self):
        """VEN-88 (M3): 0 would be a wait without a pause, a word or a fraction a `flock -w` that fails every turn."""
        log = self.flock_log()
        state = self.state_of("app")
        for value, expected in (("0", "60"), ("abc", "60"), ("1.5", "60"), ("-3", "60"), ("00", "60"), ("7", "7")):
            log.unlink(missing_ok=True)
            (state / "STOP").unlink(missing_ok=True)  # the fake session of the last run stopped the wrapper
            proc = self.run_pane(state, VENTURE_INSTANCE="app", VENTURE_LOCK_POLL=value)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn(f"-s -w {expected} -E 75 7", log.read_text().splitlines(), value)

    def test_the_wait_for_update_lock_ends_at_the_ceiling(self):
        """VEN-88 (M6): the ceiling of the wait (1800 s) is VENTURE_LOCK_WAIT_MAX, so a test can reach it."""
        state = self.state_of("app")
        state.mkdir(parents=True)
        (state / "WAKE").touch()
        self.shared.mkdir(parents=True)
        with open(self.shared / "update.lock", "wb") as updating:
            fcntl.flock(updating, fcntl.LOCK_EX)
            proc, out = self.start_pane_in_background(state, VENTURE_INSTANCE="app", VENTURE_LOCK_POLL="1",
                                                      VENTURE_LOCK_WAIT_MAX="3")
            self.assertTrue(self.wait_for(lambda: "not taken (busy for 3s" in out.read_text(), 20), out.read_text())
            self.assertNotIn("gate:", out.read_text())
            self.assertFalse((state / "fake-session.json").exists())
            self.assertIsNone(proc.poll())  # the cycle ends with a sleep, the wrapper goes on

    def test_the_heartbeat_goes_on_while_sandbox_check_is_slow(self):
        """VEN-88 (M4): `venture update`, `sandbox-check` and the gate may each take long, and the heartbeat is rewritten
        in the background meanwhile (supervision alarms on one older than 20 minutes)."""
        state = self.state_of("app")
        state.mkdir(parents=True)
        (state / "WAKE").touch()
        mark = self.tmp / "version-mark"
        proc, out = self.start_pane_in_background(
            state, wrapper_env={"FAKE_VERSION_MARK": str(mark), "FAKE_VERSION_SLEEP": "6", "VENTURE_PULSE_SEC": "1"},
            VENTURE_INSTANCE="app")
        heartbeat = state / "lead-heartbeat"
        self.assertTrue(self.wait_for(mark.exists, 20), out.read_text())  # inside the slow `claude --version`
        first = self.first_stamp(heartbeat, 5)  # captured by the poll that found it, not read again after it
        self.assertTrue(first, out.read_text())
        self.assertTrue(self.wait_for(lambda: heartbeat.read_text() != first, 4), out.read_text())
        self.assertNotIn("gate:", out.read_text())  # still before the gate
        proc.wait(timeout=60)
        self.assertEqual(proc.returncode, 0, out.read_text())

    def test_the_background_heartbeat_stops_with_a_killed_wrapper(self):
        """VEN-88 (M4): a pulse that outlived its wrapper would show a dead lead as alive."""
        state = self.state_of("app")
        state.mkdir(parents=True)
        (state / "WAKE").touch()
        self.shared.mkdir(parents=True)
        heartbeat = state / "lead-heartbeat"
        with open(self.shared / "update.lock", "wb") as updating:
            fcntl.flock(updating, fcntl.LOCK_EX)  # the wrapper waits here, its pulse running
            proc, out = self.start_pane_in_background(state, wrapper_env={"VENTURE_PULSE_SEC": "1"},
                                                      VENTURE_INSTANCE="app")
            self.assertTrue(self.wait_for(lambda: heartbeat.exists() and heartbeat.read_text().strip(), 20),
                            out.read_text())
            os.kill(proc.pid, 9)  # the wrapper only, not its process group
            proc.wait()
        time.sleep(2.5)  # the pulse sees the wrapper gone within a period and ends
        stamp = heartbeat.read_text()
        time.sleep(2.5)
        self.assertEqual(heartbeat.read_text(), stamp)

    def test_the_update_lock_is_free_while_the_wrapper_sleeps_between_gates(self):
        state = self.state_of("app")
        proc, out = self.start_pane_in_background(state, VENTURE_INSTANCE="app", VENTURE_IDLE_SLEEP="60")
        self.assertTrue(self.wait_for(lambda: "gate: wait" in out.read_text(), 30), out.read_text())
        with open(self.shared / "update.lock", "a") as other:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises BlockingIOError while the wrapper holds it

    def hold_orphan_lock(self, state):
        """lead-session.lock held by the test, as the surviving `flock` of an orphan session holds it, until the test
        ends."""
        state.mkdir(parents=True, exist_ok=True)
        orphan = open(state / "lead-session.lock", "wb")
        self.addCleanup(orphan.close)
        fcntl.flock(orphan, fcntl.LOCK_EX)
        return orphan

    def assert_no_cycle_steps(self, log):
        calls = self.calls(log)
        self.assertIn("instance-register", calls)  # control: the log does record what the wrapper ran
        for step in CYCLE_STEPS:
            self.assertNotIn(step, calls)

    def test_a_cycle_without_an_orphan_runs_update_before_the_gate_as_before(self):
        """VEN-95: the order of a normal cycle is unchanged (update, sandbox-check, gate, start), so the test below, that
        an orphan skips them, is not a wrapper that never ran them."""
        pane, log = self.logging_checkout()
        proc = self.run_pane(self.state_of("app"), pane=pane, VENTURE_INSTANCE="app")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        calls = self.calls(log)
        positions = [calls.index(step) for step in CYCLE_STEPS]
        self.assertEqual(positions, sorted(positions), calls)
        self.assertNotIn("earlier wrapper is still running", proc.stdout)

    def test_an_orphan_session_skips_update_sandbox_check_gate_and_start(self):
        """VEN-95: the check of lead-session.lock comes BEFORE `venture update`. Nobody holds update.lock for an orphan
        session, so an update of this wrapper's would move the checkout under it."""
        state = self.state_of("app")
        self.hold_orphan_lock(state)
        (state / "WAKE").touch()
        pane, log = self.logging_checkout()
        proc, out = self.start_pane_in_background(state, pane=pane, VENTURE_INSTANCE="app", VENTURE_IDLE_SLEEP="30")
        message = (f"== a lead session of an earlier wrapper is still running ({state}/lead-session.lock is held): "
                   "not starting another, next gate in 30s")  # one line, as before the message was split in the source
        self.assertTrue(self.wait_for(lambda: message in out.read_text(), 30), out.read_text())
        self.assert_no_cycle_steps(log)
        self.assertNotIn("== update:", out.read_text())
        self.assertFalse((state / "fake-session.json").exists())
        self.assertTrue((state / "WAKE").exists())  # a start that never happens does not consume it
        self.assertIsNone(proc.poll())

    def orphan_session(self):
        """A wrapper whose fake lead session sleeps; the wrapper (only it, not its process group) is killed once the
        session runs. Returns (state, the session's pid). Whatever is left is killed at cleanup."""
        (self.tmp / "bin" / "claude").write_text(FAKE_SLEEPER)
        state = self.state_of("app")
        state.mkdir(parents=True)
        (state / "WAKE").touch()
        proc, out = self.start_pane_in_background(state, VENTURE_INSTANCE="app")
        pids = state / "sleeper.pids"
        self.assertTrue(self.wait_for(pids.exists, 30), out.read_text())
        self.assertTrue(self.wait_for(lambda: pids.read_text().strip(), 5), out.read_text())
        pid = int(pids.read_text().split()[0])

        def kill_session():
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass

        self.addCleanup(kill_session)
        os.kill(proc.pid, 9)
        proc.wait()
        return state, pid

    def test_a_session_outlives_a_killed_wrapper_holding_only_lead_session_lock(self):
        """VEN-95 (F6), end to end: the wrapper is killed under its running session. lead.lock and update.lock are free
        (only the wrapper held them), lead-session.lock is held by the `flock` that started the session, and a second
        wrapper starts no second session beside it."""
        state, pid = self.orphan_session()
        os.kill(pid, 0)  # the session is alive: the kill did not reach it
        with open(state / "lead-session.lock", "a") as probe:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for lock in (state / "lead.lock", self.shared / "update.lock"):
            with open(lock, "a") as probe:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises BlockingIOError if something still holds it

        (state / "WAKE").touch()
        pane, log = self.logging_checkout()
        second, out = self.start_pane_in_background(state, pane=pane, out_name="second.out", VENTURE_INSTANCE="app",
                                                    VENTURE_IDLE_SLEEP="30")
        self.assertTrue(self.wait_for(lambda: "earlier wrapper is still running" in out.read_text(), 30),
                        out.read_text())
        self.assert_no_cycle_steps(log)
        self.assertEqual((state / "sleeper.pids").read_text().split(), [str(pid)])  # no second session was started
        self.assertTrue((state / "WAKE").exists())
        self.assertIsNone(second.poll())
        os.kill(pid, 0)  # and the first one still runs

    def sleep_child(self, wrapper):
        """The `sleep 30` of the wrapper's idle sleep, once it runs: (pid, argv) or None."""
        return next((child for child in children_of(wrapper.pid) if child[1][:1] == ["sleep"]), None)

    def test_the_update_lock_is_held_shared_through_the_orphan_sleep_by_the_wrapper_only(self):
        """VEN-95: no update of any instance moves the checkout under an orphan session: the wrapper keeps its shared
        update.lock through the idle sleep, and the `sleep` itself does not inherit it (a killed wrapper frees it)."""
        state = self.state_of("app")
        self.hold_orphan_lock(state)
        proc, out = self.start_pane_in_background(state, VENTURE_INSTANCE="app", VENTURE_IDLE_SLEEP="30")
        self.assertTrue(self.wait_for(lambda: self.sleep_child(proc), 30), out.read_text())
        sleeper_pid, argv = self.sleep_child(proc)
        self.assertEqual(argv, ["sleep", "30"])
        with open(self.shared / "update.lock", "a") as probe:
            with self.assertRaises(BlockingIOError):  # an update (exclusive, no wait) finds it busy
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)  # a neighbour's session is no obstacle
        self.assertIn("update.lock", locks_held_by(proc.pid))
        self.assertNotIn("update.lock", locks_held_by(sleeper_pid))
        os.kill(proc.pid, 9)  # the wrapper only: its `sleep` goes on
        proc.wait()
        os.kill(sleeper_pid, 0)
        with open(self.shared / "update.lock", "a") as probe:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # nothing that is left holds it

    def test_a_failing_flock_on_lead_session_lock_is_no_orphan_and_lets_go_of_update_lock(self):
        """VEN-95: any exit but 75 of the check is no known session: the message names the exit, no update, gate or start
        runs, and update.lock is let go before the sleep (nothing is held off)."""
        real = shutil.which("flock")
        (self.tmp / "bin" / "flock").write_text(
            f'#!/bin/sh\ncase "$*" in *lead-session.lock*) exit 2;; esac\nexec {shlex.quote(real)} "$@"\n')
        (self.tmp / "bin" / "flock").chmod(0o755)
        state = self.state_of("app")
        state.mkdir(parents=True)
        (state / "WAKE").touch()
        pane, log = self.logging_checkout()
        proc, out = self.start_pane_in_background(state, pane=pane, VENTURE_INSTANCE="app", VENTURE_IDLE_SLEEP="30")
        message = (f"== flock failed (exit 2) on {state}/lead-session.lock: not starting a session, next gate in 30s")
        self.assertTrue(self.wait_for(lambda: message in out.read_text(), 30), out.read_text())
        self.assertTrue(self.wait_for(lambda: self.sleep_child(proc), 10), out.read_text())  # asleep
        self.assert_no_cycle_steps(log)
        self.assertNotIn("earlier wrapper is still running", out.read_text())
        self.assertFalse((state / "fake-session.json").exists())
        self.assertNotIn("update.lock", locks_held_by(proc.pid))
        with open(self.shared / "update.lock", "a") as probe:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # free: an update may run meanwhile

    def test_the_heartbeat_is_replaced_by_a_rename_not_rewritten_in_place(self):
        """VEN-95: a beat is written to a file of its own and moved over lead-heartbeat, so a reader never finds it empty
        and two writers (the loop and the pulse) never truncate each other's. A write in place keeps the inode."""
        state = self.state_of("app")
        state.mkdir(parents=True)
        (state / "WAKE").touch()
        self.shared.mkdir(parents=True)
        heartbeat = state / "lead-heartbeat"
        reads = []
        with open(self.shared / "update.lock", "wb") as updating:
            fcntl.flock(updating, fcntl.LOCK_EX)  # the wrapper waits here, its loop and its pulse writing beats
            proc, out = self.start_pane_in_background(state, wrapper_env={"VENTURE_PULSE_SEC": "1"},
                                                      VENTURE_INSTANCE="app", VENTURE_LOCK_POLL="1")
            self.assertTrue(self.wait_for(heartbeat.exists, 20), out.read_text())
            first_inode = os.stat(heartbeat).st_ino

            def replaced():
                reads.append(heartbeat.read_text())
                return os.stat(heartbeat).st_ino != first_inode

            self.assertTrue(self.wait_for(replaced, 15), out.read_text())
            self.assertIsNone(proc.poll())  # still blocked on the lock
        proc.wait(timeout=30)  # the update is over: the wrapper goes on and ends
        self.assertEqual(proc.returncode, 0, out.read_text())
        self.assertGreater(len(reads), 1)
        for read in reads + [heartbeat.read_text()]:
            self.assertRegex(read, HEARTBEAT)  # never empty, never half a stamp
        self.assertEqual(sorted(path.name for path in state.glob(".lead-heartbeat.*")), [])  # no temp file is left

    def test_a_term_during_the_pulses_date_leaves_no_temp_file(self):
        """VEN-106: bash runs a trap only after the foreground command, so a TERM that comes while `date` writes the
        pulse's temp file skips the `mv` and the `rm -f` of `beat`. The fake `date` is slow only for the pulse (its
        parent's parent is the wrapper, whose pid the test records), so the TERM comes inside `date` every time."""
        real = shutil.which("date")
        fake = self.tmp / "bin" / "date"
        fake.write_text(
            "#!/bin/sh\n"
            f"{shlex.quote(real)} \"$@\"\n"
            'slow="$VENTURE_STATE_DIR/slow-parent"\n'
            "parent=$(sed -n 's/^PPid:[[:space:]]*//p' /proc/$PPID/status)\n"
            'if [ -f "$slow" ] && [ "$parent" = "$(cat "$slow")" ]; then\n'
            '  touch "$VENTURE_STATE_DIR/date-is-slow"\n'
            "  sleep 5\n"
            "fi\n")
        fake.chmod(0o755)
        state = self.state_of("app")
        state.mkdir(parents=True)
        (state / "WAKE").touch()
        self.shared.mkdir(parents=True)
        with open(self.shared / "update.lock", "wb") as updating:
            fcntl.flock(updating, fcntl.LOCK_EX)  # the wrapper waits here, its pulse writing beats
            proc, out = self.start_pane_in_background(state, wrapper_env={"VENTURE_PULSE_SEC": "1"},
                                                      VENTURE_INSTANCE="app", VENTURE_LOCK_POLL="1")
            self.assertTrue(self.wait_for((state / "lead-heartbeat").exists, 20), out.read_text())
            (state / "slow-parent").write_text(str(proc.pid))  # from now on the pulse's `date` takes 5 seconds
            self.assertTrue(self.wait_for((state / "date-is-slow").exists, 20), out.read_text())
            pulse = next((pid for pid, argv in children_of(proc.pid) if argv[:1] == ["bash"]), None)
            self.assertIsNotNone(pulse, children_of(proc.pid))
            self.assertTrue((state / f".lead-heartbeat.{pulse}").exists())  # control: the TERM is inside `date`
            os.kill(pulse, signal.SIGTERM)
            self.assertTrue(self.wait_for(lambda: not Path(f"/proc/{pulse}").exists(), 15), out.read_text())
            self.assertTrue(self.wait_for(lambda: not list(state.glob(".lead-heartbeat.*")), 5),
                            sorted(path.name for path in state.glob(".lead-heartbeat.*")))

    def test_text_pin_the_pulse_sets_its_sleeper_before_its_trap_and_loop(self):
        """VEN-95 (F7), a text pin: the pulse's stdio is /dev/null, so an "unbound variable" of a TERM that comes before
        the first `sleep` could not be seen from outside. Under `set -u` the trap would fail without `sleeper=`."""
        text = PANE.read_text()
        pulse = text[text.index("pulse_start() {"):]
        assigned = re.search(r"^\s*sleeper=(\s|$)", pulse, re.MULTILINE)
        self.assertIsNotNone(assigned)
        self.assertLess(assigned.start(), pulse.index("trap '"))
        self.assertLess(assigned.start(), pulse.index("while true; do"))
        self.assertIn('kill "$sleeper"', pulse)  # control: the trap that needs it is in that function

    def test_text_pin_the_orphan_messages_are_split_over_lines_of_at_most_120_columns(self):
        """VEN-95: the two messages are split in the source (the printed line is one, see the orphan test above)."""
        lines = [line for line in PANE.read_text().splitlines()
                 if "earlier wrapper is still running" in line or "flock failed (exit $session_rc)" in line]
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertLessEqual(len(line), 120, line)
            self.assertTrue(line.endswith("\\"), line)  # the message goes on in the next line

    def test_the_instance_registers_itself_in_the_shared_dir(self):
        state = self.state_of("app")
        self.assertEqual(self.run_pane(state, VENTURE_INSTANCE="app").returncode, 0)
        registry = json.loads((self.shared / "instances.json").read_text())
        self.assertEqual(list(registry), ["app"])
        self.assertEqual(registry["app"]["state"], str(state))

    def test_nothing_is_written_under_the_default_instances_names(self):
        self.assertEqual(self.run_pane(self.state_of("app"), VENTURE_INSTANCE="app").returncode, 0)
        self.assertFalse((self.home / ".local" / "state" / "venture").exists())
        for name in ("lead.lock", "lead-heartbeat", "runs.csv"):
            self.assertTrue((self.state_of("app") / name).exists(), name)

    def test_without_instance_variables_the_default_instance_keeps_its_legacy_names(self):
        """VEN-59 (S3): only HOME is set: lead.lock, the lead's write rules and the registry entry are the old ones,
        and no `venture-<name>` directory appears (the shared dir `venture-shared` is the one that may)."""
        state = self.home / ".local" / "state" / "venture"
        proc = self.run_pane(state)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((state / "lead.lock").exists())
        allow = self.settings(state)["permissions"]["allow"]
        for tool in ("Write", "Edit"):
            self.assertEqual([rule for rule in allow if rule.startswith(f"{tool}(")],
                             [f"{tool}(~/.local/state/venture/{path})" for path in LEAD_PATHS])
        registry = json.loads((self.shared / "instances.json").read_text())
        self.assertEqual(list(registry), ["venture"])
        self.assertEqual(registry["venture"]["state"], str(state))
        self.assertEqual(sorted(p.name for p in (self.home / ".local" / "state").iterdir()),
                         ["venture", "venture-shared"])
        with open(state / "lead.lock", "wb") as held:  # and that file is the one that keeps a second wrapper out
            fcntl.flock(held, fcntl.LOCK_EX)
            again = self.run_pane(state)
        self.assertIn("another wrapper", again.stdout)

    def test_two_instances_hold_their_own_lead_lock(self):
        for name in ("alpha", "beta"):
            (self.state_of(name)).mkdir(parents=True)
        with open(self.state_of("alpha") / "lead.lock", "wb") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            proc = self.run_pane(self.state_of("beta"), VENTURE_INSTANCE="beta")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("another wrapper", proc.stdout)
        self.assertTrue((self.state_of("beta") / "fake-session.json").exists())
        with open(self.state_of("beta") / "lead.lock", "wb") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            proc = self.run_pane(self.state_of("beta"), VENTURE_INSTANCE="beta")
        self.assertIn("another wrapper", proc.stdout)

    def test_a_state_dir_outside_home_gets_absolute_rules_and_valid_settings(self):
        state = self.tmp / "outside" / "st"
        proc = self.run_pane(state, VENTURE_STATE_DIR=str(state))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        settings = self.settings(state)  # json.loads: a path in a rule did not break the document
        allow = settings["permissions"]["allow"]
        for tool in ("Write", "Edit"):
            self.assertEqual([rule for rule in allow if rule.startswith(f"{tool}(")],
                             [f"{tool}(/{state}/{path})" for path in LEAD_PATHS])
        self.assertTrue(all(rule.startswith(("Write(//", "Edit(//")) for rule in allow if rule.startswith(("Write(", "Edit("))))
        self.assertEqual(json.loads((state / "fake-session.json").read_text())["env"]["VENTURE_STATE_DIR"], str(state))

    def test_a_bad_instance_stops_before_any_lock_or_state(self):
        for name in ("shared", "_x"):
            proc = self.run_pane(self.tmp / "unused", prepare=False, VENTURE_INSTANCE=name)
            self.assertEqual(proc.returncode, 1, name)
            self.assertIn("venture paths failed", proc.stdout, name)
            self.assertEqual(list(self.tmp.rglob("lead.lock")), [], name)
            self.assertFalse((self.home / ".local").exists(), name)  # not even a state dir
            self.assertFalse((self.tmp / "unused" / "fake-session.json").exists(), name)

    def overlapping_peer(self):
        """Instance `alpha` registered with the repo that `app` lists too."""
        app = self.tmp / "app"
        app.mkdir()
        cfg = self.home / ".config" / "venture"
        cfg.mkdir(parents=True)
        (cfg / "alpha.toml").write_text(f'[repos]\n"acme/app" = "{app}"\n')
        (cfg / "app.toml").write_text(f'[repos]\n"acme/app" = "{app}"\n')
        with mock.patch.dict(os.environ, {**self.env, "VENTURE_INSTANCE": "alpha"}, clear=True):
            self.assertTrue(lead.cmd_instance_register(load_config())["ok"])

    def test_an_overlap_with_another_instance_refuses_the_start(self):
        self.overlapping_peer()
        registry = (self.shared / "instances.json").read_bytes()
        state = self.state_of("app")
        proc = self.run_pane(state, VENTURE_INSTANCE="app")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("refused", proc.stdout)
        self.assertIn("overlap", proc.stdout)
        self.assertIn("'alpha'", proc.stdout)
        self.assertFalse((state / "fake-session.json").exists())  # no lead started
        self.assertFalse((state / "runs.csv").exists())  # no gate was asked
        self.assertFalse((state / "lead-heartbeat").exists())  # and the loop never began
        self.assertEqual((self.shared / "instances.json").read_bytes(), registry)  # the refused one is not recorded

    def test_the_same_instance_may_start_again_after_a_refusal_is_fixed(self):
        self.overlapping_peer()
        state = self.state_of("app")
        self.assertEqual(self.run_pane(state, VENTURE_INSTANCE="app").returncode, 1)
        (self.home / ".config" / "venture" / "app.toml").write_text("")  # the repo is dropped from app's config
        proc = self.run_pane(state, VENTURE_INSTANCE="app")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue((state / "fake-session.json").exists())


class VentureToolkitPythonPathTest(unittest.TestCase):
    """VEN-60: `orchestrator/bin/venture` sets PYTHONPATH to its own checkout and drops an inherited one. The lead can
    write files under its state dir and run `venture`; an inherited PYTHONPATH there with a `sitecustomize.py` would run
    the lead's code inside the toolkit, before any role check."""

    VENTURE = Path(__file__).resolve().parents[1] / "bin" / "venture"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.evil, self.work = self.dir / "evil", self.dir / "work"
        self.evil.mkdir()
        self.work.mkdir()
        self.marker = self.dir / "marker"
        (self.evil / "sitecustomize.py").write_text(f"open({str(self.marker)!r}, 'w').close()\n")
        # a worktree's own, older orchestrator/ in the cwd: only -P keeps `python3 -m orchestrator` from importing it
        self.cwd_marker = self.dir / "cwd-marker"
        (self.work / "orchestrator").mkdir()
        (self.work / "orchestrator" / "__init__.py").write_text(f"open({str(self.cwd_marker)!r}, 'w').close()\n")
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("VENTURE_", "HERDR_")) and key != "PYTHONPATH"}
        self.env.update(HOME=str(self.dir), VENTURE_STATE_DIR=str(self.dir / "state"), PYTHONPATH=str(self.evil))

    def test_the_marker_mechanism_works_for_a_plain_python(self):
        """Control: with the inherited PYTHONPATH honoured, the sitecustomize does run, so the test below can fail."""
        subprocess.run(["python3", "-P", "-c", "pass"], cwd=self.work, env=self.env, check=True)
        self.assertTrue(self.marker.exists())

    def test_an_inherited_pythonpath_is_not_imported_from(self):
        proc = subprocess.run([str(self.VENTURE), "paths", "--get", "instance"], cwd=self.work, env=self.env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual((proc.returncode, proc.stdout), (0, "venture\n"), proc.stderr)
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.cwd_marker.exists())  # and the cwd's orchestrator/ is not imported either (-P)

    def test_the_cwd_orchestrator_would_be_imported_without_p(self):
        """Control: without -P, `python3 -m orchestrator` takes the cwd's package, so the assertion above can fail."""
        subprocess.run(["python3", "-m", "orchestrator"], cwd=self.work, env={**self.env, "PYTHONPATH": ""},
                       capture_output=True, timeout=60)
        self.assertTrue(self.cwd_marker.exists())


if __name__ == "__main__":
    unittest.main()
