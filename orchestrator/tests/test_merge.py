"""`venture merge` (ORC-22): real git against a bare origin, a fake `gh`, real test commands in the worktree."""

import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestrator import instance, lead, merge, report, runner
from orchestrator.config import Automerge, OutsideCommand
from orchestrator.tests.test_parallel import REPO, ParallelBase
from orchestrator.tests.test_review import BRANCH as REVIEW_BRANCH
from orchestrator.tests.test_review import PR_URL as REVIEW_URL
from orchestrator.tests.test_review import ReviewTestBase
from orchestrator.tests.test_runner import git

REF = "VEN-31"
BRANCH = "task/VEN-31-x"
URL = "https://github.com/venture/ii/pull/31"
ORIGIN_HEAD = "@origin"  # the fake answers with the branch head on origin at the moment of the call
GREEN = {"status": "COMPLETED", "conclusion": "SUCCESS"}
RED = {"status": "COMPLETED", "conclusion": "FAILURE"}
RUNNING = {"status": "IN_PROGRESS", "conclusion": None}
LINES = [f"line {n}\n" for n in range(30)]  # every line unique, so each spot has its own context

# Fake gh. GH_SCRIPT is {"views": [...], "merge": {...}, "prs": [...], "branch": name}. `pr view` takes the
# next answer, and the last one stays. An answer is {"exit": n}, {"raw": text} or a PR; "run" is an argv to
# start first, for what must happen during a poll. `pr merge` only logs its argv: nothing here can merge.
FAKE_GH = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time
args = sys.argv[1:]
with open(os.environ["GH_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\n")
path = os.environ["GH_SCRIPT"]
with open(path) as fh:
    script = json.load(fh)
if args[:2] == ["pr", "view"]:
    views = script["views"]
    answer = views.pop(0) if len(views) > 1 else views[0]
    with open(path, "w") as fh:
        json.dump(script, fh)
    if answer.get("run"):
        subprocess.run(answer["run"], check=True, capture_output=True)
    if "exit" in answer:
        sys.exit(answer["exit"])
    if "raw" in answer:
        print(answer["raw"])
        sys.exit(0)
    answer.pop("run", None)
    if answer.get("headRefOid") == "@origin":
        answer["headRefOid"] = subprocess.run(
            ["git", "--git-dir", os.environ["GH_ORIGIN"], "rev-parse", script["branch"]],
            check=True, capture_output=True, text=True).stdout.strip()
    print(json.dumps(answer))
elif args[:2] == ["pr", "merge"]:
    merge = script["merge"]
    time.sleep(merge["sleep"])
    sys.stderr.write(merge["stderr"])
    sys.exit(merge["exit"])
elif args[:2] == ["pr", "list"]:
    print(json.dumps(script["prs"]))
'''


# Fake `claude` for the merge's test run: the one Bash rule of --settings is the command, which it runs the way the
# Bash tool would (a shell, in its cwd, with its own environment) and reports as stream-json tool_use / tool_result.
# FAKE_MERGE_MODE: run (default), skip (no tool call, claims success), twice (the command twice), other (another
# command, not run), forge (the right command, an invented green result, not run), cut (ran, but the result is an
# error with the script's last line missing), limit, crash (no events, exit 1). It does not confine anything.
FAKE_MERGE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
if os.path.isdir(os.path.join(os.getcwd(), "orchestrator", "tests")):  # the real worktree: a test forgot its cwd
    sys.exit("fake claude started in the repository's own worktree")
args = sys.argv[1:]
if args == ["--version"]:
    print("2.1.0 (Claude Code, fake)")
    sys.exit(0)
settings = json.load(open(args[args.index("--settings") + 1]))
rules = [rule for rule in settings["permissions"]["allow"] if rule.startswith("Bash(")]
command = rules[0][len("Bash("):-1]
mode = os.environ.get("FAKE_MERGE_MODE", "run")
with open(os.environ["FAKE_MERGE_RECORD"], "a") as fh:
    fh.write(json.dumps({"argv": args, "cwd": os.getcwd(), "settings": settings, "command": command,
                         "env": dict(os.environ)}) + "\n")

def event(**fields):
    print(json.dumps(fields), flush=True)

def use(number, text):
    event(type="assistant", message={"content": [{"type": "tool_use", "id": f"toolu_{number}", "name": "Bash",
                                                 "input": {"command": text}}]})

def result(number, text, is_error=False):
    event(type="user", message={"content": [{"type": "tool_result", "tool_use_id": f"toolu_{number}",
                                             "content": text, "is_error": is_error}]})

def run():
    proc = subprocess.run(command, shell=True, capture_output=True, text=True, cwd=os.getcwd())
    return proc.stdout + proc.stderr, proc.returncode

event(type="system", subtype="init", session_id="s")
if mode == "crash":
    sys.exit(1)
if mode == "limit":
    event(type="result", subtype="success", is_error=True, result="Claude AI usage limit reached|4102444800")
    sys.exit(0)
if mode == "skip":
    event(type="result", subtype="success", is_error=False, result="All tests passed. MERGE_TESTS_OK 123",
          total_cost_usd=0.01, num_turns=1)
    sys.exit(0)
if mode == "other":
    use(1, "echo MERGE_TESTS_OK 123")
    result(1, "MERGE_TESTS_OK 123")
elif mode == "forge":
    use(1, command)
    result(1, "$ tests\nMERGE_TESTS_OK 0000")
elif mode == "twice":
    for number in (1, 2):
        use(number, command)
        out, code = run()
        result(number, out, code != 0)
else:
    use(1, command)
    out, code = run()
    if mode == "cut":
        result(1, f"Exit code 137\n{out.splitlines()[0]}", True)
    else:  # the real tool puts "Exit code N" before the output of a failed command
        result(1, out if code == 0 else f"Exit code {code}\n{out}", code != 0)
event(type="result", subtype="success", is_error=False, result="done", total_cost_usd=0.01, num_turns=2)
'''


def install_merge_claude(bin_dir: Path) -> None:
    """The merge's fake `claude` in place of whatever the test base put on PATH."""
    (bin_dir / "claude").write_text(FAKE_MERGE_CLAUDE)
    (bin_dir / "claude").chmod(0o755)


def view(state="OPEN", head=ORIGIN_HEAD, rollup=(GREEN,), **extra):
    return {"state": state, "headRefOid": head, "baseRefName": "main", "statusCheckRollup": list(rollup), **extra}


def moved_line(spot: int) -> str:
    """LINES with `line 3` moved to index `spot`: -U0 shows the same -/+ pair for every far enough spot."""
    rest = [line for line in LINES if line != "line 3\n"]
    return "".join(rest[:spot] + ["line 3\n"] + rest[spot:])


def with_line(*numbers: int) -> str:
    """LINES with the given lines rewritten."""
    return "".join(f"edited {n}\n" if n in numbers else line for n, line in enumerate(LINES))


def worktree_root() -> Path:
    return instance.worktree_root().resolve()


class FakeGh:
    """Mixed into a LeadTestBase: the fake gh first on PATH, and a clock that does not wait."""
    gh_branch = BRANCH

    def install_gh(self):
        bin_dir = self.dir / "bin"
        (bin_dir / "gh").write_text(FAKE_GH)
        (bin_dir / "gh").chmod(0o755)
        self.assertEqual(shutil.which("gh"), str(bin_dir / "gh"))  # a real gh must be out of reach
        self.gh_log = self.dir / "gh.jsonl"
        self.gh_script = self.dir / "gh.json"
        patcher = mock.patch.dict(os.environ, {"GH_LOG": str(self.gh_log), "GH_SCRIPT": str(self.gh_script),
                                               "GH_ORIGIN": str(self.origin)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.gh(view())

    def fake_clock(self):
        """Only lead's name: time.sleep itself stays real for subprocess and for the tests' own polling."""
        self.sleeps = []
        for name, value in (("time", SimpleNamespace(sleep=self.sleeps.append, monotonic=time.monotonic)),
                            ("CI_TIMEOUT_SEC", 0)):
            patcher = mock.patch.object(merge, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def gh(self, *views, merge_exit=0, merge_stderr="", merge_sleep=0, prs=()):
        self.gh_script.write_text(json.dumps({
            "views": list(views), "branch": self.gh_branch, "prs": list(prs),
            "merge": {"exit": merge_exit, "stderr": merge_stderr, "sleep": merge_sleep}}))

    def gh_calls(self):
        if not self.gh_log.exists():
            return []
        return [json.loads(line) for line in self.gh_log.read_text().splitlines()]

    def merge_calls(self):
        return [call for call in self.gh_calls() if call[:2] == ["pr", "merge"]]

    def view_count(self):
        return sum(call[:2] == ["pr", "view"] for call in self.gh_calls())

    def state_rows(self):
        path = lead.state_dir() / "runs.csv"
        if not path.exists():
            return []
        with path.open(newline="", encoding="utf-8") as fh:
            return [row for row in csv.DictReader(fh) if row["event"] == "merge"]


class MergeBase(FakeGh, ParallelBase):
    def setUp(self):
        super().setUp()
        self.install_gh()
        self.fake_clock()
        install_merge_claude(self.dir / "bin")
        self.carrier = self.dir / "carrier.jsonl"  # one line per run of the carrier
        patcher = mock.patch.dict(os.environ, {"FAKE_MERGE_RECORD": str(self.carrier)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name, value in (("_gh_ready", True), ("_origin_slug", ("venture", "ii"))):  # origin is a local path
            patcher = mock.patch.object(lead, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.gh_ready = lead._gh_ready
        self.config.automerge = Automerge(enabled=True, sensitive=["hooks/*"], tests={REPO: [self.touch("ran")]})
        self.head = self.make_pr_branch(BRANCH, "feature", "branch\n")
        self.seed_go()

    def seed_go(self):
        git(self.repo, "fetch", "-q", "origin")
        lead._merge_write(REF, {"repo": str(self.repo), "branch": BRANCH, "pr": URL, "go": {
            "diff_id": merge._diff_id(self.repo, "origin/main", f"origin/{BRANCH}"), "at": lead.iso()}})

    def change(self, start, target, files=None, mv=None):
        """One commit on `start`, force-pushed as branch `target`; returns its sha."""
        seed = self.dir / "seed"
        git(seed, "fetch", "-q", "origin")
        git(seed, "checkout", "-q", "-B", "scratch", start)
        for path, content in (files or {}).items():
            (seed / path).parent.mkdir(parents=True, exist_ok=True)
            (seed / path).write_bytes(content if isinstance(content, bytes) else content.encode())
            git(seed, "add", path)
        if mv:
            git(seed, "mv", *mv)
        git(seed, "commit", "-qm", f"to {target}")
        git(seed, "push", "-qf", "origin", f"scratch:{target}")
        return git(seed, "rev-parse", "HEAD")

    def move_ref(self, branch, sha):
        """An argv that moves a branch on origin, for a test command or a gh poll to run mid-merge."""
        return ["git", "--git-dir", str(self.origin), "update-ref", f"refs/heads/{branch}", sha]

    def touch(self, name):
        """A test command that adds a line to a file, so the file counts its runs."""
        return ["python3", "-c", f"open({str(self.dir / name)!r}, 'a').write('x\\n')"]

    def runs_of(self, name):
        path = self.dir / name
        return len(path.read_text().splitlines()) if path.exists() else 0

    def gated(self, flag):
        """A test command counted in `ran`, green only while the file `flag` exists."""
        return ["python3", "-c", f"import os; open({str(self.dir / 'ran')!r}, 'a').write('x\\n'); "
                                 f"raise SystemExit(0 if os.path.exists({str(self.dir / flag)!r}) else 1)"]

    def tests(self, *commands):
        self.config.automerge.tests = {REPO: list(commands)}

    def carrier_runs(self):
        if not self.carrier.exists():
            return []
        return [json.loads(line) for line in self.carrier.read_text().splitlines()]

    def merge(self):
        return merge.cmd_merge(self.config, REF)

    def origin_head(self):
        return git(self.origin, "rev-parse", BRANCH)

    def entry(self):
        return lead._merge_entries().get(REF)

    def assert_refused(self, out, reason, next_step, merges=0):
        self.assertEqual((out.get("ok"), out.get("reason"), out.get("next")), (False, reason, next_step), out)
        self.assertEqual(len(self.merge_calls()), merges)
        self.assertTrue(out["detail"])

    def assert_no_merge_worktree(self):
        self.assertEqual(list(worktree_root().glob(f"{REF}-merge-*")), [])
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain").count("worktree "), 1)
        self.assertNotIn(BRANCH, lead._worktree_branches(self.repo))

    def assert_merged(self, out, head):
        self.assertEqual((out.get("ok"), out.get("outcome"), out.get("head")), (True, "Done", head), out)
        self.assertEqual(self.merge_calls()[-1], ["pr", "merge", URL, "--squash", "--match-head-commit", head])


class EarlyRefusalTest(MergeBase):
    """Each refusal before the rebase: nothing moved, no test ran, no merge call."""

    def tearDown(self):
        self.assertEqual(self.runs_of("ran"), 0)
        self.assertEqual(self.origin_head(), self.head)

    def test_disabled_leaves_no_merge_json_and_never_asks_gh(self):
        lead.merge_path().unlink()
        self.config.automerge.enabled = False
        out = self.merge()
        self.assert_refused(out, "disabled", "wait")
        self.assertIs(out["notify"], False)
        self.assertFalse(lead.merge_path().exists())
        self.assertEqual(self.gh_calls(), [])

    def test_disabled_outranks_a_stored_go(self):
        self.config.automerge.enabled = False
        before = self.entry()
        self.assert_refused(self.merge(), "disabled", "wait")
        self.assertEqual(self.entry(), before)

    def test_no_go_without_an_entry(self):
        lead._merge_write(REF, None)
        self.assert_refused(self.merge(), "no_go", "human")
        self.assertEqual(self.gh_calls(), [])

    def test_no_go_on_a_reason_stub(self):
        lead._merge_write(REF, {"reason": "closed"})
        out = self.merge()
        self.assert_refused(out, "no_go", "human")
        self.assertTrue(out["notify"])
        self.assertEqual(self.entry(), {"reason": "no_go", "next": "human"})

    def test_bad_ref_is_an_error_not_a_stub(self):
        with self.assertRaises(lead.LeadError):
            merge.cmd_merge(self.config, "VEN 31; rm")
        self.assertEqual(list(lead._merge_entries()), [REF])

    def test_no_gh(self):
        self.gh_ready.return_value = False
        out = self.merge()
        self.assert_refused(out, "no_gh", "wait")
        self.assertEqual((out["repo"], out["branch"], out["pr"]), (str(self.repo), BRANCH, URL))
        self.assertEqual(self.gh_calls(), [])

    def test_pr_unknown(self):
        for answer in ({"exit": 1}, {"raw": "not json"}, {"raw": '{"state": "OPEN"}'}, {"raw": "[]"}):
            with self.subTest(answer):
                self.gh(answer)
                self.assert_refused(self.merge(), "pr_unknown", "wait")

    def test_closed(self):
        self.gh(view(state="CLOSED"))
        self.assert_refused(self.merge(), "closed", "human")

    def test_no_tests(self):
        for tests in ({}, {REPO: []}):
            with self.subTest(tests):
                self.config.automerge.tests = tests
                self.assert_refused(self.merge(), "no_tests", "human")

    def test_no_tests_outranks_a_fake_green(self):
        self.tests()
        self.gh(view(rollup=()))
        self.assert_refused(self.merge(), "no_tests", "human")

    def test_busy_branch_stays_in_its_worktree(self):
        place = self.dir / "elsewhere"
        git(self.repo, "worktree", "add", "-q", "-B", BRANCH, str(place), f"origin/{BRANCH}")
        self.assert_refused(self.merge(), "busy", "wait")
        self.assertTrue(place.exists())

    def test_a_rebase_worktree_on_the_branch_is_busy(self):
        place = worktree_root() / f"{REF}-rebase-x"
        place.parent.mkdir(parents=True)
        git(self.repo, "worktree", "add", "-q", "-B", BRANCH, str(place), f"origin/{BRANCH}")
        self.assert_refused(self.merge(), "busy", "wait")
        self.assertTrue(place.exists())

    def test_a_refusal_keeps_the_go(self):
        go = self.entry()["go"]
        self.gh({"exit": 1})
        self.merge()
        self.assertEqual(self.entry()["go"], go)


class SensitiveTest(MergeBase):
    def refused(self, *paths):
        before = self.origin_head()
        out = self.merge()
        self.assert_refused(out, "sensitive", "human")
        self.assertEqual(out["paths"], list(paths))
        self.assertEqual(self.runs_of("ran"), 0)
        self.assertEqual(self.origin_head(), before)
        self.assert_no_merge_worktree()

    def test_plain_path(self):
        self.change(f"origin/{BRANCH}", BRANCH, {"hooks/guard.sh": "x\n"})
        self.seed_go()
        self.refused("hooks/guard.sh")

    def test_rename_out_of_a_sensitive_path_counts_the_old_side(self):
        self.change("origin/main", "main", {"hooks/guard.sh": "#!/bin/sh\nexit 0\n"})
        self.change("origin/main", BRANCH, mv=("hooks/guard.sh", "guard.sh"))
        self.seed_go()
        self.refused("hooks/guard.sh")

    def test_non_ascii_path(self):
        self.change(f"origin/{BRANCH}", BRANCH, {"hooks/einstellung-ü.sh": "x\n"})
        self.seed_go()
        self.refused("hooks/einstellung-ü.sh")

    def test_outranks_a_stale_go(self):
        self.change(f"origin/{BRANCH}", BRANCH, {"hooks/guard.sh": "x\n"})  # after the GO, so the diff differs too
        self.refused("hooks/guard.sh")

    def test_pure_match(self):
        paths = ["hooks/a.sh", "src/a.py", ".env"]
        self.assertEqual(merge.sensitive_paths(paths, ["hooks/*", ".env"]), [".env", "hooks/a.sh"])
        self.assertEqual(merge.sensitive_paths(paths, []), [])


LEDGER_DOC = "---\nenforced-in:\n  - src/ledger.py\n---\n# Billing\nBody.\n"


class DomainSensitiveTest(MergeBase):
    """ORC-23: the `enforced-in` paths of the domain files on origin/main are sensitive, though not in the config."""

    def domain_main(self, files):
        """Put these files on origin/main, then rebuild the PR branch from it (touching `files` of the branch)."""
        self.change("origin/main", "main", files)

    def branch(self, files):
        self.change("origin/main", BRANCH, files)
        self.seed_go()
        return self.origin_head()

    def refused(self, *paths):
        before = self.origin_head()
        out = self.merge()
        self.assert_refused(out, "sensitive", "human")
        self.assertEqual(out["paths"], list(paths))
        self.assertEqual(self.runs_of("ran"), 0)
        self.assertEqual(self.origin_head(), before)
        self.assert_no_merge_worktree()

    def merged(self, head):
        out = self.merge()
        self.assert_merged(out, head)
        self.assertEqual(self.runs_of("ran"), 1)

    def test_a_path_enforced_in_a_domain_file_is_sensitive(self):
        self.assertNotIn("src/ledger.py", self.config.automerge.sensitive)
        self.domain_main({".claude/docs/domain/billing.md": LEDGER_DOC})
        self.branch({"src/ledger.py": "x\n"})
        self.refused("src/ledger.py")

    def test_the_same_path_is_fine_without_the_domain_file(self):
        self.branch({"src/ledger.py": "x\n"})
        self.merged(self.origin_head())

    def test_an_unrelated_path_is_not_sensitive(self):
        self.domain_main({".claude/docs/domain/billing.md": LEDGER_DOC})
        head = self.branch({"src/other.py": "x\n"})
        self.merged(head)

    def test_only_the_enforced_path_is_listed_among_the_touched_ones(self):
        self.domain_main({".claude/docs/domain/billing.md": LEDGER_DOC})
        self.branch({"src/ledger.py": "x\n", "src/other.py": "y\n"})
        self.refused("src/ledger.py")

    def test_the_config_list_still_applies_beside_the_domain_list(self):
        self.domain_main({".claude/docs/domain/billing.md": LEDGER_DOC})
        self.branch({"src/ledger.py": "x\n", "hooks/guard.sh": "y\n"})
        self.refused("hooks/guard.sh", "src/ledger.py")

    def test_a_branch_cannot_drop_its_path_by_editing_the_domain_file(self):
        self.domain_main({".claude/docs/domain/billing.md": LEDGER_DOC})
        self.branch({".claude/docs/domain/billing.md": "---\nenforced-in: []\n---\n# Billing\n",
                     "src/ledger.py": "x\n"})
        self.refused(".claude/docs/domain/billing.md", "src/ledger.py")

    def test_a_domain_file_only_on_the_branch_does_not_count(self):
        self.branch({".claude/docs/domain/new.md": "---\nenforced-in:\n  - src/new.py\n---\n",
                     "src/new.py": "x\n"})
        self.refused(".claude/docs/domain/new.md")  # its own paths are not sensitive; the file itself is

    def test_a_domain_file_is_sensitive_whatever_the_config_says(self):
        """ORC-41: not only when `.claude/docs/domain/*` is in `[automerge] sensitive`."""
        self.assertNotIn(".claude/docs/domain/*", self.config.automerge.sensitive)
        self.domain_main({".claude/docs/domain/billing.md": LEDGER_DOC})
        self.branch({".claude/docs/domain/billing.md": LEDGER_DOC + "More.\n"})
        self.refused(".claude/docs/domain/billing.md")

    def test_a_domain_file_is_sensitive_in_a_repo_without_domain_files(self):
        self.branch({".claude/docs/domain/new.md": "# New\n"})
        self.refused(".claude/docs/domain/new.md")

    def test_a_path_with_a_bracket_is_sensitive(self):
        """ORC-41: `[id]` is a path, not an fnmatch character class that never matches itself."""
        path = "app/api/pay/[id]/route.ts"
        self.domain_main({".claude/docs/domain/pay.md": f"---\nenforced-in:\n  - {path}\n---\n"})
        self.branch({path: "x\n", "app/api/pay/i/route.ts": "y\n"})
        self.refused(path)

    def test_an_unparsed_enforced_in_protects_everything(self):
        """ORC-41: a key with content that gives no path is not read as an empty list."""
        self.domain_main({".claude/docs/domain/pay.md": "---\nenforced-in:\n  - ''\n---\n"})
        self.branch({"src/anything.py": "x\n"})
        self.refused("src/anything.py")

    def test_a_directory_entry_covers_the_files_below_it(self):
        self.domain_main({".claude/docs/domain/billing.md": "---\nenforced-in:\n  - src/billing/\n---\n"})
        self.branch({"src/billing/x.py": "x\n", "src/billing/deep/y.py": "y\n", "src/billing.py": "z\n"})
        self.refused("src/billing/deep/y.py", "src/billing/x.py")

    def test_a_directory_entry_does_not_cover_a_sibling_with_the_same_prefix(self):
        self.domain_main({".claude/docs/domain/billing.md": "---\nenforced-in:\n  - src/billing/\n---\n"})
        head = self.branch({"src/billing_old/x.py": "x\n"})
        self.merged(head)

    def test_the_template_is_ignored(self):
        self.domain_main({".claude/docs/domain/_TEMPLATE.md": "---\nenforced-in:\n  - src/example.py\n---\n"})
        head = self.branch({"src/example.py": "x\n"})
        self.merged(head)

    def test_every_domain_file_counts(self):
        self.domain_main({".claude/docs/domain/billing.md": LEDGER_DOC,
                          ".claude/docs/domain/auth.md": "---\nenforced-in: [src/auth.py, 'src/login.py']\n---\n"})
        self.branch({"src/auth.py": "x\n", "src/login.py": "y\n"})
        self.refused("src/auth.py", "src/login.py")

    def test_a_domain_file_without_frontmatter_makes_nothing_sensitive(self):
        self.domain_main({".claude/docs/domain/notes.md": "# Notes\nNo key here.\n"})
        head = self.branch({"src/ledger.py": "x\n"})
        self.merged(head)

    def test_a_domain_file_with_the_key_outside_frontmatter_protects_everything(self):
        """ORC-63 F5: the key is there but no opening `---`: it is not read, so every path is protected."""
        self.domain_main({".claude/docs/domain/notes.md": "enforced-in:\n  - src/ledger.py\n"})
        self.branch({"src/ledger.py": "x\n"})
        self.refused("src/ledger.py")

    def test_a_file_that_is_not_markdown_in_the_domain_dir_is_ignored(self):
        self.domain_main({".claude/docs/domain/billing.txt": LEDGER_DOC})
        head = self.branch({"src/ledger.py": "x\n"})
        self.merged(head)

    def test_domain_sensitive_reads_origin_main(self):
        self.assertEqual(merge.domain_sensitive(self.repo), [".claude/docs/domain/*"])
        self.domain_main({".claude/docs/domain/billing.md": LEDGER_DOC})
        git(self.repo, "fetch", "-q", "origin")
        self.assertEqual(merge.domain_sensitive(self.repo), [".claude/docs/domain/*", "src/ledger.py", "src/ledger.py/*"])

    def test_a_path_without_a_slash_covers_the_files_below_it(self):
        self.domain_main({".claude/docs/domain/pay.md": "---\nenforced-in: [src/Withdrawal]\n---\n"})
        self.branch({"src/Withdrawal/Handler.php": "x\n"})
        self.refused("src/Withdrawal/Handler.php")

    def test_a_sibling_with_the_same_prefix_of_a_path_without_a_slash_is_fine(self):
        self.domain_main({".claude/docs/domain/pay.md": "---\nenforced-in: [src/Withdrawal]\n---\n"})
        head = self.branch({"src/Withdrawal2/x.php": "x\n"})
        self.merged(head)

    def fetch_broad(self, base="main"):
        git(self.repo, "fetch", "-q", "origin")
        broad = {}
        return merge.domain_sensitive(self.repo, base, broad), broad

    def domain_symlink(self, name):
        """A symlink (mode 120000) in the domain dir on origin/main."""
        self.main_entry(f"{merge.DOMAIN_DIR}/{name}")

    def main_entry(self, rel, gitlink=False):
        """A symlink (mode 120000), or a gitlink (160000), at `rel` on origin/main."""
        seed = self.dir / "seed"
        git(seed, "fetch", "-q", "origin")
        git(seed, "checkout", "-q", "-B", "scratch", "origin/main")
        path = seed / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if gitlink:
            git(seed, "update-index", "--add", "--cacheinfo", f"160000,{git(seed, 'rev-parse', 'HEAD')},{rel}")
        else:
            os.symlink("elsewhere.txt", path)
            git(seed, "add", rel)
        git(seed, "commit", "-qm", "entry")
        git(seed, "push", "-qf", "origin", "scratch:main")

    def test_broad_lists_a_domain_file_with_an_unparseable_enforced_in_once(self):
        bad = ".claude/docs/domain/bad.md"
        self.domain_main({bad: "---\nenforced-in: [a.py] x\n---\n", ".claude/docs/domain/ok.md": LEDGER_DOC})
        patterns, broad = self.fetch_broad()
        self.assertEqual(broad, {bad: merge._WHY_QUOTE})
        self.assertIn("*", patterns)

    def test_broad_over_the_union_of_main_and_the_base_branch(self):
        bad, bad2 = ".claude/docs/domain/bad.md", ".claude/docs/domain/bad2.md"
        self.domain_main({bad: "---\nenforced-in: [a.py] x\n---\n"})
        self.change("origin/main", "release", {bad2: "---\nenforced-in:\n  - a.py\n  [b.py]\n---\n"})
        patterns, broad = self.fetch_broad("release")
        self.assertEqual(list(broad), [bad, bad2])  # `bad` is on both revs and is listed once
        self.assertIn("*", patterns)

    def test_broad_stays_empty_when_every_file_parses(self):
        self.domain_main({".claude/docs/domain/billing.md": LEDGER_DOC,
                          ".claude/docs/domain/none.md": "---\nenforced-in: []\n---\n"})
        patterns, broad = self.fetch_broad()
        self.assertEqual((broad, patterns), ({}, [".claude/docs/domain/*", "src/ledger.py", "src/ledger.py/*"]))

    def test_the_template_is_not_listed_as_broad(self):
        self.domain_main({".claude/docs/domain/_TEMPLATE.md": "---\nenforced-in: [a.py] x\n---\n"})
        patterns, broad = self.fetch_broad()
        self.assertEqual((broad, patterns), ({}, [".claude/docs/domain/*"]))

    def test_a_symlinked_domain_file_protects_everything_and_is_listed(self):
        self.domain_symlink("link.md")
        patterns, broad = self.fetch_broad()
        self.assertEqual(broad, {".claude/docs/domain/link.md": merge._WHY_NOT_FILE})
        self.assertIn("*", patterns)

    def test_a_symlinked_domain_file_refuses_every_path(self):
        self.domain_symlink("link.md")
        self.branch({"src/anything.py": "x\n"})
        self.refused("src/anything.py")

    def assert_entry_protects_everything(self, rel, gitlink=False):
        """ORC-63 F6: an entry under the domain dir that is no regular file gives `*` and is listed."""
        self.main_entry(rel, gitlink)
        patterns, broad = self.fetch_broad()
        self.assertEqual(list(broad), [rel])
        parent_or_domain_dir = rel in (".claude", ".claude/docs", merge.DOMAIN_DIR)
        self.assertEqual(broad[rel], merge._WHY_NOT_DIR if parent_or_domain_dir else merge._WHY_NOT_FILE)
        self.assertIn("*", patterns)

    def test_a_symlinked_subdirectory_protects_everything(self):
        self.assert_entry_protects_everything(f"{merge.DOMAIN_DIR}/sub")

    def test_a_symlink_that_is_no_markdown_protects_everything(self):
        self.assert_entry_protects_everything(f"{merge.DOMAIN_DIR}/notes.txt")

    def test_a_gitlink_in_the_domain_dir_protects_everything(self):
        self.assert_entry_protects_everything(f"{merge.DOMAIN_DIR}/module", gitlink=True)

    def test_a_domain_dir_that_is_a_symlink_protects_everything(self):
        self.assert_entry_protects_everything(merge.DOMAIN_DIR)

    def test_a_domain_dir_that_is_a_gitlink_protects_everything(self):
        self.assert_entry_protects_everything(merge.DOMAIN_DIR, gitlink=True)

    def test_a_parent_of_the_domain_dir_that_is_a_symlink_protects_everything(self):
        self.assert_entry_protects_everything(".claude/docs")

    def test_a_parent_of_the_domain_dir_that_is_a_gitlink_protects_everything(self):
        self.assert_entry_protects_everything(".claude", gitlink=True)

    def test_a_symlinked_subdirectory_refuses_every_path(self):
        self.main_entry(f"{merge.DOMAIN_DIR}/sub")
        self.branch({"src/anything.py": "x\n"})
        self.refused("src/anything.py")

    def test_a_regular_file_that_is_no_markdown_stays_ignored(self):
        self.domain_main({".claude/docs/domain/notes.txt": "x\n", ".claude/docs/domain/sub/deep.md": LEDGER_DOC})
        patterns, broad = self.fetch_broad()
        self.assertEqual((broad, patterns), ({}, [".claude/docs/domain/*", "src/ledger.py", "src/ledger.py/*"]))

    def test_an_upper_case_extension_is_read(self):
        self.domain_main({".claude/docs/domain/Billing.MD": LEDGER_DOC})
        self.assertEqual(self.fetch_broad()[0], [".claude/docs/domain/*", "src/ledger.py", "src/ledger.py/*"])

    def test_without_broad_the_result_is_the_same(self):
        """`broad` only collects: with a dict, with None and by default the patterns are the one expected list."""
        self.domain_main({".claude/docs/domain/bad.md": "---\nenforced-in: [a.py] x\n---\n"})
        git(self.repo, "fetch", "-q", "origin")
        expected = [".claude/docs/domain/*", "*"]
        self.assertEqual(merge.domain_sensitive(self.repo, "main", None), expected)
        self.assertEqual(merge.domain_sensitive(self.repo), expected)
        patterns, broad = self.fetch_broad()
        self.assertEqual(patterns, expected)
        self.assertEqual(list(broad), [".claude/docs/domain/bad.md"])  # and the dict did collect

    def broad_detail(self, files):
        """The `detail` of the `sensitive` refusal of a PR that touches `src/x.py`, with `files` on origin/main."""
        self.domain_main(files)
        self.branch({"src/x.py": "x\n"})
        out = self.merge()
        self.assert_refused(out, "sensitive", "human")
        self.assertEqual(out["paths"], ["src/x.py"])
        return out["detail"]

    def test_the_refusal_names_the_broad_domain_file(self):
        detail = self.broad_detail({".claude/docs/domain/bad.md": "---\nenforced-in: [a.py] x\n---\n"})
        self.assertIn("The PR touches sensitive files: src/x.py.", detail)
        self.assertIn(".claude/docs/domain/bad.md", detail)
        self.assertIn("all files are protected", detail)

    def test_the_refusal_names_an_empty_item_as_the_reason(self):
        """ORC-64 F9, F12: `[,]` is a key with content and no path."""
        detail = self.broad_detail({".claude/docs/domain/bad.md": "---\nenforced-in: [,]\n---\n"})
        self.assertTrue(detail.endswith(f"all files are protected: .claude/docs/domain/bad.md — {merge._WHY_EMPTY}."),
                        detail)
        self.assertNotIn("fix", detail)

    def test_the_refusal_for_an_intended_star_does_not_say_the_file_is_broken(self):
        """ORC-64 F9: `enforced-in: ['*']` is written on purpose; the advice "fix its frontmatter" is wrong for it."""
        detail = self.broad_detail({".claude/docs/domain/all.md": "---\nenforced-in: ['*']\n---\n"})
        self.assertTrue(detail.endswith(f"all files are protected: .claude/docs/domain/all.md — {merge._WHY_STAR}."), detail)
        self.assertNotIn("fix", detail)

    def test_the_refusal_for_a_symlinked_domain_file_is_not_a_frontmatter_hint(self):
        """ORC-64 F9: a symlink has no frontmatter to fix."""
        self.domain_symlink("link.md")
        self.branch({"src/x.py": "x\n"})
        out = self.merge()
        self.assert_refused(out, "sensitive", "human")
        self.assertIn(f".claude/docs/domain/link.md — {merge._WHY_NOT_FILE}", out["detail"])
        self.assertIn("symlink", out["detail"])
        self.assertNotIn("frontmatter", out["detail"])

    def test_the_refusal_lists_every_broad_file_with_its_own_reason(self):
        detail = self.broad_detail({".claude/docs/domain/a.md": "---\nenforced-in: [,]\n---\n",
                                    ".claude/docs/domain/b.md": "---\nenforced-in: ['*']\n---\n"})
        self.assertIn(f".claude/docs/domain/a.md — {merge._WHY_EMPTY}; .claude/docs/domain/b.md — {merge._WHY_STAR}.",
                      detail)

    def test_the_causes_of_one_file_are_told_apart_from_the_files(self):
        """ORC-73 n2: the files of the detail are joined by "; ", the causes of one file by ", " (`_WHY_STAR` has
        a `;`)."""
        odd = "---\nenforced-in:\n  - ../a.py\n  key: value\n---\n"
        detail = self.broad_detail({".claude/docs/domain/all.md": "---\nenforced-in: ['*', '**/']\n---\n",
                                    ".claude/docs/domain/odd.md": odd})
        self.assertIn(f".claude/docs/domain/all.md — {merge._WHY_STAR}, {merge._WHY_ALL}; "
                      f".claude/docs/domain/odd.md — {merge._WHY_NOT_ITEM}, {merge._WHY_BAD_PATH}.", detail)

    def test_the_advice_for_a_domain_dir_that_is_no_directory_is_not_a_file_advice(self):
        """ORC-73 m3, n1: a domain dir (or its parent) is replaced by a directory; a symlink under it, which may point
        at a file or a subdirectory, by either."""
        self.assertIn("directory", merge._WHY_NOT_FILE)
        self.assertIn("replace it with a regular file or a directory", merge._WHY_NOT_FILE)
        self.assertIn("replace it with a regular directory", merge._WHY_NOT_DIR)
        self.assertNotIn("regular file", merge._WHY_NOT_DIR)
        self.assertIn("file", merge._WHY_NOT_DIR)  # it may be a regular file too
        self.main_entry(merge.DOMAIN_DIR)
        self.branch({"src/x.py": "x\n"})
        out = self.merge()
        self.assert_refused(out, "sensitive", "human")
        self.assertIn(f"{merge.DOMAIN_DIR} — {merge._WHY_NOT_DIR}", out["detail"])

    def test_the_refusal_without_a_broad_file_ends_after_the_file_list(self):
        self.domain_main({".claude/docs/domain/billing.md": LEDGER_DOC})
        self.branch({"src/ledger.py": "x\n"})
        out = self.merge()
        self.assert_refused(out, "sensitive", "human")
        self.assertEqual(out["paths"], ["src/ledger.py"])
        self.assertEqual(out["detail"], "The PR touches sensitive files: src/ledger.py.")


class EnforcedInTest(unittest.TestCase):
    def test_block_list(self):
        text = "---\nname: x\nenforced-in:\n  - src/a.py\n  - scripts/b.sh\nowner: me\n---\n"
        self.assertEqual(merge.enforced_in(text), ["src/a.py", "src/a.py/*", "scripts/b.sh", "scripts/b.sh/*"])

    def test_inline_list_with_quotes(self):
        text = "---\nenforced-in: [src/a.py, 'src/b c.py', \"src/d.py\"]\n---\n"
        self.assertEqual(merge.enforced_in(text), ["src/a.py", "src/a.py/*", "src/b c.py", "src/b c.py/*",
                                                   "src/d.py", "src/d.py/*"])

    def test_quoted_block_items(self):
        self.assertEqual(merge.enforced_in("---\nenforced-in:\n  - 'a.py'\n  - \"b.py\"\n---\n"),
                         ["a.py", "a.py/*", "b.py", "b.py/*"])

    def test_comments_are_dropped(self):
        text = "---\nenforced-in:  # why\n  # - hidden.py\n  - a.py  # note\n  - b.py\n---\n"
        self.assertEqual(merge.enforced_in(text), ["a.py", "a.py/*", "b.py", "b.py/*"])

    def test_the_lists_of_other_keys_are_not_picked_up(self):
        text = "---\ntags:\n  - first\nenforced-in:\n  - a.py\nowner:\n  - bob\nenforced-in-notes:\n  - z.py\n---\n"
        self.assertEqual(merge.enforced_in(text), ["a.py", "a.py/*"])
        self.assertEqual(merge.enforced_in("---\nenforced-in-notes: [z.py]\nowner:\n  - bob\n---\n"), [])

    def test_empty_values(self):
        for text in ("---\nenforced-in:\n---\n", "---\nenforced-in: []\n---\n", "---\nenforced-in:\nother: x\n---\n"):
            with self.subTest(text):
                self.assertEqual(merge.enforced_in(text), [])

    def test_no_frontmatter(self):
        for text in ("", "# Title\n", "# Title\nNo key.\n"):
            with self.subTest(text):
                self.assertEqual(merge.enforced_in(text), [])

    def test_list_at_column_zero(self):
        self.assertEqual(merge.enforced_in("---\nenforced-in:\n- a.py\n- b.py\nowner: me\n- z.py\n---\n"),
                         ["a.py", "a.py/*", "b.py", "b.py/*"])

    def test_body_after_the_closing_line_is_ignored(self):
        text = "---\nenforced-in:\n  - a.py\n---\n\n```\n---\nenforced-in: [c.py]\n```\n"
        self.assertEqual(merge.enforced_in(text), ["a.py", "a.py/*"])
        # ORC-69 F3: an unfenced key-like line in the body may be one more list: it is not read, so `*` (was: ignored)
        text = "---\nenforced-in:\n  - a.py\n---\nenforced-in:\n  - b.py\n" + text[text.index("\n```"):]
        self.assertEqual(merge._enforced_in(text), (["*"], [merge._WHY_NOT_READ]))

    def test_a_trailing_slash_means_the_whole_directory(self):
        self.assertEqual(merge.enforced_in("---\nenforced-in:\n  - src/billing/\n  - a.py\n---\n"),
                         ["src/billing/*", "a.py", "a.py/*"])
        self.assertTrue(merge.sensitive_paths(["src/billing/x/y.py"], merge.enforced_in(
            "---\nenforced-in: [src/billing/]\n---\n")))

    def test_windows_line_endings(self):
        self.assertEqual(merge.enforced_in("---\r\nenforced-in:\r\n  - a.py\r\n---\r\n"), ["a.py", "a.py/*"])

    def test_a_bracket_is_escaped_and_a_star_is_not(self):
        out = merge.enforced_in("---\nenforced-in:\n  - app/api/pay/[id]/route.ts\n  - src/*.py\n  - app/[id]/\n---\n")
        self.assertEqual(out, ["app/api/pay/[[]id]/route.ts", "app/api/pay/[[]id]/route.ts/*", "src/*.py",
                               "src/*.py/*", "app/[[]id]/*"])
        self.assertEqual(merge.sensitive_paths(["app/api/pay/[id]/route.ts", "app/api/pay/i/route.ts", "src/x.py",
                                                "app/[id]/y/z.ts"], out),
                         ["app/[id]/y/z.ts", "app/api/pay/[id]/route.ts", "src/x.py"])

    def test_a_bom_and_html_comments_before_the_opening_line(self):
        for prefix in ("﻿", "<!-- note -->\n", "﻿<!-- a -->\n<!--\nb\n-->\n\n", "<!-- a --> <!-- b -->\n"):
            with self.subTest(prefix):
                self.assertEqual(merge.enforced_in(prefix + "---\nenforced-in:\n  - a.py\n---\n"), ["a.py", "a.py/*"])

    def test_a_flow_list_over_several_lines(self):
        text = "---\nenforced-in: [a.py,  # first\n  'b.py',\nc.py,\n  d.py]\nowner: me\n---\n"
        self.assertEqual(merge.enforced_in(text), ["a.py", "a.py/*", "b.py", "b.py/*", "c.py", "c.py/*", "d.py",
                                                   "d.py/*"])
        self.assertEqual(merge.enforced_in("---\nenforced-in: [\n  a.py,\n  b.py\n]\n---\n"),
                         ["a.py", "a.py/*", "b.py", "b.py/*"])

    def test_a_flow_list_over_several_lines_with_a_bracket_in_a_path(self):
        out = merge.enforced_in("---\nenforced-in: [app/api/pay/[id]/route.ts,\n  src/billing.py\n]\n---\n")
        self.assertEqual(out, ["app/api/pay/[[]id]/route.ts", "app/api/pay/[[]id]/route.ts/*", "src/billing.py",
                               "src/billing.py/*"])
        self.assertEqual(merge.sensitive_paths(["src/billing.py", "src/other.py"], out), ["src/billing.py"])
        self.assertEqual(merge.enforced_in("---\nenforced-in: [a.py,\n  app/[id]/x.ts,\n  app/[id]]\nowner: me\n---\n"),
                         ["a.py", "a.py/*", "app/[[]id]/x.ts", "app/[[]id]/x.ts/*", "app/[[]id]", "app/[[]id]/*"])
        self.assertEqual(merge.enforced_in("---\nenforced-in: [app/[id]/x.ts]\n---\n"),
                         ["app/[[]id]/x.ts", "app/[[]id]/x.ts/*"])
        self.assertEqual(merge.enforced_in("---\nenforced-in: [[id]/x.ts, b.py]\n---\n"),
                         ["[[]id]/x.ts", "[[]id]/x.ts/*", "b.py", "b.py/*"])

    def test_a_hash_inside_a_path_is_not_a_comment(self):
        text = "---\nenforced-in:\n  - src/a#b.py\n  - src/c.py #note\n  - 'src/d.py' # note\n---\n"
        self.assertEqual(merge.enforced_in(text), ["src/a#b.py", "src/a#b.py/*", "src/c.py", "src/c.py/*",
                                                   "src/d.py", "src/d.py/*"])
        self.assertEqual(merge.enforced_in("---\nenforced-in: [src/a#b.py, c.py]\n---\n"),
                         ["src/a#b.py", "src/a#b.py/*", "c.py", "c.py/*"])

    def test_leading_dot_slash_and_slash_are_dropped(self):
        text = "---\nenforced-in:\n  - ./src/a.py\n  - /src/b.py\n  - .//src/c.py\n  - .github/d.yml\n  - ./lib/\n---\n"
        self.assertEqual(merge.enforced_in(text), ["src/a.py", "src/a.py/*", "src/b.py", "src/b.py/*", "src/c.py",
                                                   "src/c.py/*", ".github/d.yml", ".github/d.yml/*", "lib/*"])

    def test_a_key_with_content_and_no_path_protects_everything(self):
        for text in ("---\nenforced-in:\n  - ''\n---\n", "---\nenforced-in: ['']\n---\n",
                     "---\nenforced-in:\n  - ./\n---\n", "---\nenforced-in:\n  - /\n---\n",
                     "---\nenforced-in: [\n---\n", "---\nenforced-in:\n  key: value\n---\n",
                     "---\nenforced-in: [,]\n---\n", "---\nenforced-in: [ , , ]\n---\n",  # ORC-64 F12: a comma counts
                     "---\nenforced-in: ,\n---\n", "---\nenforced-in: , ,\n---\n",  # ORC-73 m2: so does a plain scalar
                     "---\nenforced-in:\n  []\n---\n", "---\nenforced-in:\n  [ ]\n---\n"):  # ORC-73 m4: an empty list
            with self.subTest(text):
                self.assertEqual(merge.enforced_in(text), ["*"])
        for text in ("---\nenforced-in: [a.py,]\n---\n", "---\nenforced-in: [a.py, , b.py]\n---\n"):
            with self.subTest(text):  # an empty item beside a path stays a path list
                self.assertNotIn("*", merge.enforced_in(text))
        self.assertTrue(merge.sensitive_paths(["any/where.py"], merge.enforced_in("---\nenforced-in:\n  - ''\n---\n")))

    def test_text_that_is_not_understood_protects_everything(self):
        for text in ("---\nenforced-in: [weird]name.py,\n  src/b.py\n]\n---\n",  # the list closed at `[weird]`
                     "---\nenforced-in: [a[b.py, c.py]\n---\n",  # unbalanced
                     "---\nenforced-in: [a.py]\n  b.py\n---\n",  # a line after a closed list
                     "---\nenforced-in: [a.py]\n]\n---\n",
                     "---\nenforced-in: [a.py]\n  - b.py\n---\n",
                     "---\nenforced-in: [a.py] x\n---\n",  # text after the closing bracket
                     "---\nenforced-in: [a.py,\n  b.py] x\n---\n",  # ORC-64 F13: closed on a continuation line
                     "---\nenforced-in: [a.py,\n  b.py]\n  c.py\n---\n",  # a line after a list that closed there
                     "---\nenforced-in: [a.py,\n---\n",  # a flow list unclosed at `---`
                     "---\nenforced-in: [a.py,\n",  # and at the end of the text
                     "---\nenforced-in: ['a.py, b]\n---\n",  # an unclosed quote
                     "---\nenforced-in:\n  - 'a.py\n---\n",
                     "---\nenforced-in:\n  - a.py\n  [b.py]\n---\n",  # a flow list after a block item
                     "---\nenforced-in:\n  - a.py\n",  # no closing `---`
                     "---\nenforced-in: ['a' b]\n---\n",  # stray text after a quoted item
                     "---\nenforced-in:\n  - 'a' x\n---\n",
                     "---\nenforced-in:\n[src/ledger.py, src/payments.py]\n---\n",  # a column-0 line that is no item
                     "---\nenforced-in:\n  - a.py\nsrc/b.py\n---\n",
                     "---\nenforced-in: a.py\nb.py\n---\n"):
            with self.subTest(text):
                self.assertEqual(merge.enforced_in(text), ["*"])

    def test_every_star_has_its_cause(self):
        """ORC-64 F9: `_enforced_in` names why a file gives `*`; a list without `*` has no cause."""
        for body, reason in (("enforced-in: [,]", merge._WHY_EMPTY), ("enforced-in:\n  - ''", merge._WHY_EMPTY),
                             ("enforced-in: ,", merge._WHY_EMPTY),  # ORC-73 m2
                             ("enforced-in:\n  []", merge._WHY_NEXT_EMPTY),  # ORC-73 m4: not the empty item of `[,]`
                             ("enforced-in:\n  [,]", merge._WHY_EMPTY),
                             ("enforced-in: [a.py,", merge._WHY_BRACKET), ("enforced-in: [a[b.py]", merge._WHY_BRACKET),
                             ("enforced-in: ['*']", merge._WHY_STAR), ("enforced-in: [a.py, '*']", merge._WHY_STAR),
                             ("enforced-in: [a.py] x", merge._WHY_QUOTE), ("enforced-in: ['a' b]", merge._WHY_QUOTE),
                             ("enforced-in: [{path: a.py}]", merge._WHY_NOT_PATH),
                             ("enforced-in:\n  - ../a.py", merge._WHY_BAD_PATH),
                             ("enforced-in:\n  key: value", merge._WHY_NOT_ITEM),
                             ("enforced in: [a.py]", merge._WHY_NOT_READ)):
            with self.subTest(body):
                patterns, why = merge._enforced_in(f"---\n{body}\n---\n")
                self.assertIn("*", patterns)
                self.assertEqual(why, [reason])
        patterns, why = merge._enforced_in("---\nenforced-in:\n  - a.py\n")  # no closing `---`
        self.assertEqual((patterns, why), (["*"], [merge._WHY_NO_CLOSE]))
        for text in ("---\nenforced-in: [a.py, b.py]\n---\n", "---\nenforced-in: []\n---\n", "# No key\n"):
            with self.subTest(text):
                self.assertNotIn("*", merge._enforced_in(text)[0])
                self.assertEqual(merge._enforced_in(text)[1], [])

    def test_a_comment_after_the_closing_bracket_is_fine(self):
        self.assertEqual(merge.enforced_in("---\nenforced-in: [a.py] # c\n---\n"), ["a.py", "a.py/*"])

    def test_no_closing_line_and_no_key_is_empty(self):
        for text in ("---\nname: x\n", "---\ntags:\n  - a\n", "---\n"):
            with self.subTest(text):
                self.assertEqual(merge.enforced_in(text), [])

    def test_blank_lines_before_the_opening_line(self):
        body = "---\nenforced-in:\n  - a.py\n---\n"
        for prefix in ("\n\n", "\n  \n", "<!-- a -->\n\n<!-- b -->\n\n", "﻿\n\n", "﻿\n<!-- a -->\n\n"):
            with self.subTest(prefix):
                self.assertEqual(merge.enforced_in(prefix + body), ["a.py", "a.py/*"])

    def test_the_key_is_matched_loosely(self):
        for key in ("enforced-in :", '"enforced-in":', "'enforced-in':", "Enforced-In:", "enforced_in:"):
            with self.subTest(key):
                self.assertEqual(merge.enforced_in(f"---\n{key}\n  - a.py\n---\n"), ["a.py", "a.py/*"])
        self.assertEqual(merge.enforced_in("---\nenforced-in-notes:\n  - a.py\n---\n"), [])

    def test_a_quote_hides_the_separators(self):
        self.assertEqual(merge.enforced_in("---\nenforced-in:\n  - 'src/a #b.py'\n---\n"),
                         ["src/a #b.py", "src/a #b.py/*"])
        self.assertEqual(merge.enforced_in("---\nenforced-in: ['src/a,b.py']\n---\n"),
                         ["src/a,b.py", "src/a,b.py/*"])
        self.assertEqual(merge.enforced_in("---\nenforced-in: ['a]b.py', c.py]\n---\n"),
                         ["a]b.py", "a]b.py/*", "c.py", "c.py/*"])
        self.assertEqual(merge.enforced_in("---\nenforced-in: src/a#b.py\n---\n"), ["src/a#b.py", "src/a#b.py/*"])

    def test_a_plain_apostrophe_is_part_of_a_path(self):
        for text in ("---\nenforced-in:\n  - it's.py\n---\n", "---\nenforced-in: [it's.py]\n---\n",
                     "---\nenforced-in: it's.py\n---\n"):
            with self.subTest(text):
                self.assertEqual(merge.enforced_in(text), ["it's.py", "it's.py/*"])

    def test_a_flow_list_on_the_line_after_the_key(self):
        self.assertEqual(merge.enforced_in("---\nenforced-in:\n  [a.py, b.py]\n---\n"),
                         ["a.py", "a.py/*", "b.py", "b.py/*"])
        self.assertEqual(merge.enforced_in("---\nenforced-in:\n  [a.py,\n  b.py]\nowner: me\n---\n"),
                         ["a.py", "a.py/*", "b.py", "b.py/*"])
        for text in ("---\nenforced-in:\n  - a.py\n  [b.py]\n---\n", "---\nenforced-in: a.py\n  [b.py]\n---\n"):
            with self.subTest(text):
                self.assertEqual(merge.enforced_in(text), ["*"])

    def test_an_inline_null_is_an_empty_list(self):
        for value in ("~", "null", "Null", "NULL"):
            with self.subTest(value):
                self.assertEqual(merge.enforced_in(f"---\nenforced-in: {value}\n---\n"), [])
        self.assertEqual(merge.enforced_in("---\nenforced-in: 'null'\n---\n"), ["null", "null/*"])

    def test_an_inline_scalar(self):
        self.assertEqual(merge.enforced_in("---\nenforced-in: 'a,b.py'\n---\n"), ["a,b.py", "a,b.py/*"])
        self.assertEqual(merge.enforced_in("---\nenforced-in: a.py, b.py\n---\n"),
                         ["a.py", "a.py/*", "b.py", "b.py/*"])

    def test_a_path_also_covers_what_is_below_it(self):
        self.assertEqual(merge.enforced_in("---\nenforced-in: [src/Withdrawal]\n---\n"),
                         ["src/Withdrawal", "src/Withdrawal/*"])
        self.assertEqual(merge.enforced_in("---\nenforced-in: [src/billing/]\n---\n"), ["src/billing/*"])
        out = merge.enforced_in("---\nenforced-in: [src/Withdrawal]\n---\n")
        self.assertEqual(merge.sensitive_paths(["src/Withdrawal/Handler.php", "src/Withdrawal2/x.php"], out),
                         ["src/Withdrawal/Handler.php"])

    def assert_all_protected(self, *bodies):
        for body in bodies:
            with self.subTest(body):
                self.assertEqual(merge.enforced_in(f"---\n{body}\n---\n"), ["*"])

    def test_a_quote_at_the_edge_of_an_unquoted_piece_protects_everything(self):
        """ORC-63 F1: the unquoted split does not strip quotes, so `"src/b.py"` would be a path that never matches."""
        self.assert_all_protected('enforced-in: src/a.py, "src/b.py"', "enforced-in: src/a.py, 'src/b.py'",
                                  'enforced-in:\n  - src/a.py"', "enforced-in:\n  - a.py'", "enforced-in: [a.py']",
                                  'enforced-in: [a.py, b.py"]', 'enforced-in: [a.py,\n  b.py"]')
        self.assertEqual(merge.enforced_in('---\nenforced-in: ["a.py", \'b.py\']\n---\n'),
                         ["a.py", "a.py/*", "b.py", "b.py/*"])

    def test_a_double_star_directory_may_match_no_directory(self):
        """ORC-63 F2: `**/` is also tried without itself, as fnmatch has no zero-directory `**/`."""
        out = merge.enforced_in("---\nenforced-in:\n  - src/billing/**/*.php\n  - '**/ledger.py'\n---\n")
        self.assertEqual(merge.sensitive_paths(["src/billing/Ledger.php", "src/billing/a/b/Ledger.php",
                                                "src/billing/Ledger.py", "ledger.py", "a/b/ledger.py",
                                                "src/other/ledger.php"], out),
                         ["a/b/ledger.py", "ledger.py", "src/billing/Ledger.php", "src/billing/a/b/Ledger.php"])
        self.assertEqual(merge.enforced_in("---\nenforced-in: [a/**/b/**/c.py]\n---\n"),
                         ["a/**/b/**/c.py", "a/**/b/**/c.py/*", "a/**/b/c.py", "a/**/b/c.py/*", "a/b/**/c.py",
                          "a/b/**/c.py/*", "a/b/c.py", "a/b/c.py/*"])
        self.assert_all_protected("enforced-in: [" + "x/**/" * 7 + "y.py]")

    def test_a_path_with_a_relative_segment_protects_everything(self):
        """ORC-63 F3: `..`, `.` and `//` are never normalised, so such a path would match nothing."""
        self.assert_all_protected("enforced-in:\n  - ../../../src/ledger.py", "enforced-in:\n  - src/./a.py",
                                  "enforced-in:\n  - src//a.py", "enforced-in: [.]", "enforced-in: [src/..]",
                                  "enforced-in: [a/./]", "enforced-in:\n  - a.py\n  - ../b.py")
        self.assertEqual(merge.enforced_in("---\nenforced-in: [src/a..b.py, .github/d.yml, ./e.py]\n---\n"),
                         ["src/a..b.py", "src/a..b.py/*", ".github/d.yml", ".github/d.yml/*", "e.py", "e.py/*"])

    def test_a_mapping_a_nested_list_an_alias_or_a_tag_protects_everything(self):
        """ORC-63 F4: what is not a plain path is `*`, not a literal that matches nothing."""
        self.assert_all_protected("enforced-in:\n  - path: src/ledger.py", "enforced-in:\n  - - a.py",
                                  "enforced-in:\n  - [a.py, b.py]", "enforced-in: [{path: a.py}]",
                                  "enforced-in: [a.py, [b.py]]", "enforced-in: *paths", "enforced-in:\n  - *paths",
                                  "enforced-in: &p [a.py]", "enforced-in: !!seq [a.py]", "enforced-in:\n  - !!str a.py",
                                  'enforced-in: "[a.py]"', "enforced-in:\n  - '{a: b}'", "enforced-in: - a.py",
                                  "enforced-in: a: b", "enforced-in: a.py:", "enforced-in: {a: b}",
                                  "enforced-in: a.py, b.py:", "enforced-in: [a.py, b: c]")
        self.assertEqual(merge.enforced_in("---\nenforced-in:\n  - src/a:b.py\n  - -x.py\n---\n"),
                         ["src/a:b.py", "src/a:b.py/*", "-x.py", "-x.py/*"])

    def test_a_first_character_that_yaml_reserves_protects_everything(self):
        """ORC-69 item 1: a backtick (Markdown habit: the template writes paths in them), `@`, `%`, `?`, `|`, `>` start
        no plain YAML scalar, so the item is no path that a file could match."""
        self.assert_all_protected("enforced-in:\n  - `src/ledger.py`", "enforced-in:\n  - @a.py",
                                  "enforced-in:\n  - %a.py", "enforced-in:\n  - ? a", "enforced-in:\n  - |x",
                                  "enforced-in:\n  - >x", "enforced-in: [`src/ledger.py`, b.py]",
                                  "enforced-in: `src/ledger.py`", "enforced-in: |", "enforced-in: >",
                                  "enforced-in: [@a.py]", "enforced-in: ?a.py")
        self.assertEqual(merge.enforced_in("---\nenforced-in: [src/a`b.py, src/c@d.py, e%f.py, g?.py]\n---\n"),
                         ["src/a`b.py", "src/a`b.py/*", "src/c@d.py", "src/c@d.py/*", "e%f.py", "e%f.py/*", "g?.py",
                          "g?.py/*"])

    def test_a_flow_indicator_as_the_first_character_protects_everything(self):
        """ORC-69 F8: `,` `]` `}` start no plain scalar either."""
        self.assert_all_protected("enforced-in:\n  - ,src/ledger.py", "enforced-in:\n  - }a.py",
                                  "enforced-in:\n  - ]a.py", "enforced-in: [}a.py]", "enforced-in: [a.py, }b.py]")
        self.assertEqual(merge.enforced_in("---\nenforced-in: [a}b.py, c.py]\n---\n"),
                         ["a}b.py", "a}b.py/*", "c.py", "c.py/*"])

    def test_a_tab_after_a_colon_or_a_dash_is_a_mapping_or_a_nested_list(self):
        """ORC-69 item 3: any blank counts, not only a space."""
        self.assert_all_protected("enforced-in:\n  - path:\tsrc/ledger.py", "enforced-in:\n  - -\ta.py",
                                  "enforced-in:\n  - -", "enforced-in: [a.py, b:\tc]", "enforced-in: a:\tb")

    def test_a_typographic_quote_or_a_backslash_protects_everything(self):
        """ORC-69 item 4: such an item is a literal that no file matches."""
        self.assert_all_protected("enforced-in:\n  - “src/ledger.py”", "enforced-in:\n  - ‘a.py’",
                                  "enforced-in:\n  - a.py”", "enforced-in:\n  - ’a.py", "enforced-in: [“a.py”, b.py]",
                                  "enforced-in:\n  - src\\Billing\\Ledger.php", "enforced-in: [src\\a.php]",
                                  'enforced-in:\n  - "src\\Billing.php"', "enforced-in:\n  - 'src\\Billing.php'")
        self.assertEqual(merge.enforced_in("---\nenforced-in: [it’s.py]\n---\n"), ["it’s.py", "it’s.py/*"])

    def test_every_common_quote_at_the_edge_of_an_item_protects_everything(self):
        """ORC-69 F1: guillemets, low and single-angle quotes, full-width quotes and primes; `(` is no quote."""
        self.assert_all_protected("enforced-in:\n  - «src/ledger.py»", "enforced-in:\n  - „src/ledger.py“",
                                  "enforced-in:\n  - ‚a.py‘", "enforced-in:\n  - ‹a.py›", "enforced-in:\n  - ＂a.py＂",
                                  "enforced-in:\n  - ＇a.py＇", "enforced-in:\n  - ″a.py″", "enforced-in:\n  - ′a.py′",
                                  "enforced-in: [«a.py», b.py]", "enforced-in: a.py»", "enforced-in:\n  - a.py″")
        self.assertEqual(merge.enforced_in("---\nenforced-in:\n  - (group)/page.tsx\n---\n"),
                         ["(group)/page.tsx", "(group)/page.tsx/*"])

    def test_a_key_spelled_with_other_blanks_or_dashes_or_as_a_complex_key_is_key_like(self):
        """ORC-69 item 5."""
        for key in ("enforced\tin: [a.py]", "enforced  in: [a.py]", "enforced\u2212in: [a.py]",
                    "enforced\u2010in: [a.py]", "enforced \u2212 in: [a.py]", "enforced--in: [a.py]",
                    "? enforced-in\n: [a.py]", "{enforced-in: [a.py]}", "{ 'enforced-in': [a.py] }"):
            with self.subTest(key):
                self.assertEqual(merge._enforced_in(f"---\n{key}\n---\n"), (["*"], [merge._WHY_NOT_READ]))
        self.assertEqual(merge.enforced_in("---\nenforced-in-notes: [a.py]\nname: {unenforced: 1}\n---\n"), [])

    def test_the_words_of_a_complex_key_or_a_flow_line_need_a_word_boundary(self):
        """ORC-69 F4: `unenforced` or a prose `enforced yet` is no key; `? enforced-in` and `{enforced-in: ..}` are."""
        for text in ("---\nname: x\n  - {status: unenforced}\n---\n", "---\n{note: not enforced yet}\n---\n",
                     "---\nname: x\n---\n? is this enforced yet\n"):
            with self.subTest(text):
                self.assertEqual(merge.enforced_in(text), [])
        for text in ("---\n? enforced-in\n: [a.py]\n---\n", "---\n{enforced-in: [a.py]}\n---\n"):
            with self.subTest(text):
                self.assertEqual(merge._enforced_in(text), (["*"], [merge._WHY_NOT_READ]))

    def test_a_key_in_decoration_or_with_a_look_alike_separator_is_key_like(self):
        """ORC-69 F2: typographic quotes, backticks, emphasis, a table row, a full-width colon, an invisible or
        exotic dash between the words: the line is not read as the key but is key-like, so `*`."""
        for text in ("---\n“enforced-in”: [src/ledger.py]\n---\n", "---\n`enforced-in`: [src/ledger.py]\n---\n",
                     "---\n«enforced-in»: [src/ledger.py]\n---\n", "---\nenforced-in： [a.py]\n---\n",
                     "**enforced-in:** src/ledger.py\n", "| enforced-in | src/ledger.py |\n",
                     "---\nname: x\n---\n| enforced-in | src/ledger.py |\n", "ENFORCED-IN: [a.py]\n",
                     *(f"---\nenforced{sep}in: [a.py]\n---\n" for sep in "\u00ad\u200b\u2043\ufe58")):
            with self.subTest(text):
                self.assertEqual(merge._enforced_in(text), (["*"], [merge._WHY_NOT_READ]))
        self.assertEqual(merge.enforced_in("---\nenforced-in-notes: [a.py]\n---\nenforced index: x\n"), [])

    def test_a_star_path_must_be_quoted(self):
        """ORC-69 item 7: unquoted, a leading `*` is an alias and a leading `[` a list; quoted, both are paths."""
        self.assert_all_protected("enforced-in:\n  - *.sql", "enforced-in:\n  - **/ledger.py",
                                  "enforced-in: &p\n  - a.py", "enforced-in:\n  - [id]/page.tsx",
                                  'enforced-in:\n  - "[slug]"', "enforced-in:\n  - '{a}'")
        self.assertEqual(merge.enforced_in("---\nenforced-in:\n  - '[slug]/'\n---\n"), ["[[]slug]/*"])
        self.assertEqual(merge.enforced_in("---\nenforced-in:\n  - '*.sql'\n  - '**/ledger.py'\n---\n"),
                         ["*.sql", "*.sql/*", "**/ledger.py", "**/ledger.py/*", "ledger.py", "ledger.py/*"])

    def test_a_double_star_directory_alone_is_every_file(self):
        """ORC-69 item 8: `**/` gave `**/*`, an empty pattern and `/*`: none matched a root file."""
        for body in ("enforced-in: ['**/']", "enforced-in: ['**']", 'enforced-in:\n  - "/**/"',
                     "enforced-in:\n  - '**/**/'", "enforced-in: [a.py, '**/']"):
            with self.subTest(body):
                out = merge.enforced_in(f"---\n{body}\n---\n")
                self.assertIn("*", out)
                self.assertNotIn("", out)
                self.assertEqual(merge.sensitive_paths(["root.py", "a/b.py"], out), ["a/b.py", "root.py"])
        self.assertEqual(merge.enforced_in("---\nenforced-in: ['**/']\n---\n"), ["*"])
        self.assertEqual(merge._enforced_in("---\nenforced-in: ['**/']\n---\n"), (["*"], [merge._WHY_ALL]))
        self.assertEqual(merge._enforced_in("---\nenforced-in: ['**']\n---\n"), (["*"], [merge._WHY_ALL]))
        self.assertEqual(merge._enforced_in("---\nenforced-in: ['*', '**/']\n---\n")[1],
                         [merge._WHY_STAR, merge._WHY_ALL])
        self.assertEqual(merge.enforced_in("---\nenforced-in: ['a/**/']\n---\n"), ["a/**/*", "a/*"])
        # ORC-69 N7: `**/*` alone is every file too, and it is not a `*` the file lists
        self.assertEqual(merge._enforced_in("---\nenforced-in: ['**/*']\n---\n"), (["*"], [merge._WHY_ALL]))
        self.assertEqual(merge._enforced_in("---\nenforced-in: ['*']\n---\n"), (["*"], [merge._WHY_STAR]))
        self.assertEqual(merge.enforced_in("---\nenforced-in: ['a/**/*']\n---\n"), ["a/**/*", "a/*"])

    def test_the_key_not_read_from_the_frontmatter_protects_everything(self):
        """ORC-63 F5 and F7: no key found, but a line that looks like one."""
        for text in ("enforced-in:\n  - a.py\n",  # no opening `---`
                     "# Title\n---\nenforced-in: [a.py]\n---\n",  # a heading before the frontmatter
                     "---\ndomain:\n  enforced-in: [a.py]\n---\n",  # a nested key
                     "---\n  enforced-in: [a.py]\n---\n",  # an indented key
                     "---\n\tenforced-in: [a.py]\n---\n",  # a key after a tab
                     "  ---\n  enforced-in: [a.py]\n  ---\n",  # indented frontmatter
                     "---\nenforced in: [a.py]\n---\n", "---\nenforcedIn: [a.py]\n---\n",
                     "---\nenforced–in: [a.py]\n---\n", "---\n'enforced in': [a.py]\n---\n",
                     "---\nname: x\n---\n# Body\nenforced-in: [a.py]\n"):  # the key in the body, none in the frontmatter
            with self.subTest(text):
                self.assertEqual(merge.enforced_in(text), ["*"])

    def test_a_line_that_only_resembles_the_key_does_not_protect_everything(self):
        for text in ("---\nname: x\n---\n```\nenforced-in: [a.py]\n```\n",
                     "---\nname: x\n---\n~~~yaml\nenforced-in: [a.py]\n~~~\n",
                     "---\nenforced-in-notes: [a.py]\n---\n", "Mentions enforced-in: in prose\n"):
            with self.subTest(text):
                self.assertEqual(merge.enforced_in(text), [])

    def test_a_fence_hides_a_key_like_line_only_in_the_body_of_a_closed_frontmatter(self):
        """ORC-69 item 2: a file with no frontmatter (a README with the example, a copy of the template with its
        frontmatter wrapped in a fence) or an unclosed one has no body to skip fences in."""
        template = ("# Title\n\n```yaml\n---\ndomain-area: x\nenforced-in:\n  - src/ledger.py\n---\n```\n\nText.\n")
        for text in (template, "~~~yaml\nenforced-in: [a.py]\n~~~\n", "```yaml\n---\nenforced-in: [a.py]\n---\n```\n",
                     "---\nname: x\n```\nenforced in: [a.py]\n```\n"):  # an opened frontmatter, no closing `---`
            with self.subTest(text):
                patterns, why = merge._enforced_in(text)
                self.assertEqual((patterns, why), (["*"], [merge._WHY_NOT_READ]))

    def test_a_fence_needs_its_own_marker_length_and_indent(self):
        """ORC-69 item 10: a ``` line inside a ~~~ fence, a shorter marker, an info string or a 4-blank indent does
        not close or open a fence."""
        head = "---\nname: x\n---\n"
        hidden = "enforced-in: [a.py]\n"
        for body in (f"```\n{hidden}```\n", f"~~~\n{hidden}~~~\n", f"````\n```\n{hidden}````\n",  # closed by a longer one
                     f"~~~\n```\n{hidden}~~~\n", f"   ```\n{hidden}   ```\n", f"```\n{hidden}```  \n",
                     f"```\n```x\n{hidden}```\n"):  # an info string does not close a fence: the key stays inside
            with self.subTest(body):
                self.assertEqual(merge.enforced_in(head + body), [])
        for body in (f"~~~\n```\n~~~\n{hidden}```\n",  # ``` does not close ~~~, the second ~~~ does: the key is outside
                     f"````\n```\n````\n{hidden}",  # a shorter marker does not close
                     f"    ```\n{hidden}    ```\n",  # indented code, not a fence
                     f"``` a`b\n{hidden}"):  # a backtick in the info string: no fence at all
            with self.subTest(body):
                self.assertEqual(merge.enforced_in(head + body), ["*"])

    def test_a_key_like_line_besides_a_key_without_content_protects_everything(self):
        """ORC-69 item 6: the empty top-level key does not hide a nested or indented one."""
        for text in ("---\nenforced-in:\ndomain:\n  enforced-in: [a.py]\n---\n",
                     "---\nenforced-in: []\nother:\n  enforced-in: [a.py]\n---\n",
                     "---\nenforced-in: ~\nother:\n  enforced-in: [a.py]\n---\n"):
            with self.subTest(text):
                self.assertEqual(merge._enforced_in(text), (["*"], [merge._WHY_NOT_READ]))
        self.assertEqual(merge.enforced_in("---\nenforced-in:\n---\n"), [])  # the key itself is not "another" line

    def test_a_key_like_line_besides_a_key_with_content_protects_everything(self):
        """ORC-69 F3: a second spelling or a nested key may be one more list; a fenced one in the body is skipped."""
        for text in ("---\nenforced-in: [a.py]\nenforced in: [b.py]\n---\n",
                     "---\nenforced-in: [a.py]\nbilling:\n  enforced-in: [b.py]\n---\n",
                     "---\nenforced-in:\n  - a.py\nowner:\n  enforced-in: [b.py]\n---\n",
                     "---\nenforced-in: [a.py]\n---\n| enforced-in | b.py |\n"):
            with self.subTest(text):
                self.assertEqual(merge._enforced_in(text), (["*"], [merge._WHY_NOT_READ]))
        self.assertEqual(merge.enforced_in("---\nenforced-in: [a.py]\n---\n```\nenforced in: [b.py]\n```\n"),
                         ["a.py", "a.py/*"])

    def test_a_key_in_a_flow_mapping_anywhere_on_the_line_protects_everything(self):
        """ORC-69 N1: the flow spelling of a nested key (`billing:\\n  enforced-in: ..` gives `*` too)."""
        for text in ("---\nbilling: {enforced-in: [src/ledger.py]}\n---\n",
                     "---\nrules: [{enforced-in: [src/ledger.py]}]\n---\n",
                     '---\ndomain: { "enforced-in": [a.py] }\n---\n'):
            with self.subTest(text):
                self.assertEqual(merge.enforced_in(text), ["*"])

    def test_an_equals_sign_ends_the_key_too(self):
        """ORC-69 N2: TOML frontmatter, or `=` in a YAML one."""
        for text in ('+++\nenforced-in = ["src/ledger.py"]\n+++\n', "---\nenforced-in = [a.py]\n---\n"):
            with self.subTest(text):
                self.assertEqual(merge.enforced_in(text), ["*"])

    def test_a_key_after_an_anchor_or_tag_and_a_heading_of_the_words_protect_everything(self):
        """ORC-69 N3: `&k enforced-in: [..]`, `!!str enforced-in: [..]` and a Markdown heading `## Enforced in`."""
        for text in ("---\n&k enforced-in: [a.py]\n---\n", "---\n!!str enforced-in: [a.py]\n---\n",
                     "---\n! &k enforced-in: [a.py]\n---\n", "---\n&k !!str enforced-in: [a.py]\n---\n",
                     "---\n&k \"!enforced-in\": [a.py]\n---\n",
                     "## Enforced in\n- src/ledger.py\n", "---\nname: x\n---\n# Enforced in  \n- src/ledger.py\n"):
            with self.subTest(text):
                self.assertEqual(merge.enforced_in(text), ["*"])
        for text in ("---\nenforced-in-notes: [a.py]\n---\n", "---\nenforced index: x\n---\n"):
            with self.subTest(text):
                self.assertEqual(merge.enforced_in(text), [])

    def test_a_long_run_of_anchor_or_tag_marks_is_matched_in_linear_time(self):
        """ORC-69 R1: the anchor/tag branch of `_KEY_LIKE` must not backtrack quadratically."""
        for line in ("!" * 200_000, "&" * 200_000, "! " * 100_000, "&x " * 70_000, "_" * 200_000,
                     "& " * 100_000 + "x", "!x" * 100_000):
            with self.subTest(line[:6]):
                start = time.monotonic()
                self.assertFalse(merge._key_like([line], set(), 0))
                self.assertLess(time.monotonic() - start, 2)

    def test_a_body_bullet_after_a_closed_frontmatter_is_not_a_pattern(self):
        """ORC-69 N10: the closing `---` ends the list; a bullet below it is body text."""
        self.assertEqual(merge.enforced_in("---\nenforced-in:\n  - a.py\n---\n- b.py\n"), ["a.py", "a.py/*"])

    def test_an_indented_dashes_line_does_not_close_the_frontmatter(self):
        """ORC-63 F5: `---` inside a block scalar of another key is text; only a column-0 `---` closes."""
        text = "---\nscope: |\n  first\n  ---\n  more\nenforced-in: [a.py]\n---\n"
        self.assertEqual(merge.enforced_in(text), ["a.py", "a.py/*"])
        self.assertEqual(merge.enforced_in("---\nenforced-in: [a.py]\n---  \nbody\n"), ["a.py", "a.py/*"])


class StaleGoTest(MergeBase):
    def refused(self):
        self.assert_refused(self.merge(), "stale_go", "human")
        self.assertEqual(self.runs_of("ran"), 0)
        self.assert_no_merge_worktree()

    def test_commit_after_the_go(self):
        self.change(f"origin/{BRANCH}", BRANCH, {"late": "late\n"})
        self.refused()

    def test_whitespace_only_change(self):
        self.change(f"origin/{BRANCH}", BRANCH, {"feature": "branch \n"})
        self.refused()

    def test_round_without_diff_id(self):
        entry = self.entry()
        lead._merge_write(REF, {**entry, "go": {"diff_id": None, "at": entry["go"]["at"]}})
        self.refused()

    def test_rebase_that_changes_the_diff(self):
        self.change("origin/main", BRANCH, {"feature": "branch\n", "dup": "same\n"})
        self.seed_go()
        pushed = self.origin_head()
        self.change("origin/main", "main", {"dup": "same\n"})  # the rebase drops this file from the branch's diff
        self.refused()
        self.assertEqual(self.origin_head(), pushed)

    def test_clean_rebase_next_to_mains_edits_keeps_the_go(self):
        lines = [f"line {n}\n" for n in range(20)]
        self.change("origin/main", "main", {"shared": "".join(lines)})
        branch_side = lines.copy()
        branch_side[15] = "branch\n"
        self.change("origin/main", BRANCH, {"shared": "".join(branch_side)})
        self.seed_go()
        self.change("origin/main", "main", {"shared": "new top\n" + "".join(lines)})  # moves the hunk's offset
        self.assert_merged(self.merge(), self.origin_head())
        self.assertEqual(self.runs_of("ran"), 1)
        self.assertEqual(git(self.origin, "show", f"{BRANCH}:shared").splitlines()[0], "new top")

    def test_push_moving_a_line_elsewhere_after_the_go(self):
        self.change("origin/main", "main", {"shared": "".join(LINES)})
        self.change("origin/main", BRANCH, {"shared": moved_line(14)})
        self.seed_go()
        self.change("origin/main", BRANCH, {"shared": moved_line(24)})
        self.refused()
        self.assertEqual(self.entry()["next"], "human")

    def test_main_edit_inside_the_context_refuses_after_a_clean_rebase(self):
        self.change("origin/main", "main", {"shared": "".join(LINES)})
        self.change("origin/main", BRANCH, {"shared": with_line(15)})
        self.seed_go()
        pushed = self.origin_head()
        self.change("origin/main", "main", {"shared": with_line(13)})
        self.refused()
        self.assertEqual(self.origin_head(), pushed)


class RebaseRefusalTest(MergeBase):
    def test_conflict_goes_to_rebase(self):
        self.advance_main("feature", "main\n")
        out = self.merge()
        self.assert_refused(out, "conflict", "rebase")
        self.assertEqual(self.origin_head(), self.head)
        self.assertEqual(self.runs_of("ran"), 0)
        self.assert_no_merge_worktree()

    def test_failure_without_a_conflict_is_no_rebase_job(self):
        self.advance_main("other", "main\n")
        real = runner.wgit

        def failing(repo, *args, **kwargs):  # a rebase that fails with no conflict: no hook can do it (they are off)
            if args[:1] == ("rebase",) and "--abort" not in args:
                return subprocess.CompletedProcess(args, 1, "", "refused by the fake")
            return real(repo, *args, **kwargs)

        with mock.patch.object(runner, "wgit", side_effect=failing):
            out = self.merge()
        self.assert_refused(out, "rebase_failed", "wait")
        self.assertIn("refused", out["detail"])
        self.assertEqual(self.origin_head(), self.head)
        self.assertEqual(self.runs_of("ran"), 0)
        self.assert_no_merge_worktree()


class MergeNextTest(MergeBase):
    """merge.json keeps `next`, which is how the plan tells a settled Review task from a pending one."""

    def plan_with_review(self):
        pr = {"number": 31, "head": BRANCH, "sha": "1", "state": "open"}
        self.plan(self.rows(("VEN-1", "a")), [self.review_row(REF, "a", 31)], [pr])

    def test_a_real_refusal_stores_its_next(self):
        self.advance_main("feature", "main\n")
        self.assert_refused(self.merge(), "conflict", "rebase")
        self.assertEqual(self.entry()["next"], "rebase")

    def test_stored_next_follows_the_last_refusal_and_keeps_the_go(self):
        go = self.entry()["go"]
        for step in ("wait", "rebase", "human"):
            out = merge._merge_refusal(REF, "same_reason", step, "detail")
            self.assertEqual(out["next"], step)
            self.assertEqual(self.entry()["next"], step)
        self.assertFalse(out["notify"])
        self.assertEqual((self.entry()["reason"], self.entry()["go"]), ("same_reason", go))

    def test_refusal_with_a_retry_ahead_keeps_the_board_awake(self):
        self.advance_main("feature", "main\n")
        self.merge()
        self.plan_with_review()
        self.assertNotIn("held_board", lead.load_gate())

    def test_refusal_for_a_human_lets_the_board_be_held(self):
        self.change(f"origin/{BRANCH}", BRANCH, {"late": "late\n"})
        self.assert_refused(self.merge(), "stale_go", "human")
        self.plan_with_review()
        self.assertEqual(lead.load_gate()["held_board"], {"ready": ["VEN-1"], "review": [REF]})


class TestsPhaseTest(MergeBase):
    def setUp(self):
        super().setUp()
        self.advance_main("other", "main\n")  # so that a push would change the branch

    def refused(self):
        out = self.merge()
        self.assert_refused(out, "tests_failed", "wait")
        self.assertEqual(self.origin_head(), self.head)
        self.assertNotIn("tested", self.entry())
        self.assertEqual(self.entry()["failed"], {"reason": "tests_failed",
                                                  "main": git(self.origin, "rev-parse", "main")})
        self.assert_no_merge_worktree()
        return out

    def test_last_command_red_pushes_nothing(self):
        self.tests(self.touch("first"), ["python3", "-c", "raise SystemExit(7)"])
        out = self.refused()
        self.assertEqual(self.runs_of("first"), 1)
        self.assertIn("code 7", out["detail"])
        self.assertIn("$ python3 -c", Path(out["log_dir"], "tests.log").read_text())

    def test_timeout_stops_the_command(self):
        self.tests(["sleep", "60"], self.touch("after"))
        started = time.monotonic()
        with mock.patch.object(merge, "MERGE_TESTS_TIMEOUT_SEC", 0.3):
            out = self.refused()
        self.assertLess(time.monotonic() - started, 30)
        self.assertIn("`sleep 60` was stopped", out["detail"])
        self.assertEqual(self.runs_of("after"), 0)

    def test_deadline_covers_the_whole_list(self):
        self.tests(["sleep", "0.4"], ["sleep", "0.4"], ["sleep", "0.4"], self.touch("after"))
        with mock.patch.object(merge, "MERGE_TESTS_TIMEOUT_SEC", 1):  # each one alone fits
            out = self.refused()
        self.assertIn("did not finish", out["detail"])
        self.assertEqual(self.runs_of("after"), 0)

    def test_spent_deadline_starts_no_command(self):
        self.tests(self.touch("after"))
        with mock.patch.object(merge, "MERGE_TESTS_TIMEOUT_SEC", 0):
            out = self.refused()
        self.assertIn("was not reached", out["detail"])
        self.assertEqual(self.runs_of("after"), 0)

    @staticmethod
    def running(pid):
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            return False
        return state != "Z"

    def test_child_in_the_process_group_is_killed(self):
        pid_file = self.dir / "child.pid"
        self.tests(["bash", "-c", f"sleep 60 & echo $! > {pid_file}; wait"])
        with mock.patch.object(merge, "MERGE_TESTS_TIMEOUT_SEC", 1):
            self.refused()
        pid = int(pid_file.read_text())
        deadline = time.monotonic() + 5
        while self.running(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        alive = self.running(pid)
        if alive:
            os.kill(pid, 9)
        self.assertFalse(alive)

    def test_command_that_cannot_start(self):
        self.tests(["/no/such/binary"], self.touch("after"))
        out = self.refused()
        self.assertIn("did not start", out["detail"])
        self.assertEqual(self.runs_of("after"), 0)

    def test_environment_and_cwd_of_the_commands(self):
        seen = self.dir / "seen.json"
        probe = ("import json, os; json.dump({'env': dict(os.environ), 'cwd': os.getcwd(), "
                 f"'files': os.listdir('.')}}, open({str(seen)!r}, 'w'))")
        self.tests(["python3", "-c", probe])
        with mock.patch.dict(os.environ, {"VENTURE_ROLE": "lead", "PYTHONPATH": str(self.dir / "lead-checkout")}):
            self.assert_merged(self.merge(), self.origin_head())
        data = json.loads(seen.read_text())
        self.assertNotIn("VENTURE_ROLE", data["env"])
        self.assertNotIn("PYTHONPATH", data["env"])
        self.assertEqual(data["env"].get("VENTURE_NO_UPDATE"), "1")
        cwd = Path(data["cwd"])
        self.assertEqual(cwd.parent, worktree_root())
        self.assertTrue(cwd.name.startswith(f"{REF}-merge-"), cwd)
        self.assertIn("feature", data["files"])  # the branch's own change
        self.assertIn("other", data["files"])  # on top of fresh main

    def test_main_moved_during_tests_pushes_nothing(self):
        later = self.change("origin/main", "next-main", {"later": "x\n"})
        self.tests(self.move_ref("main", later))
        out = self.merge()
        self.assert_refused(out, "main_moved", "wait")
        self.assertEqual(self.origin_head(), self.head)
        self.assertNotIn("tested", self.entry())
        self.assert_no_merge_worktree()

    def test_branch_moved_during_tests_loses_the_lease(self):
        late = self.change(f"origin/{BRANCH}", "next-branch", {"late": "x\n"})
        self.tests(self.move_ref(BRANCH, late))
        with self.assertRaises(runner.RunnerError):
            self.merge()
        self.assertEqual(self.origin_head(), late)
        self.assertEqual(self.merge_calls(), [])
        self.assert_no_merge_worktree()


def flag(argv, name):
    return argv[argv.index(name) + 1]


class TestsScriptOutputTest(unittest.TestCase):
    """C14: Claude Code replaces a long Bash result by a pointer to a file, which loses the verdict line. The script
    itself keeps its whole output under CAP and ends with the verdict."""

    def run_script(self, commands):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "merge-tests.py"
            script.write_text(merge._tests_script(commands, "n0nce"), encoding="utf-8")
            proc = subprocess.run([sys.executable, str(script)], cwd=tmp, capture_output=True, text=True, timeout=120)
        return proc.returncode, proc.stdout

    @staticmethod
    def big(tag, code=0):
        return [sys.executable, "-c", f"print('x' * 40000 + {tag!r}); raise SystemExit({code})"]

    def test_many_large_passing_commands_print_under_the_cap_and_end_with_the_verdict(self):
        code, out = self.run_script([self.big(f"END{i}") for i in range(12)])
        self.assertEqual(code, 0)
        self.assertLessEqual(len(out), 20000)
        self.assertEqual(out.splitlines()[-1], "MERGE_TESTS_OK n0nce")

    def test_a_very_long_list_still_stays_under_the_cap(self):
        code, out = self.run_script([self.big(f"END{i}") for i in range(80)])
        self.assertEqual(code, 0)
        self.assertLessEqual(len(out), 20000)
        self.assertEqual(out.splitlines()[-1], "MERGE_TESTS_OK n0nce")

    def test_the_failing_command_keeps_its_tail_whatever_ran_before_it(self):
        code, out = self.run_script([*[self.big(f"END{i}") for i in range(30)], self.big("FAILING-TAIL", 3)])
        self.assertEqual(code, 1)
        self.assertLessEqual(len(out), 20000)
        lines = out.splitlines()
        self.assertEqual(lines[-1], "MERGE_TESTS_FAILED n0nce exit 30 3")
        self.assertIn("FAILING-TAIL", lines[-2])
        self.assertGreaterEqual(len(lines[-2]), 2990)  # the whole TAIL of the script (3000 bytes), not a stub

    def test_a_command_that_printed_little_is_shown_whole(self):
        code, out = self.run_script([[sys.executable, "-c", "print('hello')"]])
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("$ "))
        self.assertEqual(lines[1:], ["hello", "MERGE_TESTS_OK n0nce"])


class CarrierTest(MergeBase):
    """The tests run in a fresh clone under the confined profile, and code, not the model, decides the verdict."""

    def setUp(self):
        super().setUp()
        self.advance_main("other", "main\n")  # so that a push would change the branch

    def mode(self, mode):
        patcher = mock.patch.dict(os.environ, {"FAKE_MERGE_MODE": mode})
        patcher.start()
        self.addCleanup(patcher.stop)

    def probe(self, body):
        """A test command running `body` (Python, with `seen` to dump a dict into) in the clone."""
        seen = self.dir / "seen.json"
        return seen, ["python3", "-c", f"import json, os, subprocess\nseen = {{}}\n{body}\n"
                                       f"json.dump(seen, open({str(seen)!r}, 'w'))"]

    def refused_not_run(self, mode, runs):
        before, pushed = self.runs_of("ran"), self.origin_head()
        self.mode(mode)
        out = self.merge()
        self.assert_refused(out, "tests_not_run", "wait")
        self.assertEqual(self.runs_of("ran") - before, runs)
        self.assertEqual(self.origin_head(), pushed)
        self.assertNotIn("failed", self.entry())  # no verdict on the branch: nothing stored against it
        self.assertNotIn("tested", self.entry())
        self.assert_no_merge_worktree()
        return out

    def test_the_carrier_gets_the_profile_of_a_merge_run(self):
        self.config.repos_read = {REPO: ["/opt/toolchain"]}
        self.assert_merged(self.merge(), self.origin_head())
        (run,) = self.carrier_runs()
        argv = run["argv"]
        self.assertEqual(argv[0], "-p")
        self.assertEqual((flag(argv, "--model"), flag(argv, "--tools"), flag(argv, "--max-turns")),
                         ("haiku", "Bash", "3"))
        self.assertEqual((flag(argv, "--max-budget-usd"), flag(argv, "--permission-mode")), ("0.10", "dontAsk"))
        self.assertEqual(flag(argv, "--setting-sources"), "")  # no project settings, hooks, agents or CLAUDE.md
        for present in ("--disable-slash-commands", "--strict-mcp-config", "--no-session-persistence"):
            self.assertIn(present, argv)
        for absent in ("--effort", "--allowedTools"):
            self.assertNotIn(absent, argv)
        # An exact Bash rule does not cover a command with a path outside the working directories (live run, claude
        # 2.1.322), so the script's directory is one: exactly that one, and only the Bash tool exists to use it.
        script_dir = Path(run["command"].split(" ", 1)[1]).parent
        self.assertEqual([argv[i + 1] for i, word in enumerate(argv) if word == "--add-dir"], [str(script_dir)])
        self.assertEqual(run["settings"]["sandbox"]["filesystem"]["denyWrite"], [str(script_dir)])
        self.assertEqual(flag(argv, "--tools"), "Bash")
        settings = run["settings"]
        self.assertEqual(settings["permissions"]["allow"], [f"Bash({run['command']})"])  # the one exact rule
        self.assertTrue(settings["permissions"]["blockReadsOutsideWorkingDirectories"])
        sandbox = settings["sandbox"]
        self.assertEqual((sandbox["enabled"], sandbox["failIfUnavailable"], sandbox["allowUnsandboxedCommands"]),
                         (True, True, False))
        self.assertEqual(sandbox["filesystem"]["denyRead"], ["/"])
        script = Path(run["command"].split(" ", 1)[1])
        allow_read = sandbox["filesystem"]["allowRead"]
        self.assertIn(str(Path(run["cwd"]).resolve()), allow_read)  # the clone
        self.assertIn(str(script.parent), allow_read)  # the script, outside the clone
        self.assertIn("/opt/toolchain", allow_read)  # [repos_read]
        self.assertFalse(Path(run["cwd"]) in script.parents)
        self.assertEqual(set(settings["env"]), {"BASH_DEFAULT_TIMEOUT_MS", "BASH_MAX_TIMEOUT_MS"})
        self.assertGreater(int(settings["env"]["BASH_MAX_TIMEOUT_MS"]), merge.MERGE_TESTS_TIMEOUT_SEC * 1000)

    def test_the_carrier_runs_in_a_fresh_clone_and_the_repo_is_never_the_cwd(self):
        seen, command = self.probe(
            "g = lambda *a: subprocess.run(['git', *a], capture_output=True, text=True).stdout.strip()\n"
            f"seen.update(cwd=os.getcwd(), remote=g('remote'), head=g('rev-parse', 'HEAD'), git_dir=os.path.isdir('.git'),\n"
            f"    worktrees=g('-C', {str(self.repo)!r}, 'worktree', 'list').count(chr(10)) + 1,\n"
            f"    dirs=sorted(n for n in os.listdir({str(worktree_root())!r}) if n.startswith({REF + '-merge'!r})))")
        self.tests(command)
        out = self.merge()
        head = self.origin_head()
        self.assert_merged(out, head)
        data = json.loads(seen.read_text())
        (run,) = self.carrier_runs()
        self.assertEqual(data["cwd"], run["cwd"])
        self.assertNotIn(data["cwd"], (str(self.repo), str(self.repo.resolve())))
        self.assertEqual(Path(data["cwd"]).parent, worktree_root())
        self.assertEqual((data["remote"], data["head"], data["git_dir"]), ("", head, True))
        self.assertEqual(data["worktrees"], 1)  # no linked worktree of the repo exists while the tests run
        self.assertEqual(data["dirs"], [Path(data["cwd"]).name])  # the rebase clone is gone before the tests start
        self.assertEqual(git(self.repo, "for-each-ref", "refs/venture"), "")
        self.assert_no_merge_worktree()

    def test_only_the_test_clone_is_registered_while_the_tests_run(self):
        # the carrier's environment has no VENTURE_STATE_DIR (runner.worker_env): the script embeds the path
        seen, command = self.probe(f"seen['clones'] = open({str(lead.state_dir() / 'clones.json')!r}).read()")
        self.tests(command)
        self.assert_merged(self.merge(), self.origin_head())
        registered = json.loads(json.loads(seen.read_text())["clones"])
        (path,) = registered
        self.assertTrue(Path(path).name.startswith(f"{REF}-merge-"))
        self.assertEqual((registered[path]["branch"], registered[path]["ref"]), (BRANCH, REF))
        self.assertFalse(lead._load_clones())  # all gone at the end

    def test_the_environment_of_the_carrier(self):
        hostile = {"VENTURE_ROLE": "lead", "PYTHONPATH": str(self.dir / "lead-checkout"),
                   runner.SCRUB_VAR: "1", "HERDR_PANE_ID": "w1:p1", "CLAUDE_CODE_MESSAGING_TOKEN": "x"}
        with mock.patch.dict(os.environ, hostile):
            self.assert_merged(self.merge(), self.origin_head())
        (run,) = self.carrier_runs()
        for name in hostile:
            self.assertNotIn(name, run["env"])
        self.assertEqual(run["env"][runner.NO_UPDATE], "1")
        self.assertEqual(run["env"]["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"], "0")
        tmp = Path(run["env"]["CLAUDE_CODE_TMPDIR"])
        self.assertTrue(tmp.is_relative_to(self.config.log_dir) or tmp.name.startswith("vt-"), tmp)
        self.assertFalse(tmp.exists())  # removed after the run

    def test_nothing_runs_before_the_sandbox_check_has_passed(self):
        from orchestrator.tests.test_runner import seed_sandbox
        seed_sandbox(state="failed")
        out = self.merge()
        self.assert_refused(out, "sandbox", "wait")
        self.assertEqual(self.carrier_runs(), [])
        self.assertEqual(self.runs_of("ran"), 0)
        self.assert_no_merge_worktree()
        self.assertEqual(git(self.repo, "for-each-ref", "refs/venture"), "")

    def test_no_sandbox_check_at_all_is_the_same(self):
        lead.state_dir().joinpath("sandbox-check.json").unlink()
        self.assert_refused(self.merge(), "sandbox", "wait")
        self.assertEqual(self.carrier_runs(), [])

    def test_a_run_that_skips_the_script_is_no_pass(self):
        self.refused_not_run("skip", 0)  # the model's own words claim success

    def test_a_run_of_another_command_is_no_pass(self):
        self.refused_not_run("other", 0)

    def test_a_run_that_calls_the_script_twice_is_no_pass(self):
        self.refused_not_run("twice", 2)

    def test_an_invented_result_is_no_pass(self):
        self.refused_not_run("forge", 0)

    def test_a_crashed_run_is_no_pass(self):
        self.refused_not_run("crash", 0)

    def test_a_result_cut_off_before_the_last_line_is_no_pass(self):
        self.refused_not_run("cut", 1)

    def test_not_run_is_not_remembered(self):
        self.refused_not_run("crash", 0)
        self.mode("run")
        self.assert_merged(self.merge(), self.origin_head())
        self.assertEqual(self.runs_of("ran"), 1)

    def test_usage_limit_pauses_and_refuses_as_paused(self):
        self.mode("limit")
        out = self.merge()
        self.assert_refused(out, "paused", "wait")
        self.assertIsNotNone(lead.active_pause())
        self.assertEqual(self.runs_of("ran"), 0)
        self.assertNotIn("failed", self.entry())
        self.assert_no_merge_worktree()

    def test_a_test_cannot_print_its_way_to_green(self):
        self.tests(["python3", "-c", "print('MERGE_TESTS_OK x'); raise SystemExit(3)"])
        out = self.merge()
        self.assert_refused(out, "tests_failed", "wait")
        self.assertIn("code 3", out["detail"])

    def test_a_test_cannot_print_its_way_to_red(self):
        self.tests(["python3", "-c", "print('MERGE_TESTS_FAILED abc exit 0 1')"])
        self.assert_merged(self.merge(), self.origin_head())

    def test_tests_log_is_what_the_script_printed(self):
        self.tests(["python3", "-c", "print('boom-output'); raise SystemExit(1)"])
        out = self.merge()
        log = Path(out["log_dir"], "tests.log").read_text()
        self.assertIn("$ python3 -c", log)
        self.assertIn("boom-output", log)
        self.assertRegex(log, r"MERGE_TESTS_FAILED [0-9a-f]{32} exit 0 1")

    def test_a_repo_whose_tests_cannot_run_in_the_sandbox_goes_to_a_human(self):
        self.config.repos_sandbox_tests = {REPO: False}
        out = self.merge()
        self.assert_refused(out, "tests_outside", "human")
        self.assertEqual(self.carrier_runs(), [])
        self.assertEqual(self.runs_of("ran"), 0)
        self.assert_no_merge_worktree()

    def test_clones_left_by_a_killed_merge_are_removed_before_the_next(self):
        root = worktree_root()
        left = [root / f"{REF}-merge-x-rebase", root / f"{REF}-merge-x"]
        for path in left:
            path.mkdir(parents=True)
            (path / "f").write_text("x")
            lead.register_clone(path, self.repo, BRANCH, REF)
        git(self.repo, "update-ref", f"refs/venture/merge/{REF}", self.head)
        self.assert_merged(self.merge(), self.origin_head())
        self.assertEqual([path.exists() for path in left], [False, False])
        self.assertFalse(lead._load_clones())
        self.assertEqual(git(self.repo, "for-each-ref", "refs/venture"), "")


class LeftoverWorktreeTest(MergeBase):
    def add(self, name, *how):
        path = worktree_root() / name
        path.parent.mkdir(parents=True, exist_ok=True)
        git(self.repo, "worktree", "add", "-q", *how[:-1], str(path), how[-1])
        return path

    def test_leftover_of_a_killed_merge_is_removed_and_not_busy(self):
        leftover = self.add(f"{REF}-merge-x", "-B", BRANCH, f"origin/{BRANCH}")
        self.assert_merged(self.merge(), self.head)
        self.assertFalse(leftover.exists())
        self.assertNotIn(str(leftover), git(self.repo, "worktree", "list"))

    def test_other_worktrees_survive(self):
        others = [self.add(name, "--detach", "origin/main")
                  for name in ("VEN-310-merge-x", f"{REF}-rebase-x", f"{REF}-20261030T222117Z")]
        self.assert_merged(self.merge(), self.head)
        listed = git(self.repo, "worktree", "list")
        for path in others:
            self.assertTrue(path.exists(), path)
            self.assertIn(str(path), listed)


class CiStateTest(unittest.TestCase):
    def check(self, status, conclusion=None):
        return {"status": status, "conclusion": conclusion}

    def test_check_runs(self):
        for status, conclusion, want in (
                ("COMPLETED", "SUCCESS", "green"), ("COMPLETED", "NEUTRAL", "green"), ("COMPLETED", "SKIPPED", "green"),
                ("COMPLETED", "FAILURE", "red"), ("COMPLETED", "CANCELLED", "red"), ("COMPLETED", "TIMED_OUT", "red"),
                ("COMPLETED", "ACTION_REQUIRED", "red"), ("COMPLETED", "STARTUP_FAILURE", "red"),
                ("COMPLETED", "STALE", "red"),
                ("COMPLETED", None, "pending"), ("COMPLETED", "", "pending"), ("COMPLETED", "PENDING", "pending"),
                ("IN_PROGRESS", None, "pending"), ("QUEUED", None, "pending"), ("WAITING", None, "pending"),
                ("REQUESTED", None, "pending"), ("PENDING", None, "pending"),
                ("IN_PROGRESS", "SUCCESS", "pending"),  # not over yet, whatever it says
                ):
            with self.subTest(status=status, conclusion=conclusion):
                self.assertEqual(merge.ci_state([self.check(status, conclusion)], True), want)

    def test_status_contexts(self):
        for state, want in (("SUCCESS", "green"), ("FAILURE", "red"), ("ERROR", "red"),
                            ("PENDING", "pending"), ("EXPECTED", "pending"), (None, "pending"), ("", "pending")):
            with self.subTest(state):
                self.assertEqual(merge.ci_state([{"context": "ci/x", "state": state}], True), want)

    def test_status_context_neutral_is_not_green(self):
        self.assertNotEqual(merge.ci_state([{"state": "NEUTRAL"}], True), "green")

    def test_unknown_shapes_read_as_pending(self):
        for item in (None, "SUCCESS", 7, [], {}, {"status": "BRAND_NEW"}):
            with self.subTest(item):
                self.assertEqual(merge.ci_state([item], True), "pending")

    def test_unknown_conclusion_reads_as_pending(self):
        self.assertEqual(merge.ci_state([self.check("COMPLETED", "BRAND_NEW")], True), "pending")

    def test_unknown_context_state_reads_as_pending(self):
        self.assertEqual(merge.ci_state([{"state": "BRAND_NEW"}], True), "pending")

    def test_empty_depends_on_has_ci(self):
        self.assertEqual(merge.ci_state([], True), "pending")
        self.assertEqual(merge.ci_state([], False), "green")

    def test_non_empty_ignores_has_ci(self):
        self.assertEqual(merge.ci_state([GREEN], False), "green")
        self.assertEqual(merge.ci_state([RUNNING], False), "pending")

    def test_red_wins_then_pending(self):
        self.assertEqual(merge.ci_state([GREEN, RUNNING, RED], True), "red")
        self.assertEqual(merge.ci_state([RED, GREEN], True), "red")
        self.assertEqual(merge.ci_state([GREEN, RUNNING], True), "pending")
        self.assertEqual(merge.ci_state([GREEN, {"state": "SUCCESS"}], True), "green")


class CiWaitTest(MergeBase):
    def read(self):  # what cmd_merge passes for a repo with gh
        return merge._gh_pr(URL)

    def test_answer_about_another_head_is_pending(self):
        self.gh(view(head="f" * 40))
        self.assertEqual(merge._ci_wait(self.read, "a" * 40, False, settle=False, once=True), "pending")

    def test_no_answer_is_pending(self):
        self.gh({"exit": 1})
        self.assertEqual(merge._ci_wait(self.read, "a" * 40, False, settle=False, once=True), "pending")

    def test_right_head_is_read(self):
        self.gh(view(head="a" * 40, rollup=[RED]))
        self.assertEqual(merge._ci_wait(self.read, "a" * 40, True, settle=False, once=True), "red")

    def test_polls_past_other_heads_until_an_answer(self):
        head = "a" * 40
        self.gh(view(head="f" * 40), view(head=head, rollup=[RUNNING]), view(head=head))
        with mock.patch.object(merge, "CI_TIMEOUT_SEC", 30):
            self.assertEqual(merge._ci_wait(self.read, head, True, settle=False, once=False), "green")
        self.assertEqual(self.sleeps, [merge.CI_POLL_SEC] * 2)
        self.assertEqual(self.view_count(), 3)

    def test_once_is_one_poll_with_no_sleep(self):
        self.gh(view(head="a" * 40, rollup=[RUNNING]))
        with mock.patch.object(merge, "CI_TIMEOUT_SEC", 30):
            self.assertEqual(merge._ci_wait(self.read, "a" * 40, True, settle=False, once=True), "pending")
        self.assertEqual((self.view_count(), self.sleeps), (1, []))

    def test_settle_comes_first(self):
        self.gh(view(head="a" * 40))
        merge._ci_wait(self.read, "a" * 40, True, settle=True, once=True)
        self.assertEqual(self.sleeps, [merge.CI_SETTLE_SEC])


class HasCiTest(MergeBase):
    def head_with(self, name):
        sha = self.change("origin/main", "ci-branch", {name: "on: push\n"})
        git(self.repo, "fetch", "-q", "origin")
        return sha

    def test_workflow_files(self):
        for name, want in ((".github/workflows/ci.yml", True), (".github/workflows/ci.yaml", True),
                           (".github/workflows/README.md", False), (".github/ci.yml", False)):
            with self.subTest(name):
                self.assertIs(merge._has_ci(self.repo, self.head_with(name), []), want)

    def test_earlier_checks_count(self):
        self.assertTrue(merge._has_ci(self.repo, self.head, [GREEN]))


class CiPhaseTest(MergeBase):
    def with_workflow(self):
        self.change(f"origin/{BRANCH}", BRANCH, {".github/workflows/ci.yml": "on: push\n"})
        self.seed_go()

    def test_ci_failed_keeps_the_pushed_branch(self):
        self.advance_main("other", "main\n")
        self.gh(view(rollup=[RED]))
        out = self.merge()
        self.assert_refused(out, "ci_failed", "wait")
        self.assertNotEqual(self.origin_head(), self.head)
        self.assertEqual(self.entry()["failed"], {"reason": "ci_failed",
                                                  "main": git(self.origin, "rev-parse", "main")})

    def test_ci_pending(self):
        self.gh(view(rollup=[RUNNING]))
        self.assert_refused(self.merge(), "ci_pending", "wait")

    def test_ci_on_another_head_is_pending(self):
        self.gh(view(head="f" * 40))
        self.assert_refused(self.merge(), "ci_pending", "wait")

    def test_gh_lost_during_the_wait_is_pending(self):
        self.gh(view(), {"exit": 1})
        self.assert_refused(self.merge(), "ci_pending", "wait")

    def test_workflows_with_no_checks_are_not_green(self):
        self.with_workflow()
        self.gh(view(rollup=()))
        self.assert_refused(self.merge(), "ci_pending", "wait")

    def test_empty_rollup_without_workflows_or_earlier_checks_is_green(self):
        self.gh(view(rollup=()))
        self.assert_merged(self.merge(), self.head)

    def test_earlier_checks_without_workflows_wait(self):
        self.advance_main("other", "main\n")
        self.gh(view(rollup=[GREEN]), view(rollup=()))
        self.assert_refused(self.merge(), "ci_pending", "wait")

    def test_tested_head_with_workflows_and_no_checks_waits(self):
        self.with_workflow()
        lead._merge_state(REF, tested={"head": self.origin_head(), "main": git(self.origin, "rev-parse", "main")})
        self.gh(view(rollup=()))
        self.assert_refused(self.merge(), "ci_pending", "wait")
        self.assertEqual(self.runs_of("ran"), 0)

    def test_tested_head_without_ci_is_green(self):
        lead._merge_state(REF, tested={"head": self.head, "main": git(self.origin, "rev-parse", "main")})
        self.gh(view(rollup=()))
        self.assert_merged(self.merge(), self.head)
        self.assertEqual(self.runs_of("ran"), 0)

    def test_settle_sleeps_after_a_push(self):
        self.advance_main("other", "main\n")
        self.assert_merged(self.merge(), self.origin_head())
        self.assertEqual(self.sleeps, [merge.CI_SETTLE_SEC])

    def test_no_settle_without_a_push(self):
        self.assert_merged(self.merge(), self.head)
        self.assertEqual(self.origin_head(), self.head)
        self.assertEqual(self.sleeps, [])

    def test_waits_through_running_checks(self):
        self.gh(view(), view(rollup=[RUNNING]), view())
        with mock.patch.object(merge, "CI_TIMEOUT_SEC", 30):
            self.assert_merged(self.merge(), self.head)
        self.assertEqual(self.sleeps, [merge.CI_POLL_SEC])

    def test_main_moved_during_ci_keeps_the_branch_then_goes_again(self):
        self.advance_main("other", "main\n")
        later = self.change("origin/main", "next-main", {"later": "x\n"})
        self.gh(view(), view(run=self.move_ref("main", later)))
        out = self.merge()
        self.assert_refused(out, "main_moved", "wait")
        pushed = self.origin_head()
        self.assertNotEqual(pushed, self.head)
        self.assertEqual(self.entry()["tested"]["head"], pushed)
        self.gh(view())
        self.assert_merged(self.merge(), self.origin_head())
        self.assertNotEqual(self.origin_head(), pushed)
        self.assertEqual(self.runs_of("ran"), 2)

    def test_merge_failed_keeps_the_branch_and_the_retry_skips_the_tests(self):
        self.advance_main("other", "main\n")
        self.gh(view(), merge_exit=1, merge_stderr="not mergeable")
        out = self.merge()
        self.assert_refused(out, "merge_failed", "wait", merges=1)
        self.assertIn("not mergeable", out["detail"])
        pushed = self.origin_head()
        self.assertNotEqual(pushed, self.head)
        self.assertEqual(report.load_runs(self.config.log_dir), [])
        self.gh(view())
        self.assert_merged(self.merge(), pushed)
        self.assertEqual(self.runs_of("ran"), 1)


class RetryTest(MergeBase):
    def test_notify_only_when_the_reason_changes(self):
        self.gh(view(state="CLOSED"))
        self.assertTrue(self.merge()["notify"])
        self.assertFalse(self.merge()["notify"])
        self.assertEqual([row["status"] for row in self.state_rows()], ["closed"])
        self.gh({"exit": 1})
        self.assertTrue(self.merge()["notify"])
        self.gh(view(state="CLOSED"))
        self.assertTrue(self.merge()["notify"])
        self.assertEqual([row["status"] for row in self.state_rows()], ["closed", "pr_unknown", "closed"])

    def test_stored_failure_runs_no_tests_until_main_moves(self):
        self.tests(self.gated("fixed"))
        self.assert_refused(self.merge(), "tests_failed", "wait")
        self.assertEqual(self.runs_of("ran"), 1)
        (self.dir / "fixed").touch()  # green now, but nothing may look before main moves
        again = self.merge()
        self.assert_refused(again, "tests_failed", "wait")
        self.assertFalse(again["notify"])
        self.assertEqual(self.runs_of("ran"), 1)
        self.advance_main("other", "main\n")
        self.assert_merged(self.merge(), self.origin_head())
        self.assertEqual(self.runs_of("ran"), 2)

    def test_tested_commit_skips_the_tests_and_polls_once(self):
        self.advance_main("other", "main\n")
        self.gh(view(rollup=[RUNNING]))
        self.assert_refused(self.merge(), "ci_pending", "wait")
        pushed = self.origin_head()
        settled = list(self.sleeps)
        polls = self.view_count()
        with mock.patch.object(merge, "CI_TIMEOUT_SEC", 2):
            self.assert_refused(self.merge(), "ci_pending", "wait")
        self.assertEqual(self.view_count() - polls, 2)  # the PR check and one CI look
        self.assertEqual(self.sleeps, settled)
        self.assertEqual(self.runs_of("ran"), 1)
        self.gh(view())
        self.assert_merged(self.merge(), pushed)
        self.assertEqual(self.runs_of("ran"), 1)

    def test_ci_failed_stays_until_green_on_the_tested_head(self):
        self.advance_main("other", "main\n")
        self.gh(view(rollup=[RED]))
        self.merge()
        pushed = self.origin_head()
        polls = self.view_count()
        again = self.merge()
        self.assert_refused(again, "ci_failed", "wait")
        self.assertFalse(again["notify"])
        self.assertEqual(self.view_count() - polls, 1)  # the stored failure spares the CI look
        for answer in (view(rollup=()), view(head="f" * 40), view(rollup=[RUNNING])):
            with self.subTest(answer):
                self.gh(answer)
                self.assert_refused(self.merge(), "ci_failed", "wait")
        self.gh(view())
        self.assert_merged(self.merge(), pushed)
        self.assertEqual(self.runs_of("ran"), 1)


class SuccessTest(MergeBase):
    def test_merge_of_the_tested_head(self):
        report.append_run(self.config.log_dir, "VEN-2", "dev", 1, 1, 0.1, "Blocked")
        runs_before = report.runs_today(self.config.log_dir)
        self.advance_main("other", "main\n")
        out = self.merge()
        pushed = self.origin_head()
        self.assertNotEqual(pushed, self.head)
        self.assertEqual(self.merge_calls(), [["pr", "merge", URL, "--squash", "--match-head-commit", pushed]])
        self.assertEqual((out["ok"], out["outcome"], out["head"], out["pr"]), (True, "Done", pushed, URL))
        on_main = subprocess.run(["git", "-C", str(self.origin), "merge-base", "--is-ancestor", "main", BRANCH])
        self.assertEqual(on_main.returncode, 0)
        self.assertEqual(git(self.repo, "rev-parse", f"origin/{BRANCH}"), pushed)  # no local branch is made any more
        rows = [row for row in report.load_runs(self.config.log_dir) if row["ref"] == REF]
        self.assertEqual([(row["stage"], row["outcome"]) for row in rows], [("merge", "Done")])
        self.assertEqual([row["detail"] for row in self.state_rows()], [URL])
        self.assertEqual(report.runs_today(self.config.log_dir), runs_before)
        stats = report.summarize(self.config.log_dir, 7)
        self.assertEqual((stats["tasks_closed"], stats["runs"]), (1, 1))
        self.assertNotIn(REF, lead._merge_entries())
        self.assert_no_merge_worktree()

    def test_up_to_date_branch_is_not_pushed(self):
        self.assert_merged(self.merge(), self.head)
        self.assertEqual(self.origin_head(), self.head)
        self.assertEqual(self.runs_of("ran"), 1)

    def test_conflicts_of_other_prs_are_embedded(self):
        other = self.make_pr_branch("task/VEN-2-b", "other", "theirs\n")
        self.advance_main("other", "main\n")
        self.gh(view(), prs=[{"number": 2, "headRefName": "task/VEN-2-b", "headRefOid": other}])
        out = self.merge()
        self.assertEqual(out["conflicts"]["conflicts"],
                         [{"repo": REPO, "ref": "VEN-2", "branch": "task/VEN-2-b", "number": 2}])

    def test_conflict_errors_do_not_block_the_drop(self):
        lead._origin_slug.side_effect = lead.LeadError("not on GitHub")
        out = self.merge()
        self.assertTrue(out["ok"])
        self.assertEqual(out["conflicts"]["errors"], [f"{REPO}: not on GitHub"])
        self.assertNotIn(REF, lead._merge_entries())

    def test_pr_merged_by_a_human_is_done_without_a_run(self):
        self.gh(view(state="MERGED", head="b" * 40))
        out = self.merge()
        self.assertEqual((out["ok"], out["outcome"], out["head"]), (True, "Done", "b" * 40))
        self.assertEqual(self.merge_calls(), [])
        self.assertEqual(self.runs_of("ran"), 0)
        self.assertEqual(len(report.load_runs(self.config.log_dir)), 1)
        self.assertNotIn(REF, lead._merge_entries())


class AfterTheMergeTest(MergeBase):
    def assert_one_row(self):
        self.assertEqual([row["stage"] for row in report.load_runs(self.config.log_dir)], ["merge"])
        self.assertEqual([row["status"] for row in self.state_rows() if row["status"] == "Done"], ["Done"])

    def test_crash_in_conflicts_leaves_the_entry_and_the_retry_ends_it(self):
        with mock.patch.object(lead, "cmd_conflicts", side_effect=lead.LeadError("boom")):
            with self.assertRaises(lead.LeadError):
                self.merge()
        self.assertIn(REF, lead._merge_entries())
        self.gh(view(state="MERGED", head=self.head))
        out = self.merge()
        self.assertEqual((out["ok"], out["outcome"]), (True, "Done"))
        self.assertEqual(len(self.merge_calls()), 1)
        self.assertEqual(self.runs_of("ran"), 1)
        self.assertNotIn(REF, lead._merge_entries())
        self.assert_one_row()

    def test_gh_timeout_then_merged_on_retry(self):
        self.gh(view(), merge_sleep=60)
        with mock.patch.object(lead, "GIT_TIMEOUT_SEC", 2):
            out = self.merge()
        self.assert_refused(out, "merge_failed", "wait", merges=1)
        self.assertIn("timed out", out["detail"])
        self.assertEqual(report.load_runs(self.config.log_dir), [])
        self.gh(view(state="MERGED", head=self.head))
        out = self.merge()
        self.assertEqual((out["ok"], out["outcome"], out["head"]), (True, "Done", self.head))
        self.assertEqual(len(self.merge_calls()), 1)
        self.assert_one_row()


class DiffIdTest(MergeBase):
    def diff_id(self, ref):
        return merge._diff_id(self.repo, "origin/main", ref)

    def fetch(self):
        git(self.repo, "fetch", "-q", "origin")

    def test_stable_across_a_clean_rebase(self):
        lines = "".join(f"line {n}\n" for n in range(20))
        self.change("origin/main", "main", {"shared": lines})
        old = self.change("origin/main", BRANCH, {"shared": lines.replace("line 15", "branch")})
        self.fetch()
        before = self.diff_id(old)
        self.change("origin/main", "main", {"shared": "top\n" + lines})
        seed = self.dir / "seed"
        git(seed, "checkout", "-q", "-B", "rebased", f"origin/{BRANCH}")
        git(seed, "rebase", "-q", "origin/main")
        git(seed, "push", "-q", "origin", "rebased")
        new = git(seed, "rev-parse", "HEAD")
        self.assertNotEqual(new, old)
        self.fetch()
        self.assertEqual(self.diff_id(new), before)

    def rebased_ids(self, main_line):
        """The id of a branch editing line 15, before and after a clean rebase over a main edit of `main_line`."""
        self.change("origin/main", "main", {"shared": "".join(LINES)})
        old = self.change("origin/main", BRANCH, {"shared": with_line(15)})
        self.fetch()
        before = self.diff_id(old)
        self.change("origin/main", "main", {"shared": with_line(main_line)})
        seed = self.dir / "seed"
        git(seed, "checkout", "-q", "-B", "rebased", f"origin/{BRANCH}")
        git(seed, "rebase", "-q", "origin/main")
        git(seed, "push", "-q", "origin", "rebased")
        self.fetch()
        return before, self.diff_id(git(seed, "rev-parse", "HEAD"))

    def test_line_moved_within_a_file_changes_the_id(self):
        self.change("origin/main", "main", {"shared": "".join(LINES)})
        one = self.change("origin/main", "one", {"shared": moved_line(14)})
        two = self.change("origin/main", "two", {"shared": moved_line(24)})
        self.fetch()
        self.assertNotEqual(self.diff_id(one), self.diff_id(two))

    def test_base_edit_just_outside_the_context_keeps_the_id(self):
        before, after = self.rebased_ids(11)  # the context of line 15 is lines 12 to 14
        self.assertEqual(after, before)

    def test_base_edit_inside_the_context_changes_the_id(self):
        before, after = self.rebased_ids(12)
        self.assertNotEqual(after, before)

    def test_diff_context_config_does_not_change_the_id(self):
        self.change("origin/main", "main", {"shared": "".join(LINES)})
        head = self.change("origin/main", BRANCH, {"shared": with_line(15)})
        self.fetch()
        before = self.diff_id(head)
        for lines in ("0", "10"):
            with self.subTest(lines):
                git(self.repo, "config", "diff.context", lines)
                self.assertEqual(self.diff_id(head), before)

    def test_changed_by_content(self):
        one = self.change("origin/main", "one", {"same": "a\n"})
        two = self.change("origin/main", "two", {"same": "b\n"})
        self.fetch()
        self.assertNotEqual(self.diff_id(one), self.diff_id(two))

    def test_changed_by_undecodable_bytes(self):
        one = self.change("origin/main", "one", {"blob": b"\xff\x00a"})
        two = self.change("origin/main", "two", {"blob": b"\xff\x00b"})
        self.fetch()
        self.assertNotEqual(self.diff_id(one), self.diff_id(two))

    def test_bad_ref_raises(self):
        with self.assertRaises(runner.RunnerError):
            merge._diff_id(self.repo, "origin/main", "no-such-ref")


class ReviewToMergeTest(FakeGh, ReviewTestBase):
    """The GO written by the real _review_done, after a real review loop with the fake claude."""
    gh_branch = REVIEW_BRANCH
    REF = "VEN-14"

    def setUp(self):
        super().setUp()
        self.install_gh()
        self.fake_clock()
        self.config.automerge = Automerge(enabled=True, tests={REPO: [["python3", "-c", "pass"]]})
        slug = mock.patch.object(lead, "_origin_slug", return_value=("venture", "ii"))
        slug.start()
        self.addCleanup(slug.stop)

    def entry(self):
        return lead._merge_entries().get(self.REF)

    def merge(self):
        claude = self.dir / "bin" / "claude"
        reviewer = claude.read_text()
        install_merge_claude(self.dir / "bin")  # for the merge only: its carrier of the tests answers, not the reviewer
        try:
            with mock.patch.dict(os.environ, {"FAKE_MERGE_RECORD": str(self.dir / "carrier.jsonl")}), \
                    mock.patch.object(lead, "_gh_ready", return_value=True):
                return merge.cmd_merge(self.config, self.REF)
        finally:
            claude.write_text(reviewer)

    def advance_main(self):
        seed = self.dir / "seed"
        git(seed, "fetch", "-q", "origin")
        git(seed, "checkout", "-q", "-B", "work", "origin/main")
        (seed / "other").write_text("main\n")
        git(seed, "add", "other")
        git(seed, "commit", "-qm", "main moved")
        git(seed, "push", "-q", "origin", "work:main")

    def test_go_writes_a_whole_entry(self):
        self.with_pr()
        self.review("go")
        entry = self.entry()
        self.assertEqual((entry["repo"], entry["branch"], entry["pr"]), (str(self.repo), REVIEW_BRANCH, REVIEW_URL))
        self.assertRegex(entry["go"]["diff_id"], r"^[0-9a-f]{64}$")
        self.assertTrue(entry["go"]["at"])

    def test_go_replaces_a_stub(self):
        self.with_pr()
        self.merge()
        self.assertEqual(self.entry(), {"reason": "no_go", "next": "human"})
        self.review("go")
        self.assertNotIn("reason", self.entry())
        self.assertIn("go", self.entry())

    def test_block_writes_no_entry(self):
        self.with_pr()
        self.assertEqual(self.review("block", "fix", "block")["outcome"], "Blocked")
        self.assertIsNone(self.entry())

    def test_no_verdict_writes_no_entry(self):
        self.with_pr()
        self.assertEqual(self.review("no-verdict")["outcome"], "Blocked")
        self.assertIsNone(self.entry())

    def test_rerun_of_review_keeps_the_entry(self):
        self.with_pr()
        self.review("go")
        lead._merge_state(self.REF, tested={"head": "a", "main": "b"})
        kept = self.entry()
        self.review("go")
        self.assertEqual(self.entry(), kept)

    def test_merge_after_review_finish_and_a_moved_main(self):
        self.with_pr()
        self.review("go")
        lead.cmd_finish(self.config, self.REF, "Review")
        self.advance_main()
        out = self.merge()
        head = git(self.origin, "rev-parse", REVIEW_BRANCH)
        self.assertEqual((out["ok"], out["head"]), (True, head), out)
        self.assertEqual(self.merge_calls(), [["pr", "merge", REVIEW_URL, "--squash", "--match-head-commit", head]])

    def test_go_after_a_fix_covers_the_fixed_diff(self):
        self.with_pr()
        self.review("block", "fix", "go")
        lead.cmd_finish(self.config, self.REF, "Review")
        self.assertTrue(self.merge()["ok"])

    def test_push_after_the_go_is_stale(self):
        self.with_pr()
        self.review("go")
        lead.cmd_finish(self.config, self.REF, "Review")
        seed = self.dir / "seed"
        git(seed, "fetch", "-q", "origin")
        git(seed, "checkout", "-q", "-B", "late", f"origin/{REVIEW_BRANCH}")
        (seed / "late").write_text("late\n")
        git(seed, "add", "late")
        git(seed, "commit", "-qm", "after the GO")
        git(seed, "push", "-q", "origin", f"late:{REVIEW_BRANCH}")
        out = self.merge()
        self.assertEqual((out["ok"], out["reason"], out["next"]), (False, "stale_go", "human"))
        self.assertEqual(self.merge_calls(), [])


class StickyUnverifiedTest(MergeBase):
    """ORC-40: a merge that could not be verified is never closed by `venture merge`, whatever GitHub shows later."""

    def stored(self):
        main = git(self.origin, "rev-parse", "main")
        lead._merge_state(REF, failed={"reason": "merge_unverified", "main": main})

    def test_a_merged_pr_does_not_close_it_and_nothing_is_asked(self):
        self.stored()
        self.gh(view(state="MERGED", head=self.head))
        leftover = worktree_root() / f"{REF}-merge-x"
        leftover.mkdir(parents=True)
        out = self.merge()
        self.assert_refused(out, "merge_unverified", "human")
        self.assertTrue(out["notify"])
        self.assertEqual(self.gh_calls(), [])  # not read either
        self.gh_ready.assert_not_called()
        self.assertTrue(leftover.exists())  # the refusal comes before _drop_merge_worktrees
        self.assertIn(REF, lead._merge_entries())
        self.assertEqual(report.load_runs(self.config.log_dir), [])  # no Done row
        self.assertEqual([row["status"] for row in self.state_rows()], ["merge_unverified"])

    def test_the_repeat_is_not_told_again_and_the_refusal_stays(self):
        self.stored()
        self.gh(view(state="MERGED", head=self.head))
        self.assertTrue(self.merge()["notify"])
        for _ in range(2):
            again = self.merge()
            self.assert_refused(again, "merge_unverified", "human")
            self.assertFalse(again["notify"])
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(self.entry()["failed"]["reason"], "merge_unverified")
        self.assertEqual([row["status"] for row in self.state_rows()], ["merge_unverified"])

    def test_a_new_review_go_clears_it(self):
        self.stored()
        self.gh(view(state="MERGED", head=self.head))
        self.assert_refused(self.merge(), "merge_unverified", "human")
        self.seed_go()  # what the review's GO does: the whole entry is rewritten
        self.assertNotIn("failed", self.entry())
        out = self.merge()
        self.assertEqual((out["ok"], out["outcome"]), (True, "Done"), out)
        self.assertNotIn(REF, lead._merge_entries())
        self.assertEqual([row["stage"] for row in report.load_runs(self.config.log_dir)], ["merge"])

    def test_another_stored_failure_does_not_stick(self):
        lead._merge_state(REF, failed={"reason": "ci_failed", "main": git(self.origin, "rev-parse", "main")})
        self.gh(view(state="MERGED", head=self.head))
        out = self.merge()
        self.assertEqual((out["ok"], out["outcome"]), (True, "Done"), out)


class BaseBranchBase(MergeBase):
    """A repo whose task branches start from and merge into `dev`: dev is main plus one commit, the PR branch is dev
    plus one commit, and the GO covers that diff. The orchestrator's own-repo check is off (the base class makes every
    repo look like it: `_origin_slug` is one fixed answer)."""
    BASE = "dev"

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(runner, "is_orchestrator_repo", return_value=False)
        self.own = patcher.start()
        self.addCleanup(patcher.stop)
        self.config.repos_base_branch = {REPO: self.BASE}
        self.change("origin/main", self.BASE, {"dev-file": "d\n"})
        self.head = self.change(f"origin/{self.BASE}", BRANCH, {"feature": "branch\n"})
        self.seed_go_base()
        self.gh(self.pr())

    def seed_go_base(self):
        git(self.repo, "fetch", "-q", "origin")
        lead._merge_write(REF, {"repo": str(self.repo), "branch": BRANCH, "pr": URL, "go": {
            "diff_id": merge._diff_id(self.repo, f"origin/{self.BASE}", f"origin/{BRANCH}"), "at": lead.iso()}})

    def pr(self, **extra):
        return view(baseRefName=self.BASE, **extra)

    def rev(self, name):
        return git(self.origin, "rev-parse", name)

    def parents(self, rev):
        return git(self.origin, "rev-list", "--parents", "-n1", rev).split()[1:]

    def is_ancestor(self, old, new):
        return subprocess.run(["git", "-C", str(self.origin), "merge-base", "--is-ancestor", old, new]).returncode == 0

    def sync(self, base=None):
        """_sync_base on a freshly fetched repo; the refusals it made are in self.refusals."""
        git(self.repo, "fetch", "-q", "origin")
        self.refusals = []

        def refuse(reason, next_step, detail, **known):
            self.refusals.append((reason, next_step))
            return {"reason": reason, "next": next_step, "detail": detail}

        return merge._sync_base(self.repo, base or self.BASE, refuse)

    def spy_pushes(self, before_push=None):
        """The `git push` calls of runner._git, run for real; `before_push` runs first (a race for the push)."""
        real, seen = runner._git, []

        def spy(repo, *args, **kwargs):
            if args[:1] == ("push",):
                seen.append(args)
                if before_push:
                    before_push()
            return real(repo, *args, **kwargs)

        patcher = mock.patch.object(runner, "_git", side_effect=spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen


class BaseBranchTest(BaseBranchBase):
    """`venture merge` into a base branch other than main: the branch is judged and rebased against origin/<base>."""

    def test_the_merge_goes_into_the_base_and_the_rebase_target_is_the_base(self):
        later = self.change("origin/dev", "dev", {"later": "x\n"})  # dev moves on, so the branch has to be rebased
        out = self.merge()
        pushed = self.origin_head()
        self.assertNotEqual(pushed, self.head)
        self.assertEqual(self.merge_calls(), [["pr", "merge", URL, "--squash", "--match-head-commit", pushed]])
        self.assertEqual((out["ok"], out["outcome"], out["head"]), (True, "Done", pushed), out)
        self.assertEqual(self.rev(f"{BRANCH}^"), later)  # on top of dev, not of main
        self.assertEqual(git(self.origin, "show", f"{BRANCH}:dev-file"), "d")
        self.assertEqual(self.rev("dev"), later)  # only the branch moved
        self.assertEqual(self.runs_of("ran"), 1)

    def test_a_branch_up_to_date_with_the_base_is_not_pushed(self):
        self.assert_merged(self.merge(), self.head)
        self.assertEqual(self.origin_head(), self.head)

    def test_main_is_merged_into_the_base_first_and_the_branch_is_rebased_on_that(self):
        old = self.rev("dev")
        self.advance_main("other", "main\n")
        main = self.rev("main")
        out = self.merge()
        tip = self.rev("dev")
        self.assertNotEqual(tip, old)
        self.assertEqual(self.parents(tip), [old, main])
        self.assertEqual(self.rev(f"{BRANCH}^"), tip)
        self.assertEqual(self.rev("main"), main)  # main itself is never written
        self.assert_merged(out, self.origin_head())

    def test_a_pr_into_another_branch_than_the_base_is_a_humans(self):
        self.gh(view(baseRefName="main"))
        out = self.merge()
        self.assert_refused(out, "wrong_base", "human")
        self.assertIn("dev", out["detail"])
        self.assertEqual(self.carrier_runs(), [])
        self.assertEqual(self.origin_head(), self.head)

    def test_a_pr_into_dev_is_a_humans_when_the_base_is_main(self):
        self.config.repos_base_branch = {}
        self.gh(view(baseRefName="dev"))
        out = self.merge()
        self.assert_refused(out, "wrong_base", "human")
        self.assertEqual(self.carrier_runs(), [])

    def test_the_own_repo_stays_on_main(self):
        self.own.return_value = True
        out = self.merge()
        self.assert_refused(out, "own_repo_base", "human")
        self.assertEqual(self.carrier_runs(), [])
        self.assertEqual(self.origin_head(), self.head)

    def test_only_main_moving_during_the_tests_does_not_refuse(self):
        self.change("origin/dev", "dev", {"later": "x\n"})
        later_main = self.change("origin/main", "next-main", {"m": "x\n"})
        self.tests(self.move_ref("main", later_main))
        out = self.merge()
        self.assertEqual((out["ok"], out["outcome"]), (True, "Done"), out)
        self.assertEqual(self.rev("main"), later_main)

    def test_the_base_moving_during_the_tests_refuses_as_main_moved(self):
        self.change("origin/dev", "dev", {"later": "x\n"})
        later_dev = self.change("origin/dev", "next-dev", {"n": "x\n"})
        self.tests(self.move_ref("dev", later_dev))
        out = self.merge()
        self.assert_refused(out, "main_moved", "wait")
        self.assertEqual(self.origin_head(), self.head)
        self.assertNotIn("tested", self.entry())


class SyncBaseTest(BaseBranchBase):
    """`_sync_base`: main goes into the base before anything is judged, by a plain push that nothing can overwrite."""

    def test_main_is_merged_into_the_base_by_a_merge_commit_and_a_fast_forward(self):
        old = self.rev("dev")
        self.advance_main("other", "main\n")
        main = self.rev("main")
        pushes = self.spy_pushes()
        self.assertIsNone(self.sync())
        new = self.rev("dev")
        self.assertEqual(self.parents(new), [old, main])  # origin/<base> first, origin/main second
        self.assertTrue(self.is_ancestor(old, new))  # a fast-forward of dev
        self.assertEqual((git(self.origin, "show", f"{new}:dev-file"), git(self.origin, "show", f"{new}:other")),
                         ("d", "main"))
        self.assertEqual(len(pushes), 1)
        self.assertFalse(any("force" in arg or arg.startswith("+") for arg in pushes[0]), pushes[0])
        self.assertEqual(git(self.repo, "rev-parse", "origin/dev"), new)  # fetched again
        self.assertEqual(self.rev("main"), main)
        self.assertEqual(self.refusals, [])

    def test_nothing_is_pushed_when_the_base_already_holds_main(self):
        before = self.rev("dev")
        pushes = self.spy_pushes()
        self.assertIsNone(self.sync())
        self.assertEqual((pushes, self.rev("dev"), self.refusals), ([], before, []))

    def test_a_base_that_holds_main_but_is_ahead_of_it_is_left_alone(self):
        self.advance_main("other", "main\n")
        self.sync()
        before = self.rev("dev")
        pushes = self.spy_pushes()
        self.assertIsNone(self.sync())  # the second time there is nothing to do
        self.assertEqual((pushes, self.rev("dev")), ([], before))

    def test_main_as_the_base_is_a_noop(self):
        self.advance_main("other", "main\n")
        pushes = self.spy_pushes()
        before = (self.rev("main"), self.rev("dev"))
        self.assertIsNone(self.sync("main"))
        self.assertEqual((pushes, (self.rev("main"), self.rev("dev")), self.refusals), ([], before, []))

    def test_a_conflict_with_main_is_a_humans_and_nothing_is_pushed(self):
        self.advance_main("shared", "main\n")
        self.change("origin/dev", "dev", {"shared": "dev\n"})  # the same new file with other content
        before = self.rev("dev")
        pushes = self.spy_pushes()
        out = self.sync()
        self.assertEqual((out["reason"], out["next"]), ("base_conflict", "human"))
        self.assertIn("dev", out["detail"])
        self.assertEqual((pushes, self.rev("dev")), ([], before))

    def test_the_own_repo_is_refused_for_any_base_other_than_main_even_when_it_holds_main(self):
        self.own.return_value = True
        before = self.rev("dev")
        pushes = self.spy_pushes()
        out = self.sync()  # dev holds main already: the answer is the same, and it comes first
        self.assertEqual((out["reason"], out["next"]), ("own_repo_base", "human"))
        self.advance_main("other", "main\n")
        out = self.sync()
        self.assertEqual((out["reason"], out["next"]), ("own_repo_base", "human"))
        self.assertEqual((pushes, self.rev("dev")), ([], before))

    def test_the_own_repo_on_main_is_not_refused(self):
        self.own.return_value = True
        self.assertIsNone(self.sync("main"))
        self.assertEqual(self.refusals, [])

    def test_a_base_that_moved_while_main_was_merged_is_main_moved_and_stays_as_it_is(self):
        self.advance_main("other", "main\n")
        theirs = self.change("origin/dev", "dev-next", {"x": "1\n"})
        pushes = self.spy_pushes(before_push=lambda: subprocess.run(
            ["git", "--git-dir", str(self.origin), "update-ref", "refs/heads/dev", theirs], check=True))
        out = self.sync()
        self.assertEqual((out["reason"], out["next"]), ("main_moved", "wait"))
        self.assertEqual(len(pushes), 1)
        self.assertEqual(self.rev("dev"), theirs)  # not overwritten
        self.assertFalse(self.is_ancestor("main", "dev"))

    def test_main_moved_is_about_the_base_only(self):
        git(self.repo, "fetch", "-q", "origin")
        dev, main = self.rev("dev"), self.rev("main")
        self.assertFalse(merge._main_moved(self.repo, dev, "dev"))
        self.advance_main("other", "m\n")
        self.assertFalse(merge._main_moved(self.repo, dev, "dev"))  # only main is behind: not a reason to refuse
        self.change("origin/dev", "dev", {"y": "1\n"})
        self.assertTrue(merge._main_moved(self.repo, dev, "dev"))
        self.assertTrue(merge._main_moved(self.repo, main, "main"))
        self.assertTrue(merge._main_moved(self.repo, main))  # the default base is main


class BaseBranchSensitiveTest(BaseBranchBase):
    """The sensitive paths of a PR into a base branch other than main."""
    DOC = ".claude/docs/domain/billing.md"

    def branch_from_dev(self, files):
        self.head = self.change("origin/dev", BRANCH, files)
        self.seed_go_base()

    def refused(self, *paths):
        before = self.origin_head()
        out = self.merge()
        self.assert_refused(out, "sensitive", "human")
        self.assertEqual(out["paths"], list(paths))
        self.assertEqual((self.runs_of("ran"), self.origin_head()), (0, before))

    def test_a_config_path_is_sensitive_on_a_base_too(self):
        self.branch_from_dev({"hooks/guard.sh": "x\n"})
        self.refused("hooks/guard.sh")

    def test_a_path_enforced_in_a_domain_file_only_on_the_base_is_sensitive(self):
        self.change("origin/dev", "dev", {self.DOC: LEDGER_DOC})
        self.assertNotIn(self.DOC, git(self.origin, "ls-tree", "-r", "--name-only", "main"))
        self.branch_from_dev({"src/ledger.py": "x\n"})
        self.refused("src/ledger.py")

    def test_the_same_path_is_fine_without_the_domain_file(self):
        self.branch_from_dev({"src/ledger.py": "x\n"})
        self.assert_merged(self.merge(), self.head)

    def test_a_path_enforced_in_a_domain_file_only_on_main_is_sensitive_once_main_is_in_the_base(self):
        self.branch_from_dev({"src/ledger.py": "x\n"})
        self.change("origin/main", "main", {self.DOC: LEDGER_DOC})
        self.refused("src/ledger.py")
        self.assertTrue(self.is_ancestor("main", "dev"))  # main went into the base before the PR was judged

    def test_a_domain_file_is_sensitive_whatever_the_base(self):
        self.branch_from_dev({self.DOC: "# New\n"})
        self.refused(self.DOC)

    def test_domain_sensitive_is_the_union_of_main_and_the_base_without_repeats(self):
        main_doc = "---\nenforced-in:\n  - src/a.py\n  - src/shared.py\n---\n"
        dev_doc = "---\nenforced-in:\n  - src/b.py\n  - src/shared.py\n---\n"
        self.change("origin/main", "main", {".claude/docs/domain/a.md": main_doc})
        self.change("origin/dev", "dev", {".claude/docs/domain/b.md": dev_doc})
        git(self.repo, "fetch", "-q", "origin")
        union = merge.domain_sensitive(self.repo, "dev")
        self.assertEqual(sorted(union), sorted([".claude/docs/domain/*", "src/a.py", "src/a.py/*", "src/b.py",
                                                "src/b.py/*", "src/shared.py", "src/shared.py/*"]))
        self.assertEqual(len(union), len(set(union)))
        only_main = merge.domain_sensitive(self.repo)  # the default base: main alone
        self.assertEqual(sorted(only_main), sorted([".claude/docs/domain/*", "src/a.py", "src/a.py/*", "src/shared.py",
                                                    "src/shared.py/*"]))
        self.assertEqual(merge.domain_sensitive(self.repo, "main"), only_main)


class RunOutsideBaseTest(BaseBranchBase):
    """`venture run-outside` takes the GO's diff against the repo's base, as `venture merge` does."""

    def setUp(self):
        super().setUp()
        self.seen = self.dir / "seen.txt"
        listing = f"import os; open({str(self.seen)!r}, 'w').write(','.join(sorted(os.listdir('.'))))"
        self.config.outside = {REPO: {"probe": OutsideCommand(["python3", "-c", listing], runs_repo_files=True,
                                                              timeout_min=1)}}

    def test_the_reviewed_branch_runs_when_its_diff_against_the_base_is_the_go(self):
        out = merge.cmd_run_outside(self.config, REF, "probe")
        self.assertEqual(out.get("outcome"), "passed", out)
        self.assertEqual(lead.outside_results(REF)["probe"]["head"], self.head)
        files = self.seen.read_text().split(",")
        self.assertIn("feature", files)
        self.assertIn("dev-file", files)  # the clone is the branch, which starts from dev

    def test_a_push_after_the_go_is_stale_against_the_base_too(self):
        self.change(f"origin/{BRANCH}", BRANCH, {"late": "x\n"})
        out = merge.cmd_run_outside(self.config, REF, "probe")
        self.assertEqual((out.get("ok"), out.get("reason")), (False, "stale_go"), out)
        self.assertFalse(self.seen.exists())


class GhReadyTest(unittest.TestCase):
    def ready(self, **run):
        with mock.patch.object(lead.shutil, "which", return_value="/fake/gh"), \
                mock.patch.object(lead.subprocess, "run", **run) as called:
            return lead._gh_ready(), called

    def test_timeout_is_not_ready(self):
        self.assertFalse(self.ready(side_effect=subprocess.TimeoutExpired("gh", 30))[0])

    def test_oserror_is_not_ready(self):
        self.assertFalse(self.ready(side_effect=OSError("gone"))[0])

    def test_exit_code_decides(self):
        self.assertTrue(self.ready(return_value=subprocess.CompletedProcess([], 0))[0])
        self.assertFalse(self.ready(return_value=subprocess.CompletedProcess([], 1))[0])

    def test_no_gh_on_path_starts_nothing(self):
        with mock.patch.object(lead.shutil, "which", return_value=None), \
                mock.patch.object(lead.subprocess, "run") as called:
            self.assertFalse(lead._gh_ready())
        called.assert_not_called()


class BudgetTest(unittest.TestCase):
    def test_a_whole_merge_fits_the_leads_bash_timeout(self):
        # 4200 s is the `timeout` skills/venture-lead/SKILL.md gives the Bash call of `venture merge`.
        self.assertLess(merge.MERGE_TESTS_TIMEOUT_SEC + merge.MERGE_CARRIER_GRACE_SEC + merge.CI_SETTLE_SEC
                        + merge.CI_TIMEOUT_SEC, 4200)


if __name__ == "__main__":
    unittest.main()
