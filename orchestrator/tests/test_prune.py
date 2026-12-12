import contextlib
import io
import json
import os
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from orchestrator import lead
from orchestrator.cli import main
from orchestrator.tests.test_lead import LeadTestBase
from orchestrator.tests.test_runner import git

NOW = datetime(2026, 10, 30, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=8)
BRANCH = "task/VEN-2-x"


def select(remote=None, local=None, prs=None, protected=()):
    return lead.select_branches(remote or {}, local or {}, prs or {}, set(protected), NOW)


def pr(state, sha="a1"):
    return {"state": state, "sha": sha}


class SelectBranchesTest(unittest.TestCase):
    def assert_kept(self, chosen, reason):
        self.assertEqual(chosen["delete"], [])
        self.assertEqual(chosen["keep"], [{"branch": BRANCH, "reason": reason}])

    def test_merged_pr_deletes_both_refs(self):
        chosen = select({BRANCH: "a1"}, {BRANCH: ("a1", NOW)}, {BRANCH: [pr("merged")]})
        self.assertEqual(chosen["keep"], [])
        self.assertEqual(chosen["delete"], [{"branch": BRANCH, "reason": "PR merged", "remote": "a1", "local": "a1"}])

    def test_closed_pr_deletes_remote(self):
        chosen = select({BRANCH: "a1"}, prs={BRANCH: [pr("closed")]})
        self.assertEqual(chosen["delete"][0]["remote"], "a1")
        self.assertIsNone(chosen["delete"][0]["local"])

    def test_open_pr_stays(self):
        self.assert_kept(select({BRANCH: "a1"}, prs={BRANCH: [pr("open")]}), "open PR")

    def test_open_pr_wins_over_an_older_merged_one(self):
        self.assert_kept(select({BRANCH: "b2"}, prs={BRANCH: [pr("merged"), pr("open", "b2")]}), "open PR")

    def test_unrecognised_state_counts_as_open(self):
        self.assert_kept(select({BRANCH: "a1"}, prs={BRANCH: [pr("draft")]}), "open PR")

    def test_unknown_state_stays(self):
        for prs in ({}, {BRANCH: None}):
            self.assert_kept(select({BRANCH: "a1"}, {BRANCH: ("a1", OLD)}, prs), "PR state unknown")

    def test_registered_worker_stays_even_if_merged(self):
        chosen = select({BRANCH: "a1"}, prs={BRANCH: [pr("merged")]}, protected=[BRANCH])
        self.assert_kept(chosen, "worker or worktree")

    def test_commits_after_the_pr_stay(self):
        chosen = select({BRANCH: "b2"}, {BRANCH: ("b2", OLD)}, {BRANCH: [pr("merged")]})
        self.assert_kept(chosen, "tip differs from the PR head")

    def test_pr_without_sha_stays(self):
        chosen = select({BRANCH: "a1"}, prs={BRANCH: [{"state": "merged"}]})
        self.assert_kept(chosen, "tip differs from the PR head")

    def test_unpushed_local_commits_keep_the_local_ref_only(self):
        chosen = select({BRANCH: "a1"}, {BRANCH: ("b2", NOW)}, {BRANCH: [pr("merged")]})
        self.assertEqual((chosen["delete"][0]["remote"], chosen["delete"][0]["local"]), ("a1", None))

    def test_no_pr_on_origin_stays(self):
        self.assert_kept(select({BRANCH: "a1"}, {BRANCH: ("a1", OLD)}, {BRANCH: []}), "no PR, on origin")

    def test_no_pr_local_only_goes_after_seven_days(self):
        chosen = select(local={BRANCH: ("a1", OLD)}, prs={BRANCH: []})
        self.assertEqual((chosen["delete"][0]["remote"], chosen["delete"][0]["local"]), (None, "a1"))

    def test_no_pr_local_only_exactly_seven_days_stays(self):
        chosen = select(local={BRANCH: ("a1", NOW - timedelta(days=7))}, prs={BRANCH: []})
        self.assertEqual(chosen["delete"], [])


