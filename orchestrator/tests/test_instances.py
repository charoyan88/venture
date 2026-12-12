"""ORC-35: two instances (`alpha`, `beta`) in ONE home. Each has its own repo with its own origin, its own config file
and its own state dir (the derived default, ~/.local/state/venture-<name>: VENTURE_STATE_DIR is never set here), and
the same fake herdr and fake claude programs. A snapshot of the whole home before and after each phase of an
instance tells which files that instance wrote: they must be its own, plus the few shared files, and nothing else.
The usage-limit pause is the one thing that crosses over, on purpose."""

import contextlib
import hashlib
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from orchestrator import board, instance, lead, merge, selfupdate
from orchestrator.config import load_config
from orchestrator.tests.test_lead import FAKE_HERDR
from orchestrator.tests.test_runner import FAKE_CLAUDE, GIT_ENV, git, seed_sandbox

SHARED = ".local/state/venture-shared"
# The only files two instances may both write (relative to the home). Short-lived `<name>.<pid>.tmp` files of
# lead._write_json are gone by the time a phase ends.
SHARED_FILES = {f"{SHARED}/{name}" for name in ("pause.json", "pause.lock", "instances.json", "instances.lock",
                                                "update.lock", "herdr-server.lock")}
FAR = "2100-01-01T00:00:00+00:00"  # the fake claude's limit reset, epoch 4102444800


def snapshot(root: Path) -> dict[str, tuple]:
    """relative path -> (size, mtime_ns, sha1) of every file under root, symlinks by their target."""
    found = {}
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in files:
            path = Path(base, name)
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                found[str(path.relative_to(root))] = ("link", os.readlink(path))
            else:
                found[str(path.relative_to(root))] = (info.st_size, info.st_mtime_ns,
                                                      hashlib.sha1(path.read_bytes()).hexdigest())
    return found


def written(before: dict, after: dict) -> set[str]:
    """Created, changed or removed between two snapshots."""
    return {p for p in after if before.get(p) != after[p]} | {p for p in before if p not in after}


