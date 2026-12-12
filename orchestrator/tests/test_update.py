import csv
import fcntl
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import board, lead, selfupdate
from orchestrator.selfupdate import Facts
from orchestrator.tests.test_lead import LeadTestBase
from orchestrator.tests.test_runner import GIT_ENV, add_sandbox_tools, git, seed_sandbox

SOURCE = Path(__file__).resolve().parents[1]

INSTALL = 'git rev-parse HEAD >>"$INSTALL_LOG"\n'
GREEN_TEST = "import unittest\n\n\nclass Ok(unittest.TestCase):\n    def test_ok(self):\n        pass\n"
RED_TEST = "import unittest\n\n\nclass Red(unittest.TestCase):\n    def test_red(self):\n        self.fail('red')\n"


def facts(**fields):
    base = dict(on_main=True, head="a", remote="b", behind=True, fast_forward=True, dirty=False, workers=[], tried="")
    return Facts(**{**base, **fields})


class DecideTest(unittest.TestCase):
    def test_origin_ahead_and_nothing_running_updates(self):
        self.assertEqual(selfupdate.decide(facts())[0], selfupdate.UPDATE)

    def test_up_to_date_does_nothing(self):
        self.assertEqual(selfupdate.decide(facts(behind=False, remote="a"))[0], selfupdate.NONE)

    def test_checkout_off_main_does_nothing(self):
        self.assertEqual(selfupdate.decide(facts(on_main=False))[0], selfupdate.NONE)

    def test_origin_unreachable_does_nothing(self):
        self.assertEqual(selfupdate.decide(facts(remote=None, behind=False))[0], selfupdate.NONE)

    def test_live_workers_wait(self):
        action, reason = selfupdate.decide(facts(workers=["VEN-1"]))
        self.assertEqual(action, selfupdate.WAIT)
        self.assertIn("VEN-1", reason)

    def test_live_workers_outrank_a_dirty_checkout(self):
        self.assertEqual(selfupdate.decide(facts(workers=["VEN-1"], dirty=True))[0], selfupdate.WAIT)

    def test_dirty_checkout_refuses(self):
        self.assertEqual(selfupdate.decide(facts(dirty=True)), (selfupdate.REFUSE, selfupdate.DIRTY))

    def test_not_fast_forward_refuses(self):
        self.assertEqual(selfupdate.decide(facts(fast_forward=False)), (selfupdate.REFUSE, selfupdate.DIVERGED))

    def test_commit_that_failed_is_not_tried_again(self):
        self.assertEqual(selfupdate.decide(facts(tried="b"))[0], selfupdate.NONE)

    def test_a_newer_commit_after_a_failure_is_tried(self):
        self.assertEqual(selfupdate.decide(facts(tried="old"))[0], selfupdate.UPDATE)