class PruneTest(LeadTestBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(lead, "_gh_ready", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def branch(self, name, push=True, date=None, message=None):
        """A branch with one commit of its own; returns its sha."""
        env = {**os.environ}
        if date:
            env["GIT_COMMITTER_DATE"] = date.isoformat()
        git(self.repo, "switch", "-q", "-c", name, "origin/main")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "--allow-empty", "-m", message or name],
                       check=True, env=env)
        if push:
            git(self.repo, "push", "-q", "origin", name)
        git(self.repo, "switch", "-q", "main")
        return git(self.repo, "rev-parse", name)

    def on_origin(self, name):
        return bool(git(self.origin, "branch", "--list", name))

    def is_local(self, name):
        return bool(git(self.repo, "branch", "--list", name))

    def prs_file(self, prs, repo="venture/ii"):
        path = self.dir / "prs.json"
        path.write_text(json.dumps({repo: prs}))
        return path

    def gh_confirms(self, heads):
        """gh answers for the listed branches: merged at that sha. An origin delete from a file needs it."""
        for target, value in (("_gh_ready", True), ("_origin_slug", ("o", "n"))):
            patcher = mock.patch.object(lead, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(lead, "_gh_branch_prs",
                                    side_effect=lambda o, n, b: [{"state": "merged", "sha": heads[b]}])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_deletes_merged_on_origin_and_locally_and_keeps_the_rest(self):
        merged = self.branch("task/VEN-2-merged")
        opened = self.branch("task/VEN-8-open")
        self.branch("task/VEN-9-no-pr")
        self.prepared()
        self.gh_confirms({"task/VEN-2-merged": merged})
        running = "task/VEN-14-smoke-add-line"
        prs = [{"head": "task/VEN-2-merged", "sha": merged, "state": "closed"},
               {"head": "task/VEN-8-open", "sha": opened, "state": "open"},
               {"head": running, "sha": git(self.repo, "rev-parse", running), "state": "closed"}]
        result = lead.cmd_prune(self.config, prs_file=self.prs_file(prs))
        self.assertTrue(result["ok"], result)
        self.assertFalse(self.on_origin("task/VEN-2-merged"))
        self.assertFalse(self.is_local("task/VEN-2-merged"))
        self.assertTrue(self.on_origin("task/VEN-8-open"))
        self.assertTrue(self.is_local("task/VEN-8-open"))
        self.assertTrue(self.on_origin("task/VEN-9-no-pr"))
        self.assertTrue(self.is_local(running))
        repo = result["repos"]["venture/ii"]
        self.assertEqual(repo["pr_source"], "file")
        self.assertEqual([d["branch"] for d in repo["delete"]], ["task/VEN-2-merged"])

    def test_worktree_branch_outside_the_registry_stays(self):
        sha = self.branch("task/VEN-3-tree")
        git(self.repo, "worktree", "add", "-q", str(self.dir / "tree"), "task/VEN-3-tree")
        lead.cmd_prune(self.config, prs_file=self.prs_file([{"head": "task/VEN-3-tree", "sha": sha, "state": "merged"}]))
        self.assertTrue(self.on_origin("task/VEN-3-tree"))

    def test_dry_run_deletes_nothing(self):
        sha = self.branch("task/VEN-2-merged")
        self.gh_confirms({"task/VEN-2-merged": sha})
        prs = [{"head": "task/VEN-2-merged", "sha": sha, "state": "merged"}]
        result = lead.cmd_prune(self.config, dry_run=True, prs_file=self.prs_file(prs))
        self.assertEqual(len(result["repos"]["venture/ii"]["delete"]), 1)
        self.assertTrue(self.on_origin("task/VEN-2-merged"))
        self.assertTrue(self.is_local("task/VEN-2-merged"))

    def test_without_pr_source_nothing_goes_and_the_repo_is_named(self):
        self.branch("task/VEN-2-merged")
        result = lead.cmd_prune(self.config)
        self.assertEqual(result["prs_needed"], ["venture/ii"])
        self.assertEqual(result["repos"]["venture/ii"]["delete"], [])
        self.assertTrue(self.on_origin("task/VEN-2-merged"))

    def test_file_without_the_repo_means_unknown(self):
        sha = self.branch("task/VEN-2-merged")
        path = self.prs_file([{"head": "task/VEN-2-merged", "sha": sha, "state": "merged"}], repo="other/repo")
        result = lead.cmd_prune(self.config, prs_file=path)
        self.assertEqual(result["prs_needed"], ["venture/ii"])
        self.assertTrue(self.on_origin("task/VEN-2-merged"))

    NOT_ON_ORIGIN = "no PR in the file, commit not on origin"

    def test_old_local_branch_without_pr_goes_when_its_commit_is_on_origin(self):
        old = datetime.now(timezone.utc) - timedelta(days=9)
        sha = self.branch("task/VEN-4-old", push=False, date=old)
        self.branch("task/VEN-5-new", push=False)
        git(self.repo, "push", "-q", "origin", f"{sha}:refs/heads/main")  # its work reached origin's main
        git(self.repo, "fetch", "-q", "origin")
        result = lead.cmd_prune(self.config, prs_file=self.prs_file([]))
        self.assertFalse(self.is_local("task/VEN-4-old"))
        self.assertTrue(self.is_local("task/VEN-5-new"))
        self.assertEqual([d["branch"] for d in result["repos"]["venture/ii"]["delete"]], ["task/VEN-4-old"])

    def test_old_local_branch_without_pr_stays_when_its_commit_is_not_on_origin(self):
        """A file without a record for the branch must not delete the only copy of a commit."""
        old = datetime.now(timezone.utc) - timedelta(days=9)
        self.branch("task/VEN-4-old", push=False, date=old)
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                result = lead.cmd_prune(self.config, dry_run=dry_run, prs_file=self.prs_file([]))
                repo = result["repos"]["venture/ii"]
                self.assertTrue(result["ok"], result)
                self.assertEqual(repo["delete"], [])
                self.assertIn({"branch": "task/VEN-4-old", "reason": self.NOT_ON_ORIGIN}, repo["keep"])
                self.assertTrue(self.is_local("task/VEN-4-old"))

    def test_gh_path_deletes_an_old_local_branch_without_pr_even_when_not_on_origin(self):
        """Only the file path asks for origin: gh is a trusted source and its path is unchanged."""
        self.branch("task/VEN-4-old", push=False, date=datetime.now(timezone.utc) - timedelta(days=9))
        with mock.patch.object(lead, "_gh_ready", return_value=True), \
                mock.patch.object(lead, "_origin_slug", return_value=("o", "n")), \
                mock.patch.object(lead, "_gh_branch_prs", return_value=[]):
            result = lead.cmd_prune(self.config)
        self.assertEqual(result["repos"]["venture/ii"]["pr_source"], "gh")
        self.assertFalse(self.is_local("task/VEN-4-old"))

    def test_gh_supplies_the_state_and_its_failure_keeps_the_branch(self):
        merged = self.branch("task/VEN-2-merged")
        self.branch("task/VEN-3-unknown")
        states = {"task/VEN-2-merged": [{"state": "merged", "sha": merged}], "task/VEN-3-unknown": None}
        with mock.patch.object(lead, "_gh_ready", return_value=True), \
                mock.patch.object(lead, "_origin_slug", return_value=("o", "n")), \
                mock.patch.object(lead, "_gh_branch_prs", side_effect=lambda o, n, b: states[b]):
            result = lead.cmd_prune(self.config)
        self.assertEqual(result["repos"]["venture/ii"]["pr_source"], "gh")
        self.assertFalse(self.on_origin("task/VEN-2-merged"))
        self.assertTrue(self.on_origin("task/VEN-3-unknown"))

    def test_gh_output_maps_to_prs_and_a_failure_is_none(self):
        done = subprocess.CompletedProcess([], 0, json.dumps([{"state": "MERGED", "headRefOid": "a1"}]), "")
        with mock.patch.object(lead.subprocess, "run", return_value=done) as run:
            self.assertEqual(lead._gh_branch_prs("o", "n", "b"), [{"state": "merged", "sha": "a1"}])
        self.assertIn("all", run.call_args.args[0])
        for proc in (subprocess.CompletedProcess([], 1, "", "boom"), subprocess.CompletedProcess([], 0, "nope", "")):
            with mock.patch.object(lead.subprocess, "run", return_value=proc):
                self.assertIsNone(lead._gh_branch_prs("o", "n", "b"))

    def test_moved_branch_survives_the_delete(self):
        sha = self.branch("task/VEN-2-merged")
        seed = self.dir / "seed"
        git(seed, "fetch", "-q", "origin")
        git(seed, "switch", "-q", "-c", "task/VEN-2-merged", "origin/task/VEN-2-merged")
        git(seed, "commit", "-q", "--allow-empty", "-m", "later")
        git(seed, "push", "-q", "origin", "task/VEN-2-merged")
        self.gh_confirms({"task/VEN-2-merged": sha})
        with mock.patch.object(lead, "_remote_task_heads", return_value={"task/VEN-2-merged": sha}):
            result = lead.cmd_prune(self.config, prs_file=self.prs_file(
                [{"head": "task/VEN-2-merged", "sha": sha, "state": "merged"}]))
        self.assertFalse(result["ok"])
        self.assertTrue(self.on_origin("task/VEN-2-merged"))
        self.assertTrue(self.is_local("task/VEN-2-merged"))

    def test_unreachable_repo_is_an_error_and_others_go_on(self):
        sha = self.branch("task/VEN-2-merged")
        self.config.repos["broken/repo"] = self.dir / "nowhere"
        self.gh_confirms({"task/VEN-2-merged": sha})
        result = lead.cmd_prune(self.config, prs_file=self.prs_file(
            [{"head": "task/VEN-2-merged", "sha": sha, "state": "merged"}]))
        self.assertFalse(result["ok"])
        self.assertTrue(result["errors"][0].startswith("broken/repo: "))
        self.assertFalse(self.on_origin("task/VEN-2-merged"))

    def test_stale_or_bad_prs_file_is_refused(self):
        path = self.prs_file([])
        with self.assertRaises(lead.LeadError):
            lead.load_prs_file(path, now=lead.now_utc() + timedelta(hours=1))
        path.write_text('{"venture/ii": [{"head": "x"}]}')
        with self.assertRaises(lead.LeadError):
            lead.load_prs_file(path)

    def cli(self, *argv):
        config = self.dir / "cfg.toml"
        config.write_text(f'[repos]\n"venture/ii" = "{self.repo}"\n')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--config", str(config), "prune", *argv])
        return code, json.loads(out.getvalue())

    @contextlib.contextmanager
    def gh_says(self, answer, ready=True):
        """gh as the file-sourced origin check sees it: `answer` (or answer(branch)) for every branch.
        Yields the `_gh_ready` mock, so a test can count how often gh was asked for."""
        reply = answer if callable(answer) else (lambda branch: answer)
        with mock.patch.object(lead, "_gh_ready", return_value=ready) as gh_ready, \
                mock.patch.object(lead, "_origin_slug", return_value=("o", "n")), \
                mock.patch.object(lead, "_gh_branch_prs", side_effect=lambda o, n, b: reply(b)):
            yield gh_ready

    def forget_local(self, name):
        git(self.repo, "branch", "-q", "-D", name)

    NOT_CONFIRMED = "origin: PR state not confirmed by gh"

    def test_forged_merged_file_cannot_delete_a_branch_with_an_open_pr_on_origin(self):
        sha = self.branch("task/VEN-2-forged")
        prs = [{"head": "task/VEN-2-forged", "sha": sha, "state": "merged"}]
        with self.gh_says([{"state": "open", "sha": sha}]):
            result = lead.cmd_prune(self.config, prs_file=self.prs_file(prs))
        repo = result["repos"]["venture/ii"]
        self.assertTrue(result["ok"], result)
        self.assertEqual(repo["pr_source"], "file")
        self.assertTrue(self.on_origin("task/VEN-2-forged"))
        self.assertIn({"branch": "task/VEN-2-forged", "reason": self.NOT_CONFIRMED}, repo["keep"])
        # the local ref still goes because its sha equals the origin sha (local_safe), with no push at all
        self.assertEqual(repo["delete"], [{"branch": "task/VEN-2-forged", "reason": "PR merged",
                                           "remote": None, "local": sha}])
        self.assertFalse(self.is_local("task/VEN-2-forged"))

    def test_without_gh_origin_stays_and_the_local_ref_goes(self):
        sha = self.branch("task/VEN-2-merged")  # setUp: _gh_ready is False
        result = lead.cmd_prune(self.config, prs_file=self.prs_file(
            [{"head": "task/VEN-2-merged", "sha": sha, "state": "merged"}]))
        repo = result["repos"]["venture/ii"]
        self.assertTrue(result["ok"], result)
        self.assertTrue(self.on_origin("task/VEN-2-merged"))
        self.assertFalse(self.is_local("task/VEN-2-merged"))
        self.assertEqual(repo["keep"], [{"branch": "task/VEN-2-merged", "reason": self.NOT_CONFIRMED}])
        self.assertEqual([(d["remote"], d["local"]) for d in repo["delete"]], [(None, sha)])

    def test_origin_only_branch_is_kept_and_not_listed_for_delete_without_gh(self):
        sha = self.branch("task/VEN-2-merged")
        self.forget_local("task/VEN-2-merged")
        result = lead.cmd_prune(self.config, prs_file=self.prs_file(
            [{"head": "task/VEN-2-merged", "sha": sha, "state": "closed"}]))
        repo = result["repos"]["venture/ii"]
        self.assertTrue(result["ok"], result)
        self.assertTrue(self.on_origin("task/VEN-2-merged"))
        self.assertEqual(repo["delete"], [])
        self.assertEqual(repo["keep"], [{"branch": "task/VEN-2-merged", "reason": self.NOT_CONFIRMED}])

    def test_every_unconfirmed_gh_answer_keeps_origin(self):
        other = "0" * 40
        answers = {
            "empty list": lambda sha: [],
            "gh could not say": lambda sha: None,
            "an open PR": lambda sha: [{"state": "open", "sha": sha}],
            "merged, but at another sha": lambda sha: [{"state": "merged", "sha": other}],
            "merged at the sha plus an open PR": lambda sha: [{"state": "merged", "sha": sha},
                                                              {"state": "open", "sha": sha}],
        }
        for number, (label, answer) in enumerate(answers.items(), start=10):
            with self.subTest(label):
                name = f"task/VEN-{number}-x"
                sha = self.branch(name)
                prs = [{"head": name, "sha": sha, "state": "merged"}]
                with self.gh_says(lambda branch, answer=answer, sha=sha: answer(sha)):
                    result = lead.cmd_prune(self.config, prs_file=self.prs_file(prs))
                repo = result["repos"]["venture/ii"]
                self.assertTrue(self.on_origin(name))
                self.assertIn({"branch": name, "reason": self.NOT_CONFIRMED}, repo["keep"])
                self.assertEqual([d["remote"] for d in repo["delete"] if d["branch"] == name], [None])

    def test_gh_confirmation_deletes_origin_and_local(self):
        for number, state in enumerate(("merged", "closed"), start=20):
            with self.subTest(state=state):
                name = f"task/VEN-{number}-x"
                sha = self.branch(name)
                prs = [{"head": name, "sha": sha, "state": "merged"}]
                with self.gh_says([{"state": state, "sha": sha}]):
                    result = lead.cmd_prune(self.config, prs_file=self.prs_file(prs))
                repo = result["repos"]["venture/ii"]
                self.assertEqual(repo["pr_source"], "file")
                self.assertEqual(repo["delete"], [{"branch": name, "reason": "PR merged", "remote": sha, "local": sha}])
                self.assertEqual(repo["keep"], [])
                self.assertFalse(self.on_origin(name))
                self.assertFalse(self.is_local(name))

    def test_gh_is_asked_once_for_several_origin_deletes(self):
        names = ["task/VEN-30-a", "task/VEN-31-b", "task/VEN-32-c"]
        heads = {name: self.branch(name) for name in names}
        prs = [{"head": name, "sha": sha, "state": "merged"} for name, sha in heads.items()]
        with self.gh_says(lambda branch: [{"state": "merged", "sha": heads[branch]}]) as gh_ready:
            result = lead.cmd_prune(self.config, prs_file=self.prs_file(prs))
        self.assertEqual(gh_ready.call_count, 1)
        self.assertEqual(len(result["repos"]["venture/ii"]["delete"]), 3)
        self.assertFalse(any(self.on_origin(name) for name in names))

    def test_gh_is_not_asked_when_the_file_deletes_nothing_on_origin(self):
        opened = self.branch("task/VEN-2-open")
        old = self.branch("task/VEN-4-old", push=False, date=datetime.now(timezone.utc) - timedelta(days=9))
        git(self.repo, "push", "-q", "origin", f"{old}:refs/heads/main")  # its commit is on origin
        git(self.repo, "fetch", "-q", "origin")
        prs = [{"head": "task/VEN-2-open", "sha": opened, "state": "open"}]
        with self.gh_says(None) as gh_ready:
            lead.cmd_prune(self.config, prs_file=self.prs_file(prs))
        self.assertFalse(self.is_local("task/VEN-4-old"))  # a local-only delete needs no gh
        self.assertEqual(gh_ready.call_count, 0)

    def test_forged_file_in_a_dry_run_reports_origin_as_kept_and_deletes_nothing(self):
        sha = self.branch("task/VEN-2-forged")
        self.forget_local("task/VEN-2-forged")
        prs = [{"head": "task/VEN-2-forged", "sha": sha, "state": "merged"}]
        with self.gh_says([{"state": "open", "sha": sha}]):
            result = lead.cmd_prune(self.config, dry_run=True, prs_file=self.prs_file(prs))
        repo = result["repos"]["venture/ii"]
        self.assertTrue(result["dry_run"])
        self.assertEqual(repo["delete"], [])
        self.assertEqual(repo["keep"], [{"branch": "task/VEN-2-forged", "reason": self.NOT_CONFIRMED}])
        self.assertTrue(self.on_origin("task/VEN-2-forged"))

    LOCAL_NOT_CONFIRMED = "local: PR state not confirmed by gh"

    def test_forged_merged_file_cannot_delete_the_only_copy_of_unpushed_work(self):
        """The forged `merged` record carries the local sha: without it on origin, the file's word is not enough."""
        wip = self.branch("task/VEN-2-wip", push=False, message="VEN-2: WIP (timeout)")
        plain = self.branch("task/VEN-3-unpushed", push=False)
        prs = [{"head": "task/VEN-2-wip", "sha": wip, "state": "merged"},
               {"head": "task/VEN-3-unpushed", "sha": plain, "state": "closed"}]
        for ready in (False, True):  # no gh, and a gh that knows no such PR
            with self.subTest(gh_ready=ready), self.gh_says([], ready=ready):
                result = lead.cmd_prune(self.config, prs_file=self.prs_file(prs))
                repo = result["repos"]["venture/ii"]
                self.assertTrue(result["ok"], result)
                self.assertEqual(repo["delete"], [])
                for name in ("task/VEN-2-wip", "task/VEN-3-unpushed"):
                    self.assertTrue(self.is_local(name))
                    self.assertIn({"branch": name, "reason": self.LOCAL_NOT_CONFIRMED}, repo["keep"])

    def pushed_then_extended(self, name):
        """A branch on origin at X with one more local commit Y that was never pushed; returns (X, Y)."""
        pushed = self.branch(name)
        git(self.repo, "switch", "-q", name)
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "unpushed work")
        git(self.repo, "switch", "-q", "main")
        return pushed, git(self.repo, "rev-parse", name)

    def test_gh_confirming_the_origin_sha_does_not_delete_a_later_unpushed_local_commit(self):
        """Origin sits at the head X of a really merged PR, the local branch at Y (unpushed, on top of X); the forged
        file lists both. gh knows only X: the origin ref goes, the local one stays."""
        name = "task/VEN-2-extended"
        pushed, local = self.pushed_then_extended(name)
        prs = [{"head": name, "sha": pushed, "state": "merged"}, {"head": name, "sha": local, "state": "merged"}]
        with self.gh_says([{"state": "merged", "sha": pushed}]):
            result = lead.cmd_prune(self.config, prs_file=self.prs_file(prs))
        repo = result["repos"]["venture/ii"]
        self.assertTrue(result["ok"], result)
        self.assertEqual(repo["delete"], [{"branch": name, "reason": "PR merged", "remote": pushed, "local": None}])
        self.assertIn({"branch": name, "reason": self.LOCAL_NOT_CONFIRMED}, repo["keep"])
        self.assertFalse(self.on_origin(name))
        self.assertEqual(git(self.repo, "rev-parse", name), local)

    def test_gh_confirming_both_shas_deletes_both_refs(self):
        name = "task/VEN-2-extended"
        pushed, local = self.pushed_then_extended(name)
        prs = [{"head": name, "sha": pushed, "state": "merged"}, {"head": name, "sha": local, "state": "merged"}]
        with self.gh_says([{"state": "merged", "sha": pushed}, {"state": "closed", "sha": local}]):
            result = lead.cmd_prune(self.config, prs_file=self.prs_file(prs))
        self.assertEqual(result["repos"]["venture/ii"]["keep"], [])
        self.assertFalse(self.on_origin(name))
        self.assertFalse(self.is_local(name))

    def test_gh_confirmation_deletes_an_unpushed_local_branch(self):
        wip = self.branch("task/VEN-2-wip", push=False, message="VEN-2: WIP (timeout)")
        prs = [{"head": "task/VEN-2-wip", "sha": wip, "state": "merged"}]
        with self.gh_says([{"state": "merged", "sha": wip}]):
            result = lead.cmd_prune(self.config, prs_file=self.prs_file(prs))
        self.assertEqual(result["repos"]["venture/ii"]["delete"],
                         [{"branch": "task/VEN-2-wip", "reason": "PR merged", "remote": None, "local": wip}])
        self.assertFalse(self.is_local("task/VEN-2-wip"))

    def test_local_branch_reachable_from_origin_base_goes_without_gh(self):
        sha = self.branch("task/VEN-2-merged", push=False)
        git(self.repo, "push", "-q", "origin", f"{sha}:refs/heads/main")  # merged into main, no task branch on origin
        git(self.repo, "fetch", "-q", "origin")
        result = lead.cmd_prune(self.config, prs_file=self.prs_file(
            [{"head": "task/VEN-2-merged", "sha": sha, "state": "merged"}]))
        self.assertEqual([d["branch"] for d in result["repos"]["venture/ii"]["delete"]], ["task/VEN-2-merged"])
        self.assertFalse(self.is_local("task/VEN-2-merged"))

    def test_not_a_github_origin_keeps_origin_and_local_deletes_go_on(self):
        """gh is ready but origin is no GitHub repository (the test's is a directory): no error for the repo."""
        pushed = self.branch("task/VEN-2-pushed")
        unpushed = self.branch("task/VEN-3-unpushed", push=False)
        prs = [{"head": "task/VEN-2-pushed", "sha": pushed, "state": "merged"},
               {"head": "task/VEN-3-unpushed", "sha": unpushed, "state": "merged"}]
        with mock.patch.object(lead, "_gh_ready", return_value=True), \
                mock.patch.object(lead, "_gh_branch_prs") as gh_prs:
            result = lead.cmd_prune(self.config, prs_file=self.prs_file(prs))
        repo = result["repos"]["venture/ii"]
        gh_prs.assert_not_called()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["errors"], [])
        self.assertTrue(self.on_origin("task/VEN-2-pushed"))
        self.assertFalse(self.is_local("task/VEN-2-pushed"))  # its sha is on origin
        self.assertTrue(self.is_local("task/VEN-3-unpushed"))
        self.assertIn({"branch": "task/VEN-2-pushed", "reason": self.NOT_CONFIRMED}, repo["keep"])
        self.assertIn({"branch": "task/VEN-3-unpushed", "reason": self.LOCAL_NOT_CONFIRMED}, repo["keep"])

    def test_cli_dry_run_and_error_exit(self):
        sha = self.branch("task/VEN-2-merged")
        self.gh_confirms({"task/VEN-2-merged": sha})
        path = self.prs_file([{"head": "task/VEN-2-merged", "sha": sha, "state": "merged"}])
        code, data = self.cli("--dry-run", "--prs-file", str(path))
        self.assertEqual(code, 0)
        self.assertTrue(data["dry_run"])
        self.assertTrue(self.on_origin("task/VEN-2-merged"))
        with mock.patch.object(lead, "_remote_task_heads", side_effect=lead.LeadError("offline")):
            code, data = self.cli()
        self.assertEqual(code, 3)
        self.assertEqual(data["errors"], ["venture/ii: offline"])