class World:
    NAMES = ("alpha", "beta")
    REFS = {"alpha": "VEN-14", "beta": "VEN-21"}

    def start(self):
        tmp = tempfile.TemporaryDirectory()
        self.tmp = tmp
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.aux = self.root / "aux"  # everything that is not the operator's home: programs, repos, fake logs
        self.home.mkdir()
        bin_dir = self.aux / "bin"
        bin_dir.mkdir(parents=True)
        for name, body in (("herdr", FAKE_HERDR), ("claude", FAKE_CLAUDE)):
            (bin_dir / name).write_text(body)
            (bin_dir / name).chmod(0o755)
        self.patcher = mock.patch.dict(os.environ, {
            **GIT_ENV, "HOME": str(self.home), "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_MODE": "commit"})
        self.patcher.start()
        for name in ("VENTURE_INSTANCE", "VENTURE_STATE_DIR", "VENTURE_CONFIG", "VENTURE_SHARED_DIR", "VENTURE_ROLE",
                     "VENTURE_NO_UPDATE"):
            os.environ.pop(name, None)
        self.changed = {n: set() for n in self.NAMES}
        self.slug, self.repo, self.config_file, self.prs_file = {}, {}, {}, {}
        self.spec = self.aux / "spec.md"
        self.spec.write_text("Do the thing.")
        for n in self.NAMES:
            self.make_instance(n)
        for n in self.NAMES:
            with self.as_instance(n, measure=False):
                seed_sandbox()  # a passing sandbox check for the fake claude, in this instance's state dir

    def stop(self):
        self.patcher.stop()
        self.tmp.cleanup()

    def git(self, *args, cwd):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def make_instance(self, n):
        base = self.aux / n
        base.mkdir()
        origin, seed, repo = base / "origin.git", base / "seed", base / "repo"
        self.git("init", "-q", "--bare", "-b", "main", str(origin), cwd=base)
        self.git("clone", "-q", str(origin), str(seed), cwd=base)
        (seed / "README").write_text(f"{n}\n")
        git(seed, "add", "README")
        git(seed, "commit", "-qm", "seed")
        git(seed, "push", "-q", "origin", "HEAD:main")
        self.git("clone", "-q", str(origin), str(repo), cwd=base)
        self.slug[n], self.repo[n] = f"acme/{n}-app", repo
        cfg = self.home / ".config" / "venture" / f"{n}.toml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(f'[repos]\n"{self.slug[n]}" = "{repo}"\n\n[limits]\ntask_timeout_min = 1\nmax_turns = 5\n'
                       f'worker_view = "stream"\n\n[automerge]\nenabled = true\n')
        self.config_file[n] = cfg
        prs = base / "prs.json"
        prs.write_text(json.dumps({self.slug[n]: []}))
        self.prs_file[n] = prs

    def state(self, n) -> Path:
        return self.home / ".local" / "state" / f"venture-{n}"

    @property
    def shared(self) -> Path:
        return self.home / ".local" / "state" / "venture-shared"

    def env_of(self, n):
        base = self.aux / n
        return {"VENTURE_INSTANCE": n, "HERDR_LOG": str(base / "herdr.jsonl"), "HERDR_ALIVE": str(base / "alive"),
                "FAKE_RECORD": str(base / "claude.json"), "HERDR_WORKSPACE_ID": f"w_{n}"}

    @contextlib.contextmanager
    def as_instance(self, n, measure=True):
        """The environment of instance `n` (only VENTURE_INSTANCE: its state dir, config and shared dir are derived);
        yields the Config its own file gives. What it wrote to the home is added to self.changed[n]."""
        before = snapshot(self.home) if measure else None
        with mock.patch.dict(os.environ, self.env_of(n)):
            yield load_config()
        if measure:
            self.changed[n] |= written(before, snapshot(self.home))

    def herdr_calls(self, n):
        log = self.aux / n / "herdr.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def worker_run(self, config, ref, mode="commit"):
        with mock.patch.dict(os.environ, {"FAKE_MODE": mode}), contextlib.redirect_stdout(io.StringIO()) as out:
            lead.cmd_worker_run(config, ref)
        return out.getvalue()

    # --- the phases -------------------------------------------------------------------------------------------

    def prepare(self, n, config, ref=None):
        ref = ref or self.REFS[n]
        return lead.cmd_branch(config, ref, "Smoke: add line", self.slug[n], "", prs_file=self.prs_file[n])

    def phase_one(self, n):
        """board, registry, branch, spawn."""
        ref = self.REFS[n]
        out = {}
        with self.as_instance(n) as config:
            board.cmd_init(config, 1)
            out["register"] = lead.cmd_instance_register(config)
            out["branch"] = self.prepare(n, config)
            out["spawn"] = lead.cmd_spawn(config, ref, self.spec)
        return out

    def phase_two(self, n):
        """worker run, finish, gate, lead session, plan, merge, update."""
        ref = self.REFS[n]
        out = {}
        with self.as_instance(n) as config:
            self.worker_run(config, ref)
            out["record"] = json.loads(Path(os.environ["FAKE_RECORD"]).read_text())
            out["wait"] = lead.cmd_wait(config, ref)
            out["finish"] = lead.cmd_finish(config, ref, "Review")
            out["gate_quiet"] = lead.cmd_gate(config)
            (lead.state_dir() / "WAKE").touch()
            out["gate_wake"] = lead.cmd_gate(config)
            lead.cmd_lead_start(config)
            Path(instance.paths()["journal"]).write_text(f"# journal of {n}\n\n## Handoff\n{ref} waits\n")
            out["gate_handoff"] = lead.cmd_gate(config)
            lead.cmd_lead_idle(config)
            out["journal"] = Path(instance.paths()["journal"]).read_text()
            row = {"ref": "VEN-31" if n == "alpha" else "VEN-41", "title": "next", "repo": self.slug[n],
                   "zone": "a", "depends_on": "", "pr": ""}
            board_file = self.aux / n / "board.json"
            board_file.write_text(json.dumps({"ready": [row], "review": []}))
            out["plan"] = lead.cmd_plan(config, board_file, self.prs_file[n])
            # the merge state: what `venture merge` leaves for a task with review GO when gh is not there
            lead._merge_state(ref, repo=str(self.repo[n]), branch=f"task/{ref}-smoke-add-line",
                              pr=f"https://github.com/{self.slug[n]}/pull/1", go={"diff_id": "d"})
            with mock.patch.object(lead, "_gh_ready", return_value=False):
                out["merge"] = merge.cmd_merge(config, ref)
            out["update"] = selfupdate.cmd_update(config, self.repo[n])
        return out