class UpdateTest(LeadTestBase):
    def setUp(self):
        super().setUp()
        board.cmd_init(self.config, 1)  # a failure is told as a line in the board's notices.md
        self.install_log = self.dir / "install.log"
        patcher = mock.patch.dict(os.environ, {"INSTALL_LOG": str(self.install_log)})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("VENTURE_NO_UPDATE", None)
        self.push({"install.sh": INSTALL, ".gitignore": "__pycache__/\n", "orchestrator/tests/test_ok.py": GREEN_TEST})
        git(self.repo, "pull", "-q", "--ff-only", "origin", "main")
        self.start = self.head()

    def push(self, files):
        seed = self.dir / "seed"
        for name, text in files.items():
            (seed / name).parent.mkdir(parents=True, exist_ok=True)
            (seed / name).write_text(text)
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", "merged")
        git(seed, "push", "-q", "origin", "HEAD:main")
        return git(seed, "rev-parse", "HEAD")

    def head(self):
        return git(self.repo, "rev-parse", "HEAD")

    def update(self):
        return selfupdate.cmd_update(self.config, self.repo)

    def runs(self):
        path = self.state / "runs.csv"
        return list(csv.DictReader(path.read_text().splitlines())) if path.exists() else []

    def comments(self):
        path = board.board_dir() / "notices.md"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def test_up_to_date_changes_nothing(self):
        out = self.update()
        self.assertEqual((out["action"], out["restart"]), (selfupdate.NONE, False))
        self.assertEqual(self.runs(), [])
        self.assertFalse(self.install_log.exists())

    def test_auto_with_the_setting_off_does_nothing_at_all(self):
        self.push({"new.txt": "x\n"})
        self.assertFalse(self.config.update_auto)
        with mock.patch.object(selfupdate, "read_facts") as read_facts, \
                mock.patch.object(selfupdate, "_update_lock") as lock:
            out = selfupdate.cmd_update(self.config, self.repo, auto=True)
        self.assertEqual(out, {"action": selfupdate.NONE, "restart": False, "reason": ""})
        read_facts.assert_not_called()
        lock.assert_not_called()
        self.assertEqual(self.head(), self.start)
        self.assertEqual(self.runs(), [])
        self.assertFalse(self.install_log.exists())

    def test_auto_with_the_setting_on_updates_as_before(self):
        new = self.push({"new.txt": "x\n"})
        self.config.update_auto = True
        out = selfupdate.cmd_update(self.config, self.repo, auto=True)
        self.assertEqual((out["action"], out["restart"]), (selfupdate.UPDATE, True))
        self.assertEqual(self.head(), new)

    def test_a_manual_update_runs_whatever_the_setting(self):
        new = self.push({"new.txt": "x\n"})
        self.assertFalse(self.config.update_auto)
        out = self.update()
        self.assertEqual((out["action"], out["restart"]), (selfupdate.UPDATE, True))
        self.assertEqual(self.head(), new)

    def test_new_main_is_pulled_installed_tested_and_logged(self):
        new = self.push({"new.txt": "x\n"})
        out = self.update()
        self.assertEqual((out["action"], out["restart"]), (selfupdate.UPDATE, True))
        self.assertEqual(self.head(), new)
        self.assertEqual(self.install_log.read_text().split(), [new])
        row = self.runs()[0]
        self.assertEqual((row["event"], row["status"]), ("update", "updated"))
        self.assertIn(f"{self.start[:7]}..{new[:7]}", row["detail"])
        self.assertEqual(self.comments(), [])

    def test_workers_in_the_registry_hold_the_update_back(self):
        self.push({"new.txt": "x\n"})
        lead.update_worker("VEN-1", status="running")
        out = self.update()
        self.assertEqual((out["action"], out["restart"]), (selfupdate.WAIT, False))
        self.assertEqual(self.head(), self.start)
        self.assertEqual(self.comments(), [])

    def test_red_tests_roll_back_reinstall_and_comment_once(self):
        new = self.push({"orchestrator/tests/test_red.py": RED_TEST})
        out = self.update()
        self.assertEqual((out["action"], out["restart"]), (selfupdate.REFUSE, False))
        self.assertEqual(self.head(), self.start)
        self.assertFalse((self.repo / "orchestrator/tests/test_red.py").exists())
        self.assertEqual(self.install_log.read_text().split(), [new, self.start])
        self.assertEqual([(r["status"]) for r in self.runs()], ["rolled_back"])
        self.assertEqual(len(self.comments()), 1)
        self.assertIn(new[:7], self.comments()[0])
        # The same commit is neither tried nor reported again at the next gate.
        self.assertEqual(self.update()["action"], selfupdate.NONE)
        self.assertEqual(len(self.install_log.read_text().split()), 2)
        self.assertEqual(len(self.comments()), 1)

    def test_failed_install_rolls_back(self):
        self.push({"install.sh": "exit 1\n"})
        out = self.update()
        self.assertEqual(out["action"], selfupdate.REFUSE)
        self.assertIn("install", out["reason"])
        self.assertEqual(self.head(), self.start)

    def test_next_commit_after_a_red_one_updates(self):
        self.push({"orchestrator/tests/test_red.py": RED_TEST})
        self.update()
        new = self.push({"orchestrator/tests/test_red.py": GREEN_TEST})
        self.assertTrue(self.update()["restart"])
        self.assertEqual(self.head(), new)

    def test_dirty_checkout_keeps_the_edit_and_comments_once(self):
        self.push({"new.txt": "x\n"})
        (self.repo / "README").write_text("local edit\n")
        out = self.update()
        self.assertEqual((out["action"], out["restart"]), (selfupdate.REFUSE, False))
        self.assertEqual((self.repo / "README").read_text(), "local edit\n")
        self.assertEqual(self.head(), self.start)
        self.update()
        self.assertEqual(len(self.comments()), 1)
        self.assertEqual([r["status"] for r in self.runs()], ["refused"])

    def test_dirty_checkout_updates_once_clean(self):
        new = self.push({"new.txt": "x\n"})
        (self.repo / "README").write_text("local edit\n")
        self.update()
        git(self.repo, "checkout", "README")
        self.assertTrue(self.update()["restart"])
        self.assertEqual(self.head(), new)

    def test_local_commit_is_not_fast_forward(self):
        self.push({"new.txt": "x\n"})
        (self.repo / "local.txt").write_text("x\n")
        git(self.repo, "add", "local.txt")
        git(self.repo, "commit", "-qm", "local")
        local = self.head()
        out = self.update()
        self.assertEqual(out["action"], selfupdate.REFUSE)
        self.assertEqual(self.head(), local)
        self.assertEqual(len(self.comments()), 1)

    def test_local_commit_with_origin_behind_is_left_alone(self):
        (self.repo / "local.txt").write_text("x\n")
        git(self.repo, "add", "local.txt")
        git(self.repo, "commit", "-qm", "local")
        self.assertEqual(self.update()["action"], selfupdate.NONE)

    def test_checkout_on_another_branch_is_left_alone(self):
        self.push({"new.txt": "x\n"})
        git(self.repo, "checkout", "-qb", "side")
        self.assertEqual(self.update()["action"], selfupdate.NONE)
        self.assertEqual(self.head(), self.start)

    def test_failed_comment_is_retried_then_given_up(self):
        self.push({"new.txt": "x\n"})
        (self.repo / "README").write_text("local edit\n")
        with mock.patch.object(selfupdate, "post_comment", return_value=False) as post:
            for _ in range(selfupdate.COMMENT_ATTEMPTS + 2):
                self.update()
        self.assertEqual(post.call_count, selfupdate.COMMENT_ATTEMPTS)
        self.assertEqual([r["status"] for r in self.runs()], ["refused", "comment_failed"])

    def test_comment_waits_out_a_usage_pause(self):
        self.push({"new.txt": "x\n"})
        (self.repo / "README").write_text("local edit\n")
        lead.set_pause(None, "test")
        self.update()
        self.update()
        self.assertEqual(self.comments(), [])
        self.assertEqual([r["status"] for r in self.runs()], ["refused"])
        lead.pause_path().unlink()
        self.update()
        self.assertEqual(len(self.comments()), 1)
        self.assertEqual([r["status"] for r in self.runs()], ["refused"])

    def test_red_commit_is_tried_once_across_a_usage_pause(self):
        new = self.push({"orchestrator/tests/test_red.py": RED_TEST})
        lead.set_pause(None, "test")
        self.assertEqual(self.update()["action"], selfupdate.REFUSE)
        self.assertEqual(self.update()["action"], selfupdate.NONE)
        self.assertEqual(self.install_log.read_text().split(), [new, self.start])
        self.assertEqual(self.comments(), [])
        lead.pause_path().unlink()
        self.update()
        self.assertEqual(self.install_log.read_text().split(), [new, self.start])
        self.assertEqual(len(self.comments()), 1)
        self.assertEqual([r["status"] for r in self.runs()], ["rolled_back"])

    def refuse(self):
        """A refused update: a dirty checkout, one new commit on origin."""
        self.push({"new.txt": "x\n"})
        (self.repo / "README").write_text("local edit\n")

    def test_a_refusal_is_told_in_the_notices_once(self):
        self.refuse()
        for _ in range(3):
            self.assertEqual(self.update()["action"], selfupdate.REFUSE)
        notices = self.comments()
        self.assertEqual(len(notices), 1)
        self.assertIn("The orchestrator did not move", notices[0])
        self.assertIn(selfupdate.DIRTY, notices[0])
        self.assertEqual([r["status"] for r in self.runs()], ["refused"])

    def test_without_a_board_the_notice_is_given_up_after_a_few_attempts(self):
        shutil.rmtree(board.board_dir())
        self.refuse()
        for _ in range(selfupdate.COMMENT_ATTEMPTS + 2):
            self.update()
        self.assertFalse(board.board_dir().exists())  # a notice never creates the board
        self.assertEqual([r["status"] for r in self.runs()], ["refused", "comment_failed"])

    def test_post_comment_writes_a_notice(self):
        self.assertTrue(selfupdate.post_comment("via the board"))
        self.assertIn("via the board", (board.board_dir() / "notices.md").read_text(encoding="utf-8"))

    def test_switch_turns_the_check_off(self):
        self.push({"new.txt": "x\n"})
        with mock.patch.dict(os.environ, {"VENTURE_NO_UPDATE": "1"}):
            self.assertEqual(self.update()["action"], selfupdate.NONE)
        self.assertEqual(self.head(), self.start)

    # --- ORC-35: one checkout, several instances ---------------------------------------------------------------

    def peer(self, name, workers=None, raw=None):
        """The state dir of another instance, with the workers.json its registry would have."""
        state = self.dir / f"state-{name}"
        state.mkdir()
        if raw is not None:
            (state / "workers.json").write_text(raw)
        elif workers is not None:
            (state / "workers.json").write_text(json.dumps({"workers": {ref: {"status": "running"} for ref in workers}}))
        return state

    def register(self, **states):
        lead._write_json(lead.instances_path(), {name: {"state": str(state)} for name, state in states.items()})

    def lock_path(self):
        return lead.shared_dir() / "update.lock"

    def test_the_update_lock_held_elsewhere_means_no_update(self):
        self.push({"new.txt": "x\n"})
        for kind, who in ((fcntl.LOCK_EX, "another update"), (fcntl.LOCK_SH, "a lead session")):
            with self.lock_path().open("a") as held:
                fcntl.flock(held, kind)
                out = self.update()
            self.assertEqual((out["action"], out["restart"]), (selfupdate.NONE, False), who)
            self.assertIn("another instance", out["reason"], who)
        self.assertEqual(self.head(), self.start)
        self.assertFalse(self.install_log.exists())
        self.assertEqual(self.runs(), [])
        self.assertFalse((self.state / "update.json").exists())  # nothing was judged: nothing to remember

    def test_the_update_goes_on_as_before_once_the_lock_is_free(self):
        new = self.push({"new.txt": "x\n"})
        with self.lock_path().open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(self.update()["action"], selfupdate.NONE)
        out = self.update()
        self.assertEqual((out["action"], out["restart"]), (selfupdate.UPDATE, True))
        self.assertEqual(self.head(), new)

    def assert_lock_free(self):
        with self.lock_path().open("a") as probe:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises BlockingIOError while somebody holds it

    def test_the_lock_is_released_after_an_update_a_refusal_and_a_wait(self):
        self.push({"orchestrator/tests/test_red.py": RED_TEST})
        self.assertEqual(self.update()["action"], selfupdate.REFUSE)
        self.assert_lock_free()
        lead.update_worker("VEN-1", status="running")
        self.push({"orchestrator/tests/test_red.py": GREEN_TEST})
        self.assertEqual(self.update()["action"], selfupdate.WAIT)
        self.assert_lock_free()
        reg = lead.load_registry()
        reg["workers"].clear()
        lead.save_registry(reg)
        self.assertTrue(self.update()["restart"])
        self.assert_lock_free()

    def test_workers_of_another_instance_are_listed_with_their_instance_name(self):
        self.register(alpha=self.peer("alpha", ["VEN-5", "VEN-2"]), beta=self.peer("beta", ["VEN-9"]))
        self.assertEqual(selfupdate.read_facts(self.repo, "").workers, ["alpha:VEN-2", "alpha:VEN-5", "beta:VEN-9"])
        lead.update_worker("VEN-1", status="running")
        self.assertEqual(selfupdate.read_facts(self.repo, "").workers,
                         ["VEN-1", "alpha:VEN-2", "alpha:VEN-5", "beta:VEN-9"])

    def test_another_instances_worker_makes_the_update_wait(self):
        self.push({"new.txt": "x\n"})
        self.register(alpha=self.peer("alpha", ["VEN-5"]))
        out = self.update()
        self.assertEqual((out["action"], out["restart"]), (selfupdate.WAIT, False))
        self.assertIn("alpha:VEN-5", out["reason"])
        self.assertEqual(self.head(), self.start)
        self.assertFalse(self.install_log.exists())

    def test_another_instance_without_workers_holds_nothing_back(self):
        new = self.push({"new.txt": "x\n"})
        self.register(alpha=self.peer("alpha", []))
        self.assertTrue(self.update()["restart"])
        self.assertEqual(self.head(), new)

    def test_the_decision_waits_for_peer_workers_in_the_pure_function_too(self):
        action, reason = selfupdate.decide(facts(workers=["alpha:VEN-5"]))
        self.assertEqual(action, selfupdate.WAIT)
        self.assertIn("alpha:VEN-5", reason)

    def test_my_own_entry_in_the_registry_is_not_another_instance(self):
        lead.update_worker("VEN-1", status="running")
        link = self.dir / "link-to-state"
        link.symlink_to(self.state)
        self.register(me=self.state, again=link)  # the same directory by two spellings
        self.assertEqual(selfupdate.read_facts(self.repo, "").workers, ["VEN-1"])

    def test_missing_or_garbled_peer_files_are_tolerated(self):
        states = {"nofile": self.peer("nofile"), "garbled": self.peer("garbled", raw="{oops"),
                  "list": self.peer("list", raw='{"workers": []}'), "top": self.peer("top", raw="[]"),
                  "good": self.peer("good", ["VEN-7"])}
        self.register(**states)
        registry = json.loads(lead.instances_path().read_text())
        registry.update({"notdict": 5, "nostate": {}, "badstate": {"state": 5}, "gone": {"state": str(self.dir / "x")}})
        lead._write_json(lead.instances_path(), registry)
        self.assertEqual(selfupdate.read_facts(self.repo, "").workers, ["good:VEN-7"])

    def test_a_garbled_registry_of_instances_is_tolerated(self):
        for text in ("{oops", "[]", '"x"', ""):
            lead.instances_path().write_text(text)
            self.assertEqual(selfupdate.read_facts(self.repo, "").workers, [], text)

    def test_no_registry_of_instances_is_the_old_behaviour(self):
        self.assertFalse(lead.instances_path().exists())
        self.assertEqual(selfupdate.read_facts(self.repo, "").workers, [])
        lead.update_worker("VEN-1", status="running")
        self.assertEqual(selfupdate.read_facts(self.repo, "").workers, ["VEN-1"])