class AllowlistTest(unittest.TestCase):
    def test_lead_may_run_prune_and_list_prs(self):
        pane = (Path(lead.__file__).parent / "lead-pane.sh").read_text()
        self.assertIn('"Bash(venture:*)"', pane)
        self.assertIn('"mcp__github__list_pull_requests"', pane)

    def test_lead_writes_only_its_own_files_never_the_board(self):
        pane = (Path(lead.__file__).parent / "lead-pane.sh").read_text()
        for tool in ("Write", "Edit"):
            for path in ("lead-journal.md", "pr/**", "findings/**", "comments/**", "prs.json"):
                self.assertIn(f'"{tool}($rule/{path})"', pane)  # $rule: the instance's state dir as a permission path
            self.assertNotIn(f'"{tool}($rule/**)"', pane)
        self.assertNotRegex(pane, r'"(Write|Edit)\([^"]*board')

    def test_lead_has_no_merge_tool_of_github_mcp(self):
        pane = (Path(lead.__file__).parent / "lead-pane.sh").read_text()
        self.assertNotRegex(pane, r"(?i)mcp__\w*merge")
        self.assertNotIn('"mcp__github__*"', pane)
        self.assertNotIn('"mcp__github"', pane)


if __name__ == "__main__":
    unittest.main()