class TwoInstanceFlowTest(unittest.TestCase):
    """Both instances run the whole lead cycle; the files they wrote are compared afterwards."""

    @classmethod
    def setUpClass(cls):
        cls.world = World()
        cls.world.start()
        cls.addClassCleanup(cls.world.stop)
        w = cls.world
        cls.one = {n: w.phase_one(n) for n in w.NAMES}
        # both workers are in their own registry now: what alpha holds must not be in beta's, and the reverse
        cls.registry_between = {n: json.loads((w.state(n) / "workers.json").read_text()) for n in w.NAMES}
        cls.two = {n: w.phase_two(n) for n in w.NAMES}

    # --- the cycle itself works in each instance ---------------------------------------------------------------

    def test_each_instance_ran_its_cycle(self):
        for n in self.world.NAMES:
            one, two = self.one[n], self.two[n]
            self.assertTrue(one["register"]["ok"], one["register"])
            self.assertEqual(one["branch"]["status"], "prepared", n)
            self.assertEqual((one["spawn"]["status"], one["spawn"]["pane"]), ("running", "w9:p7"), n)
            self.assertEqual(two["wait"]["status"], "COMPLETE", n)
            self.assertTrue(two["finish"]["finished"], n)
            self.assertEqual(two["gate_quiet"]["decision"], "wait", n)
            self.assertEqual((two["gate_wake"]["decision"], two["gate_wake"]["signal"]), ("start", "wake"), n)
            self.assertEqual((two["gate_handoff"]["decision"], two["gate_handoff"]["signal"]), ("start", "handoff"), n)
            self.assertEqual([row["ref"] for row in two["plan"]["take"]], ["VEN-31" if n == "alpha" else "VEN-41"], n)
            self.assertEqual((two["merge"]["ok"], two["merge"]["reason"]), (False, "no_gh"), n)
            self.assertEqual((two["update"]["action"], two["update"]["restart"]), (selfupdate.NONE, False), n)

    # --- (a) what both instances wrote ---------------------------------------------------------------------------

    def test_the_files_both_instances_wrote_are_only_the_shared_ones(self):
        both = self.world.changed["alpha"] & self.world.changed["beta"]
        self.assertTrue(both, "both instances registered and updated: they share at least instances.json")
        self.assertLessEqual(both, SHARED_FILES, sorted(both - SHARED_FILES))

    def test_every_file_an_instance_wrote_is_in_its_own_state_dir_or_the_shared_one(self):
        for n in self.world.NAMES:
            own = f".local/state/venture-{n}/"
            stray = sorted(p for p in self.world.changed[n] if not p.startswith(own) and p not in SHARED_FILES)
            self.assertEqual(stray, [], n)
            self.assertGreater(len([p for p in self.world.changed[n] if p.startswith(own)]), 10, n)

    def test_nobody_wrote_the_default_instances_names(self):
        self.assertFalse((self.world.home / ".local" / "state" / "venture").exists())
        self.assertFalse((self.world.home / ".config" / "venture" / "orchestrator.toml").exists())
        for n in self.world.NAMES:
            self.assertFalse(any(p.startswith(".local/state/venture/") for p in self.world.changed[n]), n)

    def test_the_configs_were_only_read(self):
        for n in self.world.NAMES:
            self.assertFalse(any(p.startswith(".config/") for p in self.world.changed[n]), n)

    def test_the_shared_dir_holds_the_registry_and_the_update_lock_but_no_pause(self):
        names = {p.name for p in self.world.shared.iterdir()}
        self.assertEqual(names, {"instances.json", "instances.lock", "update.lock"})
        registry = json.loads((self.world.shared / "instances.json").read_text())
        self.assertEqual(sorted(registry), ["alpha", "beta"])
        for n in self.world.NAMES:
            self.assertEqual(registry[n]["state"], str(self.world.state(n)))
            self.assertEqual(registry[n]["config"], str(self.world.config_file[n]))
            self.assertEqual(list(registry[n]["repos"]), [self.world.slug[n]])
            self.assertEqual(registry[n]["board"], "files:" + os.path.realpath(self.world.state(n) / "board"))
        self.assertNotEqual(registry["alpha"]["board"], registry["beta"]["board"])

    # --- (b) the state of each instance is in its own dir ----------------------------------------------------------

    def test_registry_gate_journal_merge_and_board_are_under_the_instances_own_state(self):
        for n in self.world.NAMES:
            state = self.world.state(n)
            for name in ("workers.json", "clones.json", "gate.json", "runs.csv", "merge.json", "lead-journal.md",
                         "lead-session.json", "sandbox-check.json", "state.lock"):
                self.assertTrue((state / name).is_file(), f"{n}: {name}")
            self.assertTrue((state / "board" / ".git").exists() or (state / "board").is_dir(), n)
            self.assertTrue((state / "worktrees").is_dir(), n)

    def test_logs_are_under_the_instances_own_state(self):
        for n in self.world.NAMES:
            ref = self.world.REFS[n]
            logs = self.world.state(n) / "logs"
            self.assertTrue(any(logs.glob(f"{ref}/*/run.json")), n)
            self.assertTrue((logs / "runs.csv").is_file(), n)  # the per-run table of report.py
            other = next(m for m in self.world.NAMES if m != n)
            self.assertFalse((self.world.state(other) / "logs" / ref).exists(), n)

    def test_the_journal_path_from_paths_is_the_file_the_lead_toolkit_edits(self):
        for n in self.world.NAMES:
            self.assertEqual(self.two[n]["journal"].count("(closed "), 1, n)  # lead-idle closed the handoff there
            self.assertTrue(self.two[n]["journal"].startswith(f"# journal of {n}"))

    def test_gate_memory_names_only_the_instances_own_repo(self):
        for n in self.world.NAMES:
            gate = json.loads((self.world.state(n) / "gate.json").read_text())
            self.assertEqual(list(gate["main"]), [self.world.slug[n]], n)

    def test_each_instances_run_log_and_merge_state_name_only_its_own_ref(self):
        for n in self.world.NAMES:
            ref, other = self.world.REFS[n], self.world.REFS[next(m for m in self.world.NAMES if m != n)]
            runs = (self.world.state(n) / "runs.csv").read_text()
            self.assertIn(ref, runs)
            self.assertNotIn(other, runs)
            self.assertEqual(list(json.loads((self.world.state(n) / "merge.json").read_text())), [ref], n)

    # --- (c) worktrees ---------------------------------------------------------------------------------------------

    def test_the_two_worktree_roots_differ_and_the_clone_is_under_its_own(self):
        a, b = (self.world.state(n) / "worktrees" for n in ("alpha", "beta"))
        self.assertNotEqual(a, b)
        for n, own, other in (("alpha", a, b), ("beta", b, a)):
            clone = Path(self.one[n]["branch"]["clone"])
            self.assertTrue(clone.is_relative_to(own.resolve()), (n, clone))
            self.assertFalse(clone.is_relative_to(other.resolve()), (n, clone))
            self.assertTrue(clone.name.startswith(self.world.REFS[n]), n)

    def test_a_clone_never_appears_under_the_other_instances_worktrees(self):
        for n in self.world.NAMES:
            other = next(m for m in self.world.NAMES if m != n)
            leftovers = [p.name for p in (self.world.state(other) / "worktrees").iterdir()]
            self.assertFalse([name for name in leftovers if name.startswith(self.world.REFS[n])], (n, leftovers))

    # --- (d) registries --------------------------------------------------------------------------------------------

    def test_beta_registry_does_not_hold_alphas_worker_and_the_reverse(self):
        alpha, beta = self.registry_between["alpha"]["workers"], self.registry_between["beta"]["workers"]
        self.assertEqual(list(alpha), ["VEN-14"])
        self.assertEqual(list(beta), ["VEN-21"])
        self.assertEqual(alpha["VEN-14"]["repo"], str(self.world.repo["alpha"].resolve()))
        self.assertEqual(beta["VEN-21"]["repo"], str(self.world.repo["beta"].resolve()))

    # --- processes and tabs ----------------------------------------------------------------------------------------

    def test_the_worker_process_got_none_of_the_instance_variables(self):
        for n in self.world.NAMES:
            record = self.two[n]["record"]
            for name in ("VENTURE_INSTANCE", "VENTURE_STATE_DIR", "VENTURE_CONFIG", "VENTURE_SHARED_DIR",
                         "VENTURE_ROLE"):
                self.assertNotIn(name, record["env"], (n, name))
            self.assertTrue(Path(record["cwd"]).is_relative_to((self.world.state(n) / "worktrees").resolve()), n)

    def test_each_instances_tab_got_its_own_instance_and_workspace(self):
        for n in self.world.NAMES:
            create, run = self.world.herdr_calls(n)[:2]
            self.assertEqual((create[:2], run[:2]), (["tab", "create"], ["pane", "run"]), n)
            self.assertEqual(create[create.index("--workspace") + 1], f"w_{n}")
            envs = [create[i + 1] for i, arg in enumerate(create) if arg == "--env"]
            self.assertIn(f"VENTURE_INSTANCE={n}", envs)
            self.assertIn(f"VENTURE_STATE_DIR={self.world.state(n)}", envs)
            self.assertIn(f"VENTURE_CONFIG={self.world.config_file[n]}", envs)
            self.assertIn(f"VENTURE_SHARED_DIR={self.world.shared}", envs)

    def test_the_two_herdr_logs_are_separate(self):
        self.assertTrue(self.world.herdr_calls("alpha"))
        self.assertTrue(self.world.herdr_calls("beta"))
        for n in self.world.NAMES:
            other = next(m for m in self.world.NAMES if m != n)
            self.assertFalse(any(f"w_{other}" in call for call in self.world.herdr_calls(n)), n)