# Fake claude for the wrapper: the only thing it is ever asked is the sandbox check's version.
FAKE_BOARD = r'''#!/usr/bin/env python3
import os, sys
if os.path.isdir(os.path.join(os.getcwd(), "orchestrator", "tests")):  # the real worktree: a test forgot its cwd
    sys.exit("fake claude started in the repository's own worktree")
if sys.argv[1:] == ["--version"]:  # the sandbox check asks
    print("2.1.0 (Claude Code, fake)")
    sys.exit(0)
sys.exit("the gate reads the board files: no model is started")
'''
# The gate is Python over the files and starts no model. The wrapper sleeps after a gate that waits, so a fake
# `sleep` is the test's hook there: it asks the wrapper to stop.
# Only the wrapper's idle sleep (VENTURE_IDLE_SLEEP=0, so `sleep 0`) is faked: the heartbeat's `sleep <pulse>` must
# really sleep, or it would touch STOP before the wrapper has run its gate.
REAL_SLEEP = shlex.quote(shutil.which("sleep"))  # resolved at import, before any fake dir is on PATH
FAKE_SLEEP_STOP = f'#!/bin/sh\n[ "$1" = 0 ] || exec {REAL_SLEEP} "$@"\ntouch "$VENTURE_STATE_DIR/STOP"\n'
# ... or moves the checkout once, as another instance's update does, and lets the wrapper go on.
FAKE_SLEEP_PULL = (f'#!/bin/sh\n[ "$1" = 0 ] || exec {REAL_SLEEP} "$@"\n'
                   'if [ ! -e "$VENTURE_STATE_DIR/pulled" ]; then\n  touch "$VENTURE_STATE_DIR/pulled"\n'
                   '  git -C "$FAKE_REPO" pull -q --ff-only\nfi\n')