class SameRefTest(unittest.TestCase):
    """Task numbers are per board: the same VEN-n in two instances is two tasks, not a clash."""

    def setUp(self):
        self.world = World()
        self.world.start()
        self.addCleanup(self.world.stop)

    def test_both_instances_can_hold_the_same_ref_at_once(self):
        workers = {}
        for n in self.world.NAMES:
            with self.world.as_instance(n) as config:
                workers[n] = self.world.prepare(n, config, "VEN-14")
        self.assertEqual({w["status"] for w in workers.values()}, {"prepared"})
        self.assertNotEqual(workers["alpha"]["clone"], workers["beta"]["clone"])
        self.assertNotEqual(workers["alpha"]["repo"], workers["beta"]["repo"])
        for n in self.world.NAMES:
            self.assertEqual(list(json.loads((self.world.state(n) / "workers.json").read_text())["workers"]),
                             ["VEN-14"])


class ConcurrentRegistrationTest(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.world.start()
        self.addCleanup(self.world.stop)

    def test_registrations_from_several_processes_at_once_lose_no_entry(self):
        code = ("from orchestrator import lead\n"
                "from orchestrator.config import load_config\n"
                "for _ in range(15): assert lead.cmd_instance_register(load_config())['ok']\n")
        root = str(Path(__file__).resolve().parents[2])
        procs = [subprocess.Popen(["python3", "-c", code], cwd=root, env={**os.environ, **self.world.env_of(n)},
                                  text=True, stderr=subprocess.PIPE) for n in ("alpha", "beta", "alpha", "beta")]
        errors = [proc.communicate()[1] for proc in procs]
        self.assertEqual(errors, [""] * 4)
        registry = json.loads((self.world.shared / "instances.json").read_text())
        self.assertEqual(sorted(registry), ["alpha", "beta"])
        self.assertEqual(sorted(p.name for p in self.world.shared.iterdir()), ["instances.json", "instances.lock"])


class SharedPauseTest(unittest.TestCase):
    """One subscription: a limit that one instance hits pauses every instance, and the pause file is shared."""

    def setUp(self):
        self.world = w = World()
        w.start()
        self.addCleanup(w.stop)
        for n in w.NAMES:
            with w.as_instance(n, measure=False) as config:
                board.cmd_init(config, 1)

    def pause_file(self):
        return self.world.shared / "pause.json"

    def alpha_hits_the_limit(self):
        """A real worker run of alpha that ends in the usage limit."""
        w = self.world
        with w.as_instance("alpha", measure=False) as config:
            w.prepare("alpha", config)
            lead.cmd_spawn(config, "VEN-14", w.spec)
            w.worker_run(config, "VEN-14", mode="limit")
            return lead.cmd_wait(config, "VEN-14")

    def test_a_limit_in_alpha_writes_one_shared_pause_and_none_in_either_state_dir(self):
        waited = self.alpha_hits_the_limit()
        self.assertEqual((waited["status"], waited["resets_at"]), ("RATE_LIMITED", FAR))
        pause = json.loads(self.pause_file().read_text())
        self.assertEqual((pause["until"], pause["source"]), (FAR, "worker VEN-14"))
        for n in self.world.NAMES:
            self.assertFalse((self.world.state(n) / "pause.json").exists(), n)

    def test_beta_sees_alphas_pause(self):
        self.alpha_hits_the_limit()
        with self.world.as_instance("beta", measure=False):
            self.assertEqual(lead.active_pause()["until"], FAR)
            held = lead.pause_hold()
            self.assertEqual((held["reason"], held["until"]), ("paused", FAR))
            self.assertEqual(lead.pause_path(), self.pause_file())

    def test_beta_starts_nothing_during_alphas_pause(self):
        w = self.world
        with w.as_instance("beta", measure=False) as config:
            w.prepare("beta", config)  # prepared before the limit: the spawn is what the pause stops
        self.alpha_hits_the_limit()
        with w.as_instance("beta", measure=False) as config:
            branch = lead.cmd_branch(config, "VEN-22", "Other", w.slug["beta"], "", prs_file=w.prs_file["beta"])
            self.assertEqual((branch["ok"], branch["reason"], branch["until"]), (False, "paused", FAR))
            self.assertNotIn("VEN-22", lead.load_registry()["workers"])
            spawn = lead.cmd_spawn(config, "VEN-21", w.spec)
            self.assertEqual((spawn["ok"], spawn["reason"]), (False, "paused"))
            self.assertEqual(lead.get_worker("VEN-21")["status"], "prepared")
        self.assertEqual(w.herdr_calls("beta"), [])  # no tab was opened

    def test_beta_gate_waits_with_the_pause_detail_and_wakes_do_not_help(self):
        w = self.world
        self.alpha_hits_the_limit()
        with w.as_instance("beta", measure=False) as config:
            (lead.state_dir() / "WAKE").touch()
            out = lead.cmd_gate(config)
        self.assertEqual(out["decision"], "wait")
        self.assertEqual(out["reason"], f"paused until {FAR}")

    def expire(self, until):
        self.world.shared.mkdir(parents=True, exist_ok=True)
        self.pause_file().write_text(json.dumps({"until": until, "source": "worker VEN-14"}))

    def test_after_expiry_each_gate_sees_it_once_and_the_file_stays(self):
        w = self.world
        past = lead.iso(datetime.now(timezone.utc) - timedelta(seconds=5))
        self.expire(past)
        stayed = self.pause_file().read_bytes()
        seen = {}
        for n in w.NAMES:
            with w.as_instance(n, measure=False) as config:
                lead.save_gate({"board_checked": lead.iso()})  # just checked: not due by the timer
                first = lead.cmd_gate(config)
                after_first = lead.load_gate()
                lead.cmd_gate(config)
                after_second = lead.load_gate()
            self.assertEqual(first["decision"], "wait", n)
            self.assertEqual(after_first["pause_seen"], past, n)
            # the check that the expiry forces runs once: board_checked was dropped, then set by that check
            self.assertGreater(after_first["board_checked"], lead.iso(datetime.now(timezone.utc) - timedelta(minutes=1)))
            self.assertEqual(after_second, after_first, n)  # not again at the next gate
            seen[n] = after_first
        self.assertEqual(self.pause_file().read_bytes(), stayed)  # shared: never deleted by one instance's gate
        for n in w.NAMES:
            self.assertEqual(json.loads((w.state(n) / "gate.json").read_text())["pause_seen"], past)

    def test_a_pause_seen_by_alpha_does_not_count_as_seen_by_beta(self):
        w = self.world
        past = lead.iso(datetime.now(timezone.utc) - timedelta(seconds=5))
        self.expire(past)
        with w.as_instance("alpha", measure=False) as config:
            lead.save_gate({"board_checked": lead.iso()})
            lead.cmd_gate(config)
        with w.as_instance("beta", measure=False) as config:
            lead.save_gate({"board_checked": lead.iso()})
            self.assertNotIn("pause_seen", lead.load_gate())
            lead.cmd_gate(config)
            self.assertEqual(lead.load_gate()["pause_seen"], past)

    def test_an_expired_pause_lets_beta_start_again(self):
        w = self.world
        self.expire(lead.iso(datetime.now(timezone.utc) - timedelta(seconds=5)))
        with w.as_instance("beta", measure=False) as config:
            self.assertIsNone(lead.active_pause())
            self.assertEqual(w.prepare("beta", config)["status"], "prepared")

    def test_a_later_pause_is_not_shortened_by_the_other_instance(self):
        w = self.world
        with w.as_instance("alpha", measure=False):
            lead.set_pause(FAR, "alpha")
        with w.as_instance("beta", measure=False):
            kept = lead.set_pause(None, "beta")  # an hour: shorter than FAR
        self.assertEqual((kept["until"], kept["source"]), (FAR, "alpha"))
        self.assertEqual(json.loads(self.pause_file().read_text())["source"], "alpha")

    def test_two_processes_setting_a_pause_at_once_leave_one_valid_file(self):
        w = self.world
        code = ("import sys\n"
                "from orchestrator import lead\n"
                "k = sys.argv[1]\n"
                "for _ in range(40): lead.set_pause(f'2999-01-0{int(k) + 1}T00:00:00+00:00', f'p{k}')\n")
        root = str(Path(__file__).resolve().parents[2])
        procs = []
        for k, n in enumerate(("alpha", "beta", "alpha", "beta")):
            env = {**os.environ, **w.env_of(n)}
            procs.append(subprocess.Popen(["python3", "-c", code, str(k)], cwd=root, env=env, text=True,
                                          stderr=subprocess.PIPE))
        errors = [proc.communicate()[1] for proc in procs]
        self.assertEqual(errors, [""] * 4)
        self.assertEqual([proc.returncode for proc in procs], [0] * 4)
        pause = json.loads(self.pause_file().read_text())  # one valid JSON document
        self.assertEqual(datetime.fromisoformat(pause["until"]), datetime(2999, 1, 4, tzinfo=timezone.utc))
        self.assertEqual(pause["source"], "p3")  # the latest pause won, whichever process came first
        self.assertEqual(sorted(p.name for p in w.shared.iterdir()), ["pause.json", "pause.lock"])  # no tmp left


if __name__ == "__main__":
    unittest.main()