class WrapperUpdateTest(unittest.TestCase):
    """The real wrapper in a real clone: after a merge it moves onto the new code by itself."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.state = self.dir / "state"
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        (bin_dir / "claude").write_text(FAKE_BOARD)
        (bin_dir / "claude").chmod(0o755)
        (bin_dir / "sleep").write_text(FAKE_SLEEP_STOP)
        (bin_dir / "sleep").chmod(0o755)
        add_sandbox_tools(bin_dir)
        (self.dir / "venture.toml").write_text('[board]\nbackend = "files"\n\n[update]\nauto = true\n')
        self.env = {**os.environ, **GIT_ENV, "PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(self.dir),
                    "VENTURE_STATE_DIR": str(self.state), "VENTURE_IDLE_SLEEP": "0",
                    "VENTURE_CONFIG": str(self.dir / "venture.toml"), "INSTALL_LOG": str(self.dir / "install.log")}
        for name in ("VENTURE_ROLE", "VENTURE_NO_UPDATE", "PYTHONPATH",
                     "VENTURE_INSTANCE", "VENTURE_SHARED_DIR"):
            self.env.pop(name, None)
        with mock.patch.dict(os.environ, {"PATH": self.env["PATH"], "VENTURE_STATE_DIR": str(self.state)}):
            seed_sandbox()  # the wrapper runs `venture sandbox-check` each cycle: it finds a passing check
        origin = self.dir / "origin.git"
        self.run_git("init", "-q", "--bare", "-b", "main", str(origin))
        self.seed = self.dir / "seed"
        self.run_git("clone", "-q", str(origin), str(self.seed))
        shutil.copytree(SOURCE, self.seed / "orchestrator",
                        ignore=shutil.ignore_patterns("__pycache__", "tests"))
        (self.seed / "orchestrator/tests").mkdir()
        (self.seed / "orchestrator/tests/test_ok.py").write_text(GREEN_TEST)
        (self.seed / "install.sh").write_text(INSTALL)
        (self.seed / ".gitignore").write_text("__pycache__/\n")
        self.commit_and_push()
        self.repo = self.dir / "repo"
        self.run_git("clone", "-q", str(origin), str(self.repo))

    def run_git(self, *args):
        subprocess.run(["git", *args], check=True, capture_output=True, env=self.env)

    def commit_and_push(self):
        self.run_git("-C", str(self.seed), "add", "-A")
        self.run_git("-C", str(self.seed), "commit", "-qm", "main")
        self.run_git("-C", str(self.seed), "push", "-q", "origin", "HEAD:main")

    def merge_new_wrapper(self):
        pane = self.seed / "orchestrator/lead-pane.sh"
        pane.write_text(pane.read_text().replace("while :; do", 'echo "NEW WRAPPER"\nwhile :; do', 1))

    def run_pane(self):
        return subprocess.run(["bash", str(self.repo / "orchestrator/lead-pane.sh")], env=self.env,
                              capture_output=True, text=True, timeout=60)

    def rows(self):
        return list(csv.DictReader((self.state / "runs.csv").read_text().splitlines()))

    def test_merge_moves_the_wrapper_onto_the_new_code(self):
        self.merge_new_wrapper()
        self.commit_and_push()
        proc = self.run_pane()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("== update:", proc.stdout)
        self.assertIn("NEW WRAPPER", proc.stdout)
        self.assertNotIn("another wrapper", proc.stdout)
        self.assertEqual([r["event"] for r in self.rows()], ["update", "gate"])
        self.assertEqual(self.rows()[0]["status"], "updated")

    def test_without_auto_the_wrapper_does_not_update_and_still_runs_the_gate(self):
        (self.dir / "venture.toml").write_text('[board]\nbackend = "files"\n')  # [update] auto is off by default
        self.merge_new_wrapper()
        self.commit_and_push()
        proc = self.run_pane()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("== update:", proc.stdout)
        self.assertNotIn("NEW WRAPPER", proc.stdout)
        self.assertEqual([r["event"] for r in self.rows()], ["gate"])

    def test_red_merge_keeps_the_old_wrapper_running(self):
        self.merge_new_wrapper()
        (self.seed / "orchestrator/tests/test_red.py").write_text(RED_TEST)
        self.commit_and_push()
        proc = self.run_pane()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("NEW WRAPPER", proc.stdout)
        self.assertIn("gate: wait", proc.stdout)
        self.assertEqual(self.rows()[0]["status"], "rolled_back")
        self.assertEqual(json.loads((self.state / "update.json").read_text())["reason"], selfupdate.RED_TESTS)


# Fake claude for the wrapper tests of ORC-35: a lead session (the gate starts no model): it probes update.lock and
# writes WAKE the first time (a second session follows), STOP the second.
# The modes `pull` and `still` start no session: the test's fake `sleep` (after a gate that waits) does the work.
#   pull     moves the checkout by `git pull` (another instance's update does that)
#   still    asks the wrapper to stop and moves nothing
FAKE_WRAPPER = r'''#!/usr/bin/env python3
import fcntl, json, os, subprocess, sys
if os.path.isdir(os.path.join(os.getcwd(), "orchestrator", "tests")):  # the real worktree: a test forgot its cwd
    sys.exit("fake claude started in the repository's own worktree")
if sys.argv[1:] == ["--version"]:  # the sandbox check asks; it is no session
    print("2.1.0 (Claude Code, fake)")
    sys.exit(0)
state = os.environ["VENTURE_STATE_DIR"]
lock = os.path.join(os.environ["VENTURE_SHARED_DIR"], "update.lock")
other = open(lock, "a")  # a description of its own: it conflicts with the wrapper's, not with this process
try:
    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    exclusive = True
except BlockingIOError:
    exclusive = False
probes = os.path.join(state, "probes.jsonl")
count = len(open(probes).readlines()) + 1 if os.path.exists(probes) else 1
with open(probes, "a") as fh:
    fh.write(json.dumps({"exclusive_free": exclusive}) + "\n")
open(os.path.join(state, "WAKE" if count == 1 else "STOP"), "w").close()
subprocess.run(["venture", "lead-idle"], check=True, capture_output=True)
print(json.dumps({"type": "result", "subtype": "success", "num_turns": 1, "total_cost_usd": 0.01}))
'''


class WrapperSharedCheckoutTest(unittest.TestCase):
    """ORC-35: the wrapper in a real clone, next to other instances that update the same checkout."""

    setUp = WrapperUpdateTest.setUp
    run_git = WrapperUpdateTest.run_git
    commit_and_push = WrapperUpdateTest.commit_and_push
    merge_new_wrapper = WrapperUpdateTest.merge_new_wrapper

    def run_pane(self):
        # cwd: a temp dir, never this worktree: the fake claude of a lead session must not run in a real worktree
        return subprocess.run(["bash", str(self.repo / "orchestrator/lead-pane.sh")], env=self.env, cwd=self.dir,
                              capture_output=True, text=True, timeout=60)

    def use_fake(self, mode):
        (self.dir / "bin" / "claude").write_text(FAKE_WRAPPER)
        if mode == "pull":
            (self.dir / "bin" / "sleep").write_text(FAKE_SLEEP_PULL)
        elif mode == "session":
            (self.dir / "bin" / "sleep").unlink()  # the sessions write WAKE and STOP themselves: the real sleep
        self.env.update({"FAKE_WRAPPER_MODE": mode, "FAKE_REPO": str(self.repo)})

    def new_wrapper_that_stops(self):
        pane = self.seed / "orchestrator/lead-pane.sh"
        pane.write_text(pane.read_text().replace("while :; do", 'echo "NEW WRAPPER"\ntouch "$state/STOP"\nwhile :; do', 1))
        self.commit_and_push()

    def test_a_checkout_moved_by_another_process_restarts_the_wrapper(self):
        self.new_wrapper_that_stops()
        self.use_fake("pull")
        self.env["VENTURE_NO_UPDATE"] = "1"  # this wrapper's own `venture update` moves nothing
        start = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                               env=self.env).stdout.strip()
        proc = self.run_pane()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        head = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                              env=self.env).stdout.strip()
        self.assertNotEqual(head, start)  # the fake claude moved it, not the wrapper
        self.assertEqual(proc.stdout.count("NEW WRAPPER"), 1)
        self.assertNotIn("== update:", proc.stdout)  # the restart did not come from `venture update`
        self.assertNotIn("another wrapper", proc.stdout)

    def test_a_checkout_that_did_not_move_keeps_the_wrapper(self):
        self.new_wrapper_that_stops()  # origin has it, the checkout does not
        self.use_fake("still")
        self.env["VENTURE_NO_UPDATE"] = "1"
        proc = self.run_pane()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("NEW WRAPPER", proc.stdout)
        self.assertIn("STOP exists", proc.stdout)

    def test_the_session_holds_update_lock_and_lets_it_go_between_sessions(self):
        self.use_fake("session")
        (self.state / "WAKE").touch()  # the first gate starts a session at once
        proc = self.run_pane()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        probes = [json.loads(line) for line in (self.state / "probes.jsonl").read_text().splitlines()]
        # two sessions ran; while each ran, nobody could take update.lock exclusively
        self.assertEqual(probes, [{"exclusive_free": False}, {"exclusive_free": False}])
        # between them the wrapper's own `venture update` took it, so the wrapper had let go
        self.assertNotIn("== update:", proc.stdout)
        self.assertNotIn("another instance", proc.stdout)
        self.assertNotIn("update.lock was not taken", proc.stdout)
        with (self.dir / "venture-shared" / "update.lock").open("a") as probe:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # free once the wrapper is gone

    def waits_in_flock(self, pid):
        """True while the wrapper `pid` has the shared-lock `flock -s -w <slice>` as a child (it is blocked on update.lock)."""
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                stat = Path(f"/proc/{entry}/stat").read_text()
                argv = Path(f"/proc/{entry}/cmdline").read_bytes().split(b"\0")
            except OSError:
                continue
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
            if ppid == pid and os.path.basename(argv[0]) == b"flock" and b"-s" in argv:
                return True
        return False

    def wait_until(self, predicate, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return predicate()

    def test_the_wrapper_takes_update_lock_before_it_reads_head(self):
        """VEN-59 (S2/B1): another instance's update holds update.lock exclusively while it tests a new commit. The
        wrapper waits for it BEFORE the HEAD check: the checkout moves while the wrapper waits, and it must then
        restart onto the new code, not start a session on the commit it read before the lock (the wrong order)."""
        self.new_wrapper_that_stops()  # origin has it, the checkout does not yet
        self.use_fake("session")
        self.env["VENTURE_NO_UPDATE"] = "1"  # this wrapper's own `venture update` moves nothing
        (self.state / "WAKE").touch()  # with the wrong order the gate would start a session at once
        shared = self.dir / "venture-shared"
        shared.mkdir()
        out = self.dir / "pane.out"
        with (shared / "update.lock").open("a") as updating:
            fcntl.flock(updating, fcntl.LOCK_EX)
            with open(out, "w") as sink:
                proc = subprocess.Popen(["bash", str(self.repo / "orchestrator/lead-pane.sh")], env=self.env,
                                        cwd=self.dir, stdout=sink, stderr=subprocess.STDOUT, text=True,
                                        start_new_session=True)

            def stop():
                if proc.poll() is None:
                    os.killpg(proc.pid, 9)
                proc.wait()

            self.addCleanup(stop)
            self.assertTrue(self.wait_until(lambda: self.waits_in_flock(proc.pid), 30), out.read_text())
            self.run_git("-C", str(self.repo), "pull", "-q", "--ff-only")  # another instance's update moved the checkout
        proc.wait(timeout=30)  # the lock is free: the wrapper reads HEAD, sees it moved and restarts
        text = out.read_text()
        self.assertEqual(proc.returncode, 0, text)
        self.assertEqual(text.count("NEW WRAPPER"), 1, text)
        self.assertNotIn("gate:", text)
        self.assertFalse((self.state / "probes.jsonl").exists())  # no session started on the old commit

    def test_a_lock_held_by_another_instance_stops_the_wrapper_from_updating(self):
        self.use_fake("still")
        self.push_to_origin_a_change()
        (self.dir / "venture-shared").mkdir()
        with (self.dir / "venture-shared" / "update.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_SH)  # another instance's lead session
            proc = self.run_pane()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("== update: another instance", proc.stdout)
        self.assertNotIn("NEW WRAPPER", proc.stdout)
        head = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                              env=self.env).stdout.strip()
        self.assertNotEqual(head, subprocess.run(["git", "-C", str(self.seed), "rev-parse", "HEAD"],
                                                 capture_output=True, text=True, env=self.env).stdout.strip())

    def push_to_origin_a_change(self):
        (self.seed / "new.txt").write_text("x\n")
        self.commit_and_push()


if __name__ == "__main__":
    unittest.main()
