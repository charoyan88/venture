"""`venture merge` for a repo without gh (ORC-40): the PR is read and merged through the GitHub MCP by a `claude -p` that
may make only the pinned calls, and the merge is then verified from Git. A fake `claude` plays the MCP runs."""

import json
import os
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import lead, merge, report, runner
from orchestrator.tests.test_merge import (BRANCH, FAKE_MERGE_CLAUDE, LEDGER_DOC, REF, URL, BaseBranchBase, MergeBase,
                                           flag, view)
from orchestrator.tests.test_parallel import REPO
from orchestrator.tests.test_runner import git, seed_sandbox

READ = "mcp__github__pull_request_read"
MERGE = "mcp__github__merge_pull_request"
SMALL_URL = "https://github.com/o/r/pull/7"
HEAD = "a" * 40
OTHER = "f" * 40
METHODS = ("get", "get_check_runs", "get_status")
GREEN_RUN = {"status": "completed", "conclusion": "success"}


def pr_texts(*, number=31, url=URL, state="open", merged=False, head="@head", base="main", sha=None, runs=None,
             status_sha=None, statuses=(), runs_total=None, statuses_total=None) -> dict:
    """The three texts the GitHub MCP gives for a PR, by method. `@head` and `@merge` are filled in by the fake claude
    with the pushed branch head and the commit its simulated merge made."""
    runs = [{"head_sha": head, **GREEN_RUN}] if runs is None else list(runs)
    statuses = list(statuses)
    return {
        "get": json.dumps({"number": number, "html_url": url, "state": state, "merged": merged,
                           "head": {"sha": head}, "base": {"ref": base}, "merge_commit_sha": sha}),
        "get_check_runs": json.dumps({"total_count": len(runs) if runs_total is None else runs_total,
                                      "check_runs": runs}),
        "get_status": json.dumps({"sha": head if status_sha is None else status_sha, "state": "success",
                                  "statuses": statuses,
                                  "total_count": len(statuses) if statuses_total is None else statuses_total}),
    }


def small(**kwargs) -> dict:
    return pr_texts(number=7, url=SMALL_URL, head=HEAD, **kwargs)


def texts_of(world: dict) -> list[str]:
    return [world[method] for method in METHODS]


def reads(number=7) -> list[dict]:
    return [{"owner": "o", "repo": "r", "pullNumber": number, "method": method} for method in METHODS]


def tool_use(number, tool_input, name=READ, **fields) -> dict:
    return {"type": "tool_use", "id": f"toolu_{number}", "name": name, "input": tool_input, **fields}


class PinnedCallsTest(unittest.TestCase):
    def setUp(self):
        self.expected = reads()
        self.uses = [tool_use(i, item) for i, item in enumerate(self.expected, 1)]
        self.results = {f"toolu_{i}": (f"text{i}", False) for i in (1, 2, 3)}

    def pinned(self, uses=None, results=None, expected=None, tool=READ):
        texts, why, _ = merge.pinned_calls(self.uses if uses is None else uses,
                                           self.results if results is None else results,
                                           tool, self.expected if expected is None else expected)
        return texts, why

    def refused(self, **kwargs) -> str:
        texts, why = self.pinned(**kwargs)
        self.assertIsNone(texts, why)
        self.assertTrue(why)
        return why

    def test_exactly_the_pinned_calls(self):
        self.assertEqual(self.pinned(), (["text1", "text2", "text3"], ""))

    def test_any_order_and_the_texts_come_back_in_the_order_of_expected(self):
        uses = [self.uses[2], self.uses[0], self.uses[1]]
        self.assertEqual(self.pinned(uses=uses), (["text1", "text2", "text3"], ""))

    def test_a_result_belongs_to_its_call_by_id_only(self):
        uses = [tool_use(1, self.expected[2]), tool_use(2, self.expected[0]), tool_use(3, self.expected[1])]
        self.assertEqual(self.pinned(uses=uses), (["text2", "text3", "text1"], ""))

    def test_a_fourth_call_fails_the_whole_run(self):
        extra = tool_use(4, {"owner": "o", "repo": "r", "pullNumber": 8, "method": "get_check_runs"})
        results = {**self.results, "toolu_4": ('{"check_runs": []}', False)}
        self.refused(uses=[*self.uses, extra], results=results)

    def test_an_input_of_another_pr(self):
        uses = [self.uses[0], tool_use(2, {**self.expected[1], "pullNumber": 8}), self.uses[2]]
        self.assertIn("pinned", self.refused(uses=uses))

    def test_an_extra_key_in_an_input(self):
        uses = [self.uses[0], tool_use(2, {**self.expected[1], "page": 1}), self.uses[2]]
        self.refused(uses=uses)

    def test_a_duplicate_method_and_a_missing_one(self):
        uses = [self.uses[0], self.uses[0] | {"id": "toolu_2"}, self.uses[2]]
        self.refused(uses=uses)

    def test_a_missing_call(self):
        self.refused(uses=self.uses[:2])
        self.refused(uses=[])

    def test_the_wrong_tool(self):
        uses = [self.uses[0], self.uses[1] | {"name": "mcp__github__list_pull_requests"}, self.uses[2]]
        self.assertIn("list_pull_requests", self.refused(uses=uses))
        self.refused(tool=MERGE)

    def test_a_repeated_id(self):
        self.refused(uses=[self.uses[0], self.uses[1] | {"id": "toolu_1"}, self.uses[2]])

    def test_a_missing_or_non_string_id(self):
        for use_id in (None, 5, ["toolu_2"]):
            with self.subTest(use_id):
                self.refused(uses=[self.uses[0], self.uses[1] | {"id": use_id}, self.uses[2]])
        without = dict(self.uses[1])
        del without["id"]
        self.refused(uses=[self.uses[0], without, self.uses[2]])

    def test_true_is_not_one_and_one_point_zero_is_not_one(self):
        expected = [{"owner": "o", "repo": "r", "pullNumber": 1, "method": "get"}]
        results = {"toolu_1": ("t", False)}
        for number in (1, True):
            with self.subTest(number):
                texts, why, _ = merge.pinned_calls([tool_use(1, {**expected[0], "pullNumber": number})], results, READ,
                                                   expected)
                self.assertEqual((texts, why) == (["t"], ""), number == 1 and number is not True)
        for number in (True, 1.0, "1"):
            with self.subTest(repr(number)):
                texts, _, _ = merge.pinned_calls([tool_use(1, {**expected[0], "pullNumber": number})], results, READ,
                                                 expected)
                self.assertIsNone(texts)

    def test_a_result_missing_for_a_call(self):
        self.refused(results={"toolu_1": ("text1", False), "toolu_3": ("text3", False)})
        self.refused(results={})

    def test_a_result_under_an_unknown_id_is_no_result(self):
        self.refused(results={"toolu_x": ("text1", False), "toolu_2": ("text2", False), "toolu_3": ("text3", False)})

    def test_an_error_result_fails_the_run_and_its_text_is_cut(self):
        why = self.refused(results={**self.results, "toolu_2": ("Z" * 500, True)})
        self.assertIn("Z" * 300, why)
        self.assertNotIn("Z" * 301, why)
        self.assertIn("error", why)

    def test_a_use_that_is_not_a_dict(self):
        self.refused(uses=[self.uses[0], "toolu_2", self.uses[2]])
        self.refused(uses=[self.uses[0], None, self.uses[2]])

    def test_an_input_that_is_not_a_dict(self):
        self.refused(uses=[self.uses[0], self.uses[1] | {"input": "get"}, self.uses[2]])
        self.refused(uses=[self.uses[0], self.uses[1] | {"input": None}, self.uses[2]])

    def test_the_merge_call_is_one_exact_call(self):
        want = [{"owner": "o", "repo": "r", "pullNumber": 7, "merge_method": "squash", "expectedHeadSha": HEAD}]
        results = {"toolu_1": ("merged", False)}
        self.assertEqual(merge.pinned_calls([tool_use(1, want[0], MERGE)], results, MERGE, want),
                         (["merged"], "", False))
        for change in ({"merge_method": "merge"}, {"expectedHeadSha": OTHER}, {"pullNumber": 8}, {"commit_title": "x"}):
            with self.subTest(change):
                texts, _, _ = merge.pinned_calls([tool_use(1, {**want[0], **change}, MERGE)], results, MERGE, want)
                self.assertIsNone(texts)

    # --- `refused`: the third value, True only for the tool's own error result of the one exact call ---

    MERGE_WANT = [{"owner": "o", "repo": "r", "pullNumber": 7, "merge_method": "squash", "expectedHeadSha": HEAD}]

    def merge_run(self, uses, results):
        return merge.pinned_calls(uses, results, MERGE, self.MERGE_WANT)

    def test_the_error_result_of_the_one_exact_merge_call_is_refused(self):
        texts, why, refused = self.merge_run([tool_use(1, self.MERGE_WANT[0], MERGE)],
                                             {"toolu_1": ("Pull Request is not mergeable", True)})
        self.assertIsNone(texts)
        self.assertIs(refused, True)
        self.assertIn("Pull Request is not mergeable", why)

    def test_a_clean_run_is_not_refused(self):
        self.assertEqual(self.merge_run([tool_use(1, self.MERGE_WANT[0], MERGE)], {"toolu_1": ("merged", False)}),
                         (["merged"], "", False))
        self.assertEqual(merge.pinned_calls(self.uses, self.results, READ, self.expected)[2], False)

    def test_a_deviating_input_is_never_refused_whatever_its_result_says(self):
        for change in ({"merge_method": "merge"}, {"expectedHeadSha": OTHER}, {"pullNumber": 8}, {"commit_title": "x"}):
            with self.subTest(change):
                texts, _, refused = self.merge_run([tool_use(1, {**self.MERGE_WANT[0], **change}, MERGE)],
                                                   {"toolu_1": ("Not mergeable", True)})
                self.assertIsNone(texts)
                self.assertIs(refused, False)

    def test_a_missing_input_key_is_never_refused(self):
        short = {key: value for key, value in self.MERGE_WANT[0].items() if key != "expectedHeadSha"}
        texts, _, refused = self.merge_run([tool_use(1, short, MERGE)], {"toolu_1": ("Not mergeable", True)})
        self.assertEqual((texts, refused), (None, False))

    def test_the_wrong_tool_is_never_refused(self):
        texts, _, refused = self.merge_run([tool_use(1, self.MERGE_WANT[0], "mcp__github__list_pull_requests")],
                                           {"toolu_1": ("Not mergeable", True)})
        self.assertEqual((texts, refused), (None, False))

    def test_a_tool_whose_name_reads_like_the_error_text_is_not_refused(self):
        """The run called another tool; its name makes the failure text contain `<tool> returned an error`."""
        name = f"{MERGE} returned an error"
        texts, why, refused = self.merge_run([tool_use(1, self.MERGE_WANT[0], name)], {"toolu_1": ("x", True)})
        self.assertIsNone(texts)
        self.assertIn(f"{MERGE} returned an error", why)  # the text alone would pass for a refusal
        self.assertIs(refused, False)

    def test_a_missing_result_is_never_refused(self):
        for results in ({}, {"toolu_x": ("Not mergeable", True)}):
            with self.subTest(results):
                texts, _, refused = self.merge_run([tool_use(1, self.MERGE_WANT[0], MERGE)], results)
                self.assertEqual((texts, refused), (None, False))

    def test_a_number_of_calls_other_than_the_expected_is_never_refused(self):
        error = {"toolu_1": ("Not mergeable", True), "toolu_2": ("Not mergeable", True)}
        exact = tool_use(1, self.MERGE_WANT[0], MERGE)
        for uses in ([], [exact, tool_use(2, self.MERGE_WANT[0], MERGE)],  # none; the exact call twice
                     [exact, tool_use(2, {**self.MERGE_WANT[0], "pullNumber": 99}, MERGE)]):  # an extra, other call
            with self.subTest(len(uses)):
                texts, _, refused = self.merge_run(uses, error)
                self.assertEqual((texts, refused), (None, False))

    def test_a_missing_or_repeated_id_is_never_refused(self):
        for use_id in (None, 5):
            with self.subTest(use_id):
                texts, _, refused = self.merge_run([tool_use(1, self.MERGE_WANT[0], MERGE) | {"id": use_id}],
                                                   {"toolu_1": ("Not mergeable", True)})
                self.assertEqual((texts, refused), (None, False))

    def test_an_error_result_of_a_read_call_fails_the_whole_run(self):
        texts, why, _ = merge.pinned_calls(self.uses, {**self.results, "toolu_2": ("Not Found", True)}, READ,
                                           self.expected)
        self.assertIsNone(texts)
        self.assertIn("Not Found", why)


class McpPrStateTest(unittest.TestCase):
    def state(self, world=None, count=3):
        world = small() if world is None else world
        return merge.mcp_pr_state(SMALL_URL, texts_of(world)[:count])

    def test_a_green_head_is_green(self):
        state = self.state()
        self.assertEqual((state["state"], state["head"], state["base"], state["merge_commit"]),
                         ("OPEN", HEAD, "main", None))
        self.assertEqual(merge.ci_state(state["rollup"], True), "green")

    def test_a_green_status_next_to_a_green_run_is_green(self):
        state = self.state(small(statuses=[{"state": "success"}]))
        self.assertEqual(merge.ci_state(state["rollup"], True), "green")

    def test_a_red_run_on_the_head_is_red(self):
        runs = [{"head_sha": HEAD, **GREEN_RUN}, {"head_sha": HEAD, "status": "completed", "conclusion": "failure"}]
        self.assertEqual(merge.ci_state(self.state(small(runs=runs))["rollup"], True), "red")

    def test_a_red_status_is_red_and_a_pending_one_is_pending(self):
        for status, want in (("failure", "red"), ("error", "red"), ("pending", "pending")):
            with self.subTest(status):
                state = self.state(small(statuses=[{"state": status}]))
                self.assertEqual(merge.ci_state(state["rollup"], True), want)

    def test_a_running_check_is_pending(self):
        runs = [{"head_sha": HEAD, "status": "in_progress", "conclusion": None}]
        self.assertEqual(merge.ci_state(self.state(small(runs=runs))["rollup"], True), "pending")

    def test_a_green_check_run_of_another_commit_is_never_green(self):
        runs = [{"head_sha": HEAD, **GREEN_RUN}, {"head_sha": OTHER, **GREEN_RUN}]
        self.assertEqual(merge.ci_state(self.state(small(runs=runs))["rollup"], True), "pending")
        alone = [{"head_sha": OTHER, **GREEN_RUN}]
        self.assertEqual(merge.ci_state(self.state(small(runs=alone))["rollup"], True), "pending")

    def test_a_check_run_without_a_head_sha_is_never_green(self):
        runs = [dict(GREEN_RUN)]
        self.assertEqual(merge.ci_state(self.state(small(runs=runs))["rollup"], True), "pending")

    def test_a_combined_status_of_another_commit_is_pending(self):
        state = self.state(small(status_sha=OTHER, statuses=[{"state": "success"}]))
        self.assertEqual(merge.ci_state(state["rollup"], True), "pending")

    def test_a_page_shorter_than_its_total_is_pending(self):
        self.assertEqual(merge.ci_state(self.state(small(runs_total=2))["rollup"], True), "pending")
        self.assertEqual(merge.ci_state(self.state(small(statuses_total=1))["rollup"], True), "pending")

    def test_no_checks_at_all_depends_on_has_ci(self):
        state = self.state(small(runs=[]))
        self.assertEqual(merge.ci_state(state["rollup"], True), "pending")
        self.assertEqual(merge.ci_state(state["rollup"], False), "green")

    def test_a_merged_pr_is_merged_whatever_its_state_says(self):
        for state in ("closed", "open"):
            with self.subTest(state):
                got = self.state(small(state=state, merged=True, sha="b" * 40))
                self.assertEqual((got["state"], got["merge_commit"]), ("MERGED", "b" * 40))

    def test_a_closed_pr_that_was_not_merged_is_closed(self):
        self.assertEqual(self.state(small(state="closed"))["state"], "CLOSED")

    def test_the_string_merged_is_not_merged(self):
        got = merge.mcp_pr_state(SMALL_URL, [json.dumps({**json.loads(small()["get"]), "merged": "true"})])
        self.assertEqual(got["state"], "OPEN")

    def test_one_text_is_the_get_alone(self):
        state = self.state(count=1)
        self.assertEqual(state, {"state": "OPEN", "head": HEAD, "base": "main", "merge_commit": None})
        self.assertNotIn("rollup", state)

    def test_another_pr_is_none(self):
        for world in (pr_texts(number=8, url=SMALL_URL, head=HEAD),
                      pr_texts(number=7, url="https://github.com/o/r/pull/8", head=HEAD),
                      pr_texts(number=7, url="https://github.com/o/x/pull/7", head=HEAD),
                      pr_texts(number=7, url="https://github.com/p/r/pull/7", head=HEAD),
                      pr_texts(number=7, url="not a url", head=HEAD)):
            with self.subTest(world["get"]):
                self.assertIsNone(self.state(world))
                self.assertIsNone(self.state(world, count=1))

    def test_a_number_that_is_not_an_int_is_none(self):
        for number in (True, 7.0, "7"):
            with self.subTest(repr(number)):
                self.assertIsNone(self.state(pr_texts(number=number, url=SMALL_URL, head=HEAD)))

    def test_texts_that_are_not_json_objects(self):
        good = texts_of(small())
        for texts in (["not json", *good[1:]], [good[0], "not json", good[2]], [good[0], good[1], "{"],
                      ["[]", *good[1:]], [good[0], "[]", good[2]], [good[0], good[1], "null"], ["7", *good[1:]],
                      [""], ["[]"]):
            with self.subTest(texts):
                self.assertIsNone(merge.mcp_pr_state(SMALL_URL, texts))

    def test_a_get_without_what_it_must_have(self):
        base = json.loads(small()["get"])
        for key in ("head", "base", "state"):
            with self.subTest(key):
                got = {name: value for name, value in base.items() if name != key}
                self.assertIsNone(merge.mcp_pr_state(SMALL_URL, [json.dumps(got)]))
        for key, bad in (("head", {"sha": 5}), ("head", "abc"), ("base", {"ref": None}), ("base", []), ("state", 1)):
            with self.subTest(key=key, bad=bad):
                self.assertIsNone(merge.mcp_pr_state(SMALL_URL, [json.dumps({**base, key: bad})]))

    def test_lists_that_are_not_lists(self):
        good = texts_of(small())
        for runs in ("[]", "null", '{"check_runs": {}}', '{"total_count": 0}'):
            with self.subTest(runs):
                self.assertIsNone(merge.mcp_pr_state(SMALL_URL, [good[0], runs, good[2]]))
        for status in ('{"sha": "x", "statuses": {}}', '{"sha": "x"}', "[]"):
            with self.subTest(status):
                self.assertIsNone(merge.mcp_pr_state(SMALL_URL, [good[0], good[1], status]))

    def test_a_number_of_texts_other_than_one_or_three(self):
        good = texts_of(small())
        for count in (0, 2, 4):
            with self.subTest(count):
                self.assertIsNone(merge.mcp_pr_state(SMALL_URL, (good * 2)[:count]))

    def test_a_url_that_is_not_a_pr_is_none(self):
        self.assertIsNone(merge.mcp_pr_state("https://example.com/x", texts_of(small())))


# The fake `claude` of the MCP runs, put in front of the merge's own fake (FAKE_MERGE_CLAUDE: the carrier of the repo's
# tests): a run whose settings allow an `mcp__github__` tool is an MCP run, any other falls through to the carrier.
# The prompt says which tool and lists the pinned inputs, one JSON object per line; the fake makes exactly those calls,
# one tool_use and one tool_result each, and prints stream-json to stdout. It reads its scenario from a file next to
# itself (worker_env() scrubs the environment) and writes nothing but stdout and its own log, which records every
# invocation. A merge call SIMULATES GitHub's squash merge in the bare origin: one commit on the base whose parent is
# the base's tip and whose tree is the PR head's. scenario.json:
#   origin, branch, base   the bare repo, the PR branch, the base branch
#   before                 a list of worlds ({method: text}); the n-th pre-merge read gets before[n], the last stays
#   after                  the world once a merge was made. `@head` and `@merge` in a text are filled in
#   deviate                {"read" | "merge" | "verify": name}: what the run does wrong (see below)
#   merge_error            text: the merge call comes back as an error and merges nothing. So does a merge call whose
#                          `expectedHeadSha` is not the branch's head in the origin at that moment (GitHub's check)
#   commit                 ok, wrong_parent, wrong_tree or not_on_base: what the simulated merge makes
#   limit                  [kind, n]: from the n-th run of that kind on, a usage-limit result and no calls
#   limit_after_call       true: those runs make the pinned calls first, each coming back as an error ("rate limited")
#   deviate (more)         named_error: another tool whose name reads "<tool> returned an error"
# A run is a `read` (the three reads), a `verify` (the one `get` read) or the `merge`.
FAKE_MCP_PREFIX = r'''#!/usr/bin/env python3
import json, os, re, subprocess, sys
if os.path.isdir(os.path.join(os.getcwd(), "orchestrator", "tests")):  # the real worktree: a test forgot its cwd
    sys.exit("fake claude started in the repository's own worktree")


def mcp(args, settings):
    here = os.path.dirname(os.path.abspath(__file__))
    prompt = args[1]
    tool = re.search(r"mcp__github__\w+", prompt).group(0)
    inputs = [json.loads(line) for line in prompt.splitlines() if line.startswith("{")]
    scenario = json.load(open(os.path.join(here, "mcp-scenario.json")))
    log = os.path.join(here, "mcp-log.jsonl")
    prior = [json.loads(line) for line in open(log)] if os.path.exists(log) else []
    kind = "merge" if tool.endswith("merge_pull_request") else "verify" if len(inputs) == 1 else "read"
    record = {"kind": kind, "tool": tool, "inputs": inputs, "argv": args, "cwd": os.getcwd(), "settings": settings,
              "env_keys": sorted(os.environ), "performed": False, "commit": None,
              "tmpdir": os.environ.get("CLAUDE_CODE_TMPDIR"),
              "tmpdir_isdir": os.path.isdir(os.environ.get("CLAUDE_CODE_TMPDIR", ""))}

    def event(**fields):
        print(json.dumps(fields), flush=True)

    def save():
        with open(log, "a") as fh:
            fh.write(json.dumps(record) + "\n")

    limit = scenario.get("limit")
    if limit and limit[0] == kind and sum(p["kind"] == kind for p in prior) >= limit[1]:
        save()
        if scenario.get("limit_after_call"):  # the limit hits once the exact call was made and came back as an error
            for number, item in enumerate(inputs, 1):
                event(type="assistant", message={"content": [{"type": "tool_use", "id": f"toolu_{number}",
                                                              "name": tool, "input": item}]})
                event(type="user", message={"content": [{"type": "tool_result", "tool_use_id": f"toolu_{number}",
                                                         "content": [{"type": "text", "text": "rate limited"}],
                                                         "is_error": True}]})
        event(type="result", subtype="success", is_error=True, result="Claude AI usage limit reached|4102444800")
        sys.exit(0)

    origin, branch, base = scenario["origin"], scenario["branch"], scenario["base"]

    def g(*a):
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@t"}
        return subprocess.run(["git", "--git-dir", origin, *a], check=True, capture_output=True, text=True,
                              env=env).stdout.strip()

    head = g("rev-parse", "refs/heads/" + branch)
    merged = any(p["performed"] for p in prior)
    commit = next((p["commit"] for p in reversed(prior) if p["performed"]), None)
    merge_error = scenario.get("merge_error")
    if kind == "merge" and not merge_error and inputs[0].get("expectedHeadSha") != head:
        # GitHub's own refusal of a stale expectedHeadSha: the branch moved after the head that was tested
        merge_error = "Head branch was modified. Review and try the merge again."
    if kind == "merge" and not merge_error:
        tip = g("rev-parse", "refs/heads/" + base)
        how = scenario.get("commit", "ok")
        tree = g("rev-parse", head + "^{tree}")
        parent = tip
        if how == "wrong_tree":
            tree = g("rev-parse", tip + "^{tree}")
        if how == "wrong_parent":
            parent = g("commit-tree", g("rev-parse", tip + "^{tree}"), "-m", "stray")
        commit = g("commit-tree", tree, "-p", parent, "-m", "squash " + branch)
        g("update-ref", "refs/heads/" + ("stray-merge" if how == "not_on_base" else base), commit)
        record.update(performed=True, commit=commit)

    def text_of(method):
        if merged:
            world = scenario["after"]
        else:
            before = scenario["before"]
            world = before[min(sum(p["kind"] == "read" for p in prior), len(before) - 1)]
        return world[method].replace("@head", head).replace("@merge", commit or "")

    calls = []
    for item in inputs:
        if kind == "merge":
            if merge_error:
                calls.append([tool, dict(item), merge_error, True])
            else:
                calls.append([tool, dict(item), json.dumps({"sha": commit, "merged": True, "message": "merged"}), False])
        else:
            calls.append([tool, dict(item), text_of(item["method"]), False])
    deviation = (scenario.get("deviate") or {}).get(kind)
    if deviation == "extra":
        extra = {**inputs[0], "pullNumber": 99}
        if kind != "merge":
            extra["method"] = "get_check_runs"
        green = json.dumps({"total_count": 1, "check_runs": [{"head_sha": head, "status": "completed",
                                                              "conclusion": "success"}]})
        calls.append([tool, extra, green, False])
    elif deviation == "other_pr":
        calls[0][1]["pullNumber"] = 99
    elif deviation == "missing":
        calls.pop()
    elif deviation == "wrong_tool":
        for call in calls:
            call[0] = "mcp__github__list_pull_requests"
    elif deviation == "named_error":  # another tool, whose name reads like the pinned tool's error result
        for call in calls:
            call[0] = tool + " returned an error"
    elif deviation == "extra_key":
        calls[0][1]["draft"] = False
    elif deviation == "other_method":
        calls[0][1]["merge_method"] = "merge"
    elif deviation == "error":
        calls[0][2], calls[0][3] = "Not Found", True
    save()
    event(type="system", subtype="init", session_id="s")
    for number, (name, tool_input, text, is_error) in enumerate(calls, 1):
        event(type="assistant", message={"content": [{"type": "tool_use", "id": f"toolu_{number}", "name": name,
                                                      "input": tool_input}]})
        event(type="user", message={"content": [{"type": "tool_result", "tool_use_id": f"toolu_{number}",
                                                 "content": [{"type": "text", "text": text}], "is_error": is_error}]})
    event(type="result", subtype="success", is_error=False, result="ok", total_cost_usd=0.01, num_turns=2,
          session_id="s")
    sys.exit(0)


_args = sys.argv[1:]
if _args == ["--version"]:
    print("2.1.0 (Claude Code, fake)")
    sys.exit(0)
_settings = json.load(open(_args[_args.index("--settings") + 1]))
if any(rule.startswith("mcp__github__") for rule in _settings["permissions"]["allow"]):
    mcp(_args, _settings)
'''


class McpMixin:
    """Mixed in front of MergeBase or BaseBranchBase: `github_mcp` for the repo, a repo without gh, the fake claude that
    plays MCP runs and the carrier of the tests, and a branch whose tests are already done (`tested`)."""

    def setUp(self):
        super().setUp()
        self.base = getattr(self, "BASE", "main")
        self.config.automerge.github_mcp = [REPO]
        self.gh_ready.return_value = False  # a repo that has no gh: what comes after the merge must not look for one
        claude = self.dir / "bin" / "claude"
        claude.write_text(FAKE_MCP_PREFIX + FAKE_MERGE_CLAUDE)
        claude.chmod(0o755)
        self.scenario_file = self.dir / "bin" / "mcp-scenario.json"
        self.mcp_log = self.dir / "bin" / "mcp-log.jsonl"
        self.scenario()
        self.tested()

    def world(self, **kwargs) -> dict:
        return pr_texts(**{"base": self.base, **kwargs})

    def scenario(self, **over):
        self.scenario_file.write_text(json.dumps({
            "origin": str(self.origin), "branch": BRANCH, "base": self.base, "deviate": {},
            "before": [self.world()], "after": self.world(state="closed", merged=True, sha="@merge"), **over}))

    def tip(self) -> str:
        return git(self.origin, "rev-parse", self.base)

    def tested(self):
        """The branch was rebased and tested on the current base: the merge goes straight to CI and the merge call."""
        lead._merge_state(REF, tested={"head": self.head, "main": self.tip()})

    def untested(self):
        lead._merge_write(REF, {key: value for key, value in self.entry().items() if key != "tested"})

    def new_go(self):
        """What a new review GO does: the whole entry is rewritten."""
        lead._merge_write(REF, {"repo": str(self.repo), "branch": BRANCH, "pr": URL,
                                "go": {"diff_id": "0" * 64, "at": lead.iso()}})

    def mcp_runs(self, kind=None) -> list[dict]:
        if not self.mcp_log.exists():
            return []
        runs = [json.loads(line) for line in self.mcp_log.read_text().splitlines()]
        return [run for run in runs if kind is None or run["kind"] == kind]

    def kinds(self) -> list[str]:
        return [run["kind"] for run in self.mcp_runs()]

    def assert_no_gh(self):
        self.assertEqual(self.gh_calls(), [])

    def assert_unverified(self, out, target):
        self.assert_refused(out, "merge_unverified", "human")
        self.assertEqual(self.entry()["failed"], {"reason": "merge_unverified", "main": target})
        self.assertIn(REF, lead._merge_entries())
        self.assertEqual(report.load_runs(self.config.log_dir), [])  # no Done row


class McpIntoMainTest(McpMixin, MergeBase):
    """A repo in github_mcp whose base is main (the config refuses it; this is what is left if it ever got through)."""

    def test_a_repo_that_merges_through_the_mcp_never_merges_into_main(self):
        out = self.merge()
        self.assert_refused(out, "mcp_into_main", "human")
        self.assertEqual(self.mcp_runs(), [])
        self.gh_ready.assert_not_called()
        self.assert_no_gh()
        self.assertEqual(self.carrier_runs(), [])
        self.assertEqual(self.origin_head(), self.head)
        self.assertEqual(report.load_runs(self.config.log_dir), [])


class McpMergeTest(McpMixin, BaseBranchBase):
    """The MCP path into `dev`: a repo that merges through the MCP never has main as its base."""

    def advance_base(self, path, text):
        self.change(f"origin/{self.base}", self.base, {path: text})

    def test_a_green_pr_is_merged_by_one_pinned_call_and_gh_is_never_asked(self):
        target = self.tip()
        out = self.merge()
        self.assertEqual((out["ok"], out["outcome"], out["head"], out["pr"]), (True, "Done", self.head, URL), out)
        self.assertEqual(self.kinds(), ["read", "read", "merge", "verify"])  # the PR, the CI look, the merge, the check
        (call,) = self.mcp_runs("merge")
        self.assertEqual(call["tool"], MERGE)
        self.assertEqual(call["inputs"], [{"owner": "venture", "repo": "ii", "pullNumber": 31,
                                           "merge_method": "squash", "expectedHeadSha": self.head}])
        for run in self.mcp_runs("read"):
            self.assertEqual(sorted(item["method"] for item in run["inputs"]), sorted(METHODS))
            self.assertTrue(all(item["pullNumber"] == 31 and item["repo"] == "ii" for item in run["inputs"]))
        (verify,) = self.mcp_runs("verify")
        self.assertEqual(verify["inputs"], [{"owner": "venture", "repo": "ii", "pullNumber": 31, "method": "get"}])
        self.assert_no_gh()
        # what the simulated GitHub merge left in origin is what the code accepted: one commit on the base
        self.assertEqual(git(self.origin, "rev-parse", f"{self.base}^"), target)
        self.assertEqual(git(self.origin, "rev-parse", f"{self.base}^{{tree}}"),
                         git(self.origin, "rev-parse", f"{self.head}^{{tree}}"))
        self.assertNotIn(REF, lead._merge_entries())
        self.assertEqual([(row["stage"], row["outcome"]) for row in report.load_runs(self.config.log_dir)],
                         [("merge", "Done")])
        self.assertEqual(self.carrier_runs(), [])  # the tests were done already

    def test_the_whole_flow_with_a_rebase_waits_for_ci_at_the_mcp_pace(self):
        self.advance_base("other", "base\n")
        self.untested()
        target = self.tip()
        running = {"head_sha": "@head", "status": "in_progress", "conclusion": None}
        self.scenario(before=[self.world(), self.world(runs=[running]), self.world()])
        with mock.patch.object(merge, "CI_TIMEOUT_SEC", 30):
            out = self.merge()
        pushed = self.origin_head()
        self.assertNotEqual(pushed, self.head)
        self.assertEqual((out["ok"], out["outcome"], out["head"]), (True, "Done", pushed), out)
        self.assertEqual(self.kinds(), ["read", "read", "read", "merge", "verify"])
        self.assertEqual(self.sleeps, [merge.CI_SETTLE_SEC, merge.CI_POLL_MCP_SEC])
        self.assertNotEqual(merge.CI_POLL_MCP_SEC, merge.CI_POLL_SEC)
        (call,) = self.mcp_runs("merge")
        self.assertEqual(call["inputs"][0]["expectedHeadSha"], pushed)  # the rebased head, not the one from the PR
        self.assertEqual(len(self.carrier_runs()), 1)  # the repo's tests ran in the carrier, by the same fake claude
        self.assertEqual(self.runs_of("ran"), 1)
        self.assertEqual(git(self.origin, "rev-parse", f"{self.base}^"), target)
        self.assert_no_gh()

    def test_a_poll_that_ran_out_of_time_is_pending(self):
        self.advance_base("other", "base\n")
        self.untested()
        running = {"head_sha": "@head", "status": "in_progress", "conclusion": None}
        self.scenario(before=[self.world(runs=[running])])
        out = self.merge()  # CI_TIMEOUT_SEC is 0 in these tests: one poll
        self.assert_refused(out, "ci_pending", "wait")
        self.assertEqual(self.mcp_runs("merge"), [])

    def test_the_sandbox_check_comes_first(self):
        seed_sandbox(state="failed")
        out = self.merge()
        self.assert_refused(out, "sandbox", "wait")
        self.assertEqual(self.mcp_runs(), [])
        self.gh_ready.assert_not_called()
        self.assert_no_gh()

    def test_no_sandbox_check_at_all_is_the_same(self):
        lead.state_dir().joinpath("sandbox-check.json").unlink()
        self.assert_refused(self.merge(), "sandbox", "wait")
        self.assertEqual(self.mcp_runs(), [])

    def test_a_read_that_deviates_from_the_pinned_calls_is_no_read(self):
        for deviation in ("extra", "other_pr", "missing", "wrong_tool", "extra_key", "error"):
            with self.subTest(deviation):
                lead._merge_drop(REF, "reads_failed")  # each case is a first rejected read, not the third in a row
                self.scenario(deviate={"read": deviation})
                out = self.merge()
                self.assert_refused(out, "pr_unknown", "wait")
                self.assertIn("MCP", out["detail"])
                self.assertEqual(self.mcp_runs("merge"), [])
                self.assertNotIn("failed", self.entry())
        self.gh_ready.assert_not_called()
        self.assert_no_gh()

    def test_a_get_about_another_pr_is_no_read(self):
        self.scenario(before=[pr_texts(number=32, url="https://github.com/venture/ii/pull/32")])
        self.assert_refused(self.merge(), "pr_unknown", "wait")
        self.scenario(before=[pr_texts(url="https://github.com/venture/other/pull/31")])
        self.assert_refused(self.merge(), "pr_unknown", "wait")
        self.assertEqual(self.mcp_runs("merge"), [])

    def test_a_read_that_is_not_json_is_no_read(self):
        self.scenario(before=[{"get": "<html>", "get_check_runs": "{}", "get_status": "{}"}])
        self.assert_refused(self.merge(), "pr_unknown", "wait")
        self.assertEqual(self.mcp_runs("merge"), [])

    def test_ci_is_never_green_off_a_check_of_another_commit(self):
        foreign = [{"head_sha": "f" * 40, **GREEN_RUN}]
        self.scenario(before=[self.world(runs=foreign)])
        self.assert_refused(self.merge(), "ci_pending", "wait")
        self.assertEqual(self.mcp_runs("merge"), [])

    def test_a_head_that_is_not_the_one_to_merge_is_pending(self):
        self.scenario(before=[self.world(head="f" * 40)])
        self.assert_refused(self.merge(), "ci_pending", "wait")
        self.assertEqual(self.mcp_runs("merge"), [])

    def test_red_ci_is_stored_and_merges_nothing(self):
        red = [{"head_sha": "@head", "status": "completed", "conclusion": "failure"}]
        self.scenario(before=[self.world(runs=red)])
        target = self.tip()
        out = self.merge()
        self.assert_refused(out, "ci_failed", "wait")
        self.assertEqual(self.entry()["failed"], {"reason": "ci_failed", "main": target})
        self.assertEqual(self.mcp_runs("merge"), [])

    def test_a_sensitive_pr_is_refused_before_any_merge_run(self):
        self.advance_base(".claude/docs/domain/billing.md", LEDGER_DOC)
        self.head = self.change(f"origin/{self.base}", BRANCH, {"src/ledger.py": "x\n"})
        self.seed_go_base()
        self.tested()
        out = self.merge()
        self.assert_refused(out, "sensitive", "human")
        self.assertEqual(out["paths"], ["src/ledger.py"])
        # the PR itself is read first (its state decides whether it is judged at all), nothing after that
        self.assertEqual(self.kinds(), ["read"])
        self.assertEqual(self.carrier_runs(), [])

    def test_a_pr_into_another_base_is_a_humans(self):
        self.scenario(before=[self.world(base="other")])
        out = self.merge()
        self.assert_refused(out, "wrong_base", "human")
        self.assertEqual(self.kinds(), ["read"])

    def test_a_pr_retargeted_while_the_tests_and_ci_ran_is_a_humans_and_merges_nothing(self):
        """S4: the read that says CI is green must still show the repo's base; the merge call has no base of its own."""
        self.scenario(before=[self.world(), self.world(base="main")])  # the first read, then the CI look
        out = self.merge()
        self.assert_refused(out, "wrong_base", "human")
        self.assertIn("retargeted", out["detail"])
        self.assertEqual(self.kinds(), ["read", "read"])
        self.assertEqual(self.mcp_runs("merge"), [])
        self.assertNotIn("failed", self.entry())

    def test_a_closed_pr_and_a_merged_one_are_read_through_the_mcp_too(self):
        self.scenario(before=[self.world(state="closed")])
        self.assert_refused(self.merge(), "closed", "human")
        self.assertEqual(self.mcp_runs("merge"), [])
        self.scenario(before=[self.world(state="closed", merged=True, head="b" * 40)])
        out = self.merge()
        self.assertEqual((out["ok"], out["outcome"], out["head"]), (True, "Done", "b" * 40), out)
        self.assertEqual(self.mcp_runs("merge"), [])
        self.assert_no_gh()

    # --- the merge call and what is checked after it ---

    def test_a_refusal_of_the_merge_is_merge_failed_with_githubs_words_and_can_be_retried(self):
        self.scenario(merge_error="Pull Request is not mergeable: required check is expected")
        out = self.merge()
        self.assert_refused(out, "merge_failed", "wait")
        self.assertIn("required check is expected", out["detail"])
        self.assertEqual(self.kinds(), ["read", "read", "merge", "verify"])
        self.assertNotIn("failed", self.entry())  # not sticky: the next cycle tries again
        self.assertIn("tested", self.entry())
        self.assertNotIn("merge", [row["stage"] for row in report.load_runs(self.config.log_dir)])
        self.scenario()
        out = self.merge()
        self.assertEqual((out["ok"], out["outcome"]), (True, "Done"), out)
        self.assertEqual(len(self.mcp_runs("merge")), 2)

    def test_another_head_after_the_call_is_unverified_and_sticks(self):
        target = self.tip()
        self.scenario(after=self.world(state="closed", merged=True, head="f" * 40, sha="@merge"))
        out = self.merge()
        self.assert_unverified(out, target)
        self.assertTrue(out["notify"])
        self.assertEqual(len(self.mcp_runs("merge")), 1)
        # GitHub now reads as merged with the right head: the next run still refuses, and asks nothing at all
        self.scenario()
        seen = len(self.mcp_runs())
        again = self.merge()
        self.assert_refused(again, "merge_unverified", "human")
        self.assertFalse(again["notify"])
        self.assertEqual(len(self.mcp_runs()), seen)
        self.assertEqual(self.entry()["failed"], {"reason": "merge_unverified", "main": target})
        self.assertEqual(report.load_runs(self.config.log_dir), [])
        self.assertEqual(self.carrier_runs(), [])
        self.assert_no_gh()

    def test_only_a_new_review_go_lifts_it(self):
        target = self.tip()
        self.scenario(after=self.world(state="closed", merged=True, head="f" * 40, sha="@merge"))
        self.assert_unverified(self.merge(), target)
        self.scenario()
        self.assert_refused(self.merge(), "merge_unverified", "human")
        self.new_go()
        out = self.merge()  # the PR does read as merged by now: closed as an outside merge, no second merge call
        self.assertEqual((out["ok"], out["outcome"]), (True, "Done"), out)
        self.assertEqual(len(self.mcp_runs("merge")), 1)
        self.assertNotIn(REF, lead._merge_entries())

    def test_an_extra_call_in_the_verification_read_is_unverified(self):
        target = self.tip()
        self.scenario(deviate={"verify": "extra"})
        self.assert_unverified(self.merge(), target)
        self.assertEqual(self.kinds(), ["read", "read", "merge", "verify"])

    def test_a_merge_commit_that_does_not_sit_on_the_tested_base_is_unverified(self):
        target = self.tip()
        self.scenario(commit="wrong_parent")
        self.assert_unverified(self.merge(), target)

    def test_a_merge_commit_with_another_tree_is_unverified(self):
        target = self.tip()
        self.scenario(commit="wrong_tree")
        out = self.merge()
        self.assert_unverified(out, target)
        self.assertEqual(git(self.origin, "rev-parse", f"{self.base}^"), target)  # the parent was right: the tree failed

    def test_a_merge_commit_that_is_not_on_the_base_is_unverified(self):
        target = self.tip()
        self.scenario(commit="not_on_base")
        self.assert_unverified(self.merge(), target)
        self.assertEqual(self.tip(), target)

    def unverified_with_sha(self, sha):
        target = self.tip()
        self.scenario(after=self.world(state="closed", merged=True, sha=sha))
        self.assert_unverified(self.merge(), target)

    def test_no_merge_commit_sha_is_unverified(self):
        self.unverified_with_sha(None)

    def test_an_empty_merge_commit_sha_is_unverified(self):
        self.unverified_with_sha("")

    def test_an_abbreviated_merge_commit_sha_is_unverified(self):
        self.unverified_with_sha("abc1234")

    def test_a_merge_commit_sha_that_is_not_lowercase_hex_is_unverified(self):
        self.unverified_with_sha("G" * 40)

    def test_a_merge_commit_sha_that_is_not_a_string_is_unverified(self):
        self.unverified_with_sha(7)

    def unverified_after_a_deviating_merge_call(self, deviation):
        target = self.tip()
        self.scenario(deviate={"merge": deviation})
        out = self.merge()
        self.assert_unverified(out, target)  # the fake merged for real, and the PR reads merged: still no pass
        self.assertIn("merge_pull_request", out["detail"])
        self.assertEqual(len(self.mcp_runs("merge")), 1)

    def test_a_merge_call_with_another_method_is_unverified_though_the_pr_reads_merged(self):
        self.unverified_after_a_deviating_merge_call("other_method")

    def test_a_second_merge_call_is_unverified_though_the_pr_reads_merged(self):
        self.unverified_after_a_deviating_merge_call("extra")

    def test_a_merge_call_of_another_tool_is_unverified_though_the_pr_reads_merged(self):
        self.unverified_after_a_deviating_merge_call("wrong_tool")

    def test_a_deviating_merge_call_is_unverified_though_the_pr_is_still_open(self):
        """S1: another call may have merged something else, so an open PR is no proof that nothing happened."""
        target = self.tip()
        self.scenario(deviate={"merge": "wrong_tool"}, merge_error="x")
        out = self.merge()
        self.assert_unverified(out, target)  # the PR is still open
        self.assertEqual(len(self.mcp_runs("merge")), 1)
        again = self.merge()  # sticky: no second merge run
        self.assert_refused(again, "merge_unverified", "human")
        self.assertEqual(len(self.mcp_runs("merge")), 1)

    def test_a_process_killed_before_the_verdict_is_stored_is_unverified_on_the_next_run(self):
        """S2: the merge call was made and the PR reads merged with the right head, but nothing was verified."""
        target = self.tip()
        with mock.patch.object(merge, "_mcp_verify", side_effect=RuntimeError("killed")):
            with self.assertRaisesRegex(RuntimeError, "killed"):
                self.merge()
        self.assertEqual(len(self.mcp_runs("merge")), 1)
        self.assertEqual(self.entry()["failed"], {"reason": "merge_unverified", "main": target})
        seen = len(self.mcp_runs())
        again = self.merge()
        self.assert_refused(again, "merge_unverified", "human")
        self.assertEqual(len(self.mcp_runs()), seen)
        self.assertIn(REF, lead._merge_entries())
        self.assertEqual(report.load_runs(self.config.log_dir), [])  # no Done row

    def test_the_verification_read_failing_is_unverified(self):
        target = self.tip()
        self.scenario(deviate={"verify": "error"})
        self.assert_unverified(self.merge(), target)

    # --- a merge run that is no clean refusal ---

    def test_a_merge_run_cut_by_the_usage_limit_before_any_call_is_unverified_and_sticks(self):
        target = self.tip()
        self.scenario(limit=["merge", 0])  # the limit hits at once: no tool call at all
        out = self.merge()
        self.assert_unverified(out, target)
        self.assertEqual(self.kinds(), ["read", "read", "merge", "verify"])
        self.assertEqual(self.tip(), target)
        self.assertIsNotNone(lead.active_pause())  # the limit paused the lead as well
        self.assertNotIn("merge", [row["stage"] for row in report.load_runs(self.config.log_dir)])
        # sticky, and ahead of the pause: the next run refuses for the same reason and asks nothing
        self.scenario()
        seen = len(self.mcp_runs())
        again = self.merge()
        self.assert_refused(again, "merge_unverified", "human")
        self.assertEqual(len(self.mcp_runs()), seen)
        self.assertEqual(self.entry()["failed"], {"reason": "merge_unverified", "main": target})

    def test_a_merge_run_with_no_call_is_unverified_though_the_pr_reads_merged(self):
        """The run shows no call but the PR is merged (the fake merged it for real): that is no verification."""
        target = self.tip()
        self.scenario(deviate={"merge": "missing"})
        out = self.merge()
        self.assert_unverified(out, target)
        self.assertIn("merge_pull_request", out["detail"])
        self.assertEqual(len(self.mcp_runs("merge")), 1)
        self.assertEqual(report.load_runs(self.config.log_dir), [])

    def test_a_merge_run_with_no_call_is_not_merge_failed_when_the_pr_is_still_open(self):
        target = self.tip()
        self.scenario(deviate={"merge": "missing"}, merge_error="x")
        self.assert_unverified(self.merge(), target)  # an open PR is no proof that nothing happened
        self.assertEqual(len(self.mcp_runs("merge")), 1)

    def test_a_tool_named_like_the_error_text_is_a_deviation_and_not_a_refusal(self):
        """A call of another tool, whose name makes the failure text read `<tool> returned an error`."""
        target = self.tip()
        self.scenario(deviate={"merge": "named_error"}, merge_error="x")  # the PR stays open
        out = self.merge()
        self.assert_unverified(out, target)  # not merge_failed: that is only for the exact call's own error
        self.assertIn("deviated", out["detail"])
        again = self.merge()
        self.assert_refused(again, "merge_unverified", "human")

    def test_the_exact_call_that_came_back_as_an_error_is_a_refusal_not_a_deviation(self):
        self.scenario(merge_error="Pull Request is not mergeable")
        out = self.merge()
        self.assert_refused(out, "merge_failed", "wait")
        self.assertNotIn("deviated", out["detail"])
        self.assertNotIn("failed", self.entry())

    def test_a_run_cut_by_the_limit_after_the_exact_error_call_is_not_a_refusal(self):
        """The usage limit ended the run: the error result may be the limit's, so the call is not a clean refusal."""
        target = self.tip()
        self.scenario(limit=["merge", 0], limit_after_call=True)
        out = self.merge()
        self.assert_unverified(out, target)  # the PR is open, and still not merge_failed
        (call,) = self.mcp_runs("merge")
        self.assertEqual(self.tip(), target)
        # the premise: what the stream shows, without the limit, is the exact call's own error result
        uses, results = merge._stream_events(Path(call["cwd"]) / runner.STREAM_LOG)
        want = [merge._mcp_input(URL, merge_method="squash", expectedHeadSha=self.head)]
        self.assertIs(merge.pinned_calls(uses, results, MERGE, want)[2], True)

    def test_a_merge_call_pinned_to_a_head_the_branch_no_longer_has_merges_nothing(self):
        """The branch moved in origin after the head that was tested: GitHub refuses the stale expectedHeadSha."""
        target = self.tip()
        real = merge._mcp_merge
        moved = []

        def moving(ref, url, head, log_dir):
            moved.append(self.change(f"origin/{BRANCH}", BRANCH, {"late": "x\n"}))  # pushed after the tested head
            return real(ref, url, head, log_dir)

        with mock.patch.object(merge, "_mcp_merge", side_effect=moving):
            out = self.merge()
        self.assert_refused(out, "merge_failed", "wait")
        self.assertIn("modified", out["detail"])  # GitHub's words, from the fake
        (call,) = self.mcp_runs("merge")
        self.assertEqual(call["inputs"][0]["expectedHeadSha"], self.head)
        self.assertNotEqual(self.origin_head(), self.head)
        self.assertEqual(self.origin_head(), moved[0])
        self.assertIs(call["performed"], False)
        self.assertEqual(self.tip(), target)  # the PR was not merged: nothing landed on the base
        self.assertEqual(self.kinds(), ["read", "read", "merge", "verify"])
        self.assertNotIn("failed", self.entry())  # a refusal that is retried
        self.assertNotIn("merge", [row["stage"] for row in report.load_runs(self.config.log_dir)])

    def test_a_merge_call_pinned_to_the_current_head_is_merged(self):
        """The control of the test above: the fake merges when expectedHeadSha is the branch's head."""
        target = self.tip()
        self.assertTrue(self.merge()["ok"])
        (call,) = self.mcp_runs("merge")
        self.assertIs(call["performed"], True)
        self.assertNotEqual(self.tip(), target)

    # --- the entry is changed by the key, not rewritten ---

    def test_what_another_writer_stored_during_the_merge_survives_and_only_failed_goes(self):
        lead._merge_state(REF, note="stored before")
        real = merge._mcp_verify

        def verify(*args, **kwargs):
            lead._merge_state(REF, late="stored during the verification")  # another process, mid-merge
            out = real(*args, **kwargs)
            lead._merge_state(REF, later="stored after the read", next="human")
            return out

        self.scenario(merge_error="not mergeable")  # the verdict is `failed`: the sticky key is dropped, the entry stays
        with mock.patch.object(merge, "_mcp_verify", side_effect=verify):
            out = self.merge()
        self.assert_refused(out, "merge_failed", "wait")
        entry = self.entry()
        self.assertNotIn("failed", entry)
        self.assertEqual((entry["note"], entry["late"], entry["later"]),
                         ("stored before", "stored during the verification", "stored after the read"))
        self.assertEqual(entry["tested"], {"head": self.head, "main": self.tip()})
        self.assertEqual((entry["repo"], entry["branch"], entry["pr"]), (str(self.repo), BRANCH, URL))
        self.assertIn("go", entry)

    # --- rejected reads in a row ---

    def reads_failed(self):
        return (self.entry() or {}).get("reads_failed", 0)

    def rejected_read(self, deviation="extra"):
        self.scenario(deviate={"read": deviation})
        return self.merge()

    def test_the_first_two_rejected_reads_wait_and_the_third_is_a_humans(self):
        for count in (1, 2):
            out = self.rejected_read()
            self.assert_refused(out, "pr_unknown", "wait")
            self.assertEqual(self.reads_failed(), count)
        out = self.rejected_read()
        self.assert_refused(out, "pr_unreadable", "human")
        self.assertEqual(self.reads_failed(), merge.MCP_READS_FAILED_MAX)
        self.assertEqual(merge.MCP_READS_FAILED_MAX, 3)
        self.assertIn("3", out["detail"])
        self.assertEqual(self.mcp_runs("merge"), [])
        self.assert_no_gh()

    def test_pr_unreadable_is_sticky_and_starts_no_more_reads(self):
        for _ in range(3):
            self.rejected_read()
        self.scenario()  # from here on the server would answer a good read: none is asked for
        runs = len(self.mcp_runs())
        for _ in range(2):
            out = self.merge()
            self.assert_refused(out, "pr_unreadable", "human")
            self.assertIn("GitHub MCP failed to read the PR 3 times", out["detail"])
        self.assertEqual(len(self.mcp_runs()), runs)  # no model run for the next cycles
        self.assertEqual(self.reads_failed(), merge.MCP_READS_FAILED_MAX)
        self.assertEqual(self.mcp_runs("merge"), [])
        self.assert_no_gh()
        self.assertIn("go", self.entry())  # the GO stays: only a new one lifts the refusal

    def test_pr_unreadable_outranks_a_pause_and_ends_only_with_a_new_review_go(self):  # as merge_unverified does
        for _ in range(3):
            self.rejected_read()
        lead.set_pause(None, "test")
        self.assert_refused(self.merge(), "pr_unreadable", "human")
        lead.pause_path().unlink()
        self.new_go()  # the whole entry is rewritten
        self.assertNotIn("reads_failed", self.entry())
        self.assert_refused(self.rejected_read(), "pr_unknown", "wait")  # a read runs again, and counts from one
        self.assertEqual(self.reads_failed(), 1)

    def test_every_kind_of_rejected_read_counts(self):
        for deviation in ("extra", "other_pr", "missing", "wrong_tool", "extra_key", "error"):
            lead._merge_drop(REF, "reads_failed")  # from zero each time: the third one would stop all reads
            self.rejected_read(deviation)
            self.assertEqual(self.reads_failed(), 1, deviation)

    def test_a_read_that_went_through_resets_the_count(self):
        for _ in range(2):
            self.rejected_read()
        self.assertEqual(self.reads_failed(), 2)
        self.scenario(before=[self.world(state="closed")])  # a good read of a PR that is closed: refused for that
        self.assert_refused(self.merge(), "closed", "human")
        self.assertEqual(self.reads_failed(), 0)
        for count in (1, 2):  # the count starts over: two more rejected reads are still waits
            self.assert_refused(self.rejected_read(), "pr_unknown", "wait")
            self.assertEqual(self.reads_failed(), count)
        self.assert_refused(self.rejected_read(), "pr_unreadable", "human")

    def test_a_new_review_go_clears_the_count(self):
        for _ in range(2):
            self.rejected_read()
        self.assertEqual(self.reads_failed(), 2)
        self.new_go()  # the whole entry is rewritten
        self.assertNotIn("reads_failed", self.entry())
        self.assert_refused(self.rejected_read(), "pr_unknown", "wait")
        self.assertEqual(self.reads_failed(), 1)

    def test_a_read_cut_short_by_the_usage_limit_is_not_a_rejected_read(self):
        for _ in range(2):
            self.rejected_read()
        self.scenario(limit=["read", 0])
        self.assert_refused(self.merge(), "pr_unknown", "wait")
        self.assertIsNotNone(lead.active_pause())
        self.assertEqual(self.reads_failed(), 2)  # not 3, and no pr_unreadable
        lead.pause_path().unlink()
        self.assert_refused(self.rejected_read(), "pr_unreadable", "human")  # the third real one
        for _ in range(3):  # limited reads alone never get there
            lead._merge_drop(REF, "reads_failed")
            lead.pause_path().unlink(missing_ok=True)
            self.scenario(limit=["read", 0])
            self.assert_refused(self.merge(), "pr_unknown", "wait")
            self.assertEqual(self.reads_failed(), 0)

    def test_a_repo_that_reads_through_gh_never_gets_pr_unreadable(self):
        self.config.automerge.github_mcp = []
        self.gh_ready.return_value = True
        self.gh({"exit": 1})
        for _ in range(5):
            self.assert_refused(self.merge(), "pr_unknown", "wait")
        self.assertNotIn("reads_failed", self.entry())
        self.assertEqual(self.mcp_runs(), [])

    # --- a pause ---

    def test_an_active_pause_refuses_before_anything_is_started(self):
        self.untested()  # the repo's tests would run if the merge got that far
        lead.set_pause(None, "test")
        out = self.merge()
        self.assert_refused(out, "paused", "wait")
        self.assertIn(lead.active_pause()["until"], out["detail"])
        self.assertEqual(self.mcp_runs(), [])  # no `claude` of the MCP path
        self.assertEqual(self.carrier_runs(), [])  # nor the carrier of the tests
        self.assertEqual(self.runs_of("ran"), 0)
        self.gh_ready.assert_not_called()
        self.assert_no_gh()
        self.assertNotIn("reads_failed", self.entry())
        self.assertIn("go", self.entry())  # the GO stays

    def test_the_merge_goes_on_when_the_pause_is_over(self):
        lead.set_pause(None, "test")
        self.assert_refused(self.merge(), "paused", "wait")
        lead.pause_path().unlink()
        out = self.merge()
        self.assertEqual((out["ok"], out["outcome"]), (True, "Done"), out)

    def test_an_active_pause_refuses_a_gh_repo_too_before_any_gh_call(self):
        self.config.automerge.github_mcp = []
        self.gh_ready.return_value = True
        self.gh(self.pr())
        self.untested()
        lead.set_pause(None, "test")
        self.assert_refused(self.merge(), "paused", "wait")
        self.gh_ready.assert_not_called()
        self.assert_no_gh()
        self.assertEqual(self.carrier_runs(), [])
        self.assertEqual(self.runs_of("ran"), 0)
        self.assertEqual(self.mcp_runs(), [])

    def test_a_pause_does_not_outrank_a_merge_that_was_not_verified(self):
        target = self.tip()
        lead._merge_state(REF, failed={"reason": "merge_unverified", "main": target})
        lead.set_pause(None, "test")
        self.assert_refused(self.merge(), "merge_unverified", "human")

    def test_a_pause_does_not_outrank_a_pr_into_main_either(self):
        self.config.repos_base_branch = {}
        lead.set_pause(None, "test")
        self.assert_refused(self.merge(), "mcp_into_main", "human")

    # --- a run's own temp directory ---

    def test_every_run_has_a_temp_directory_of_its_own_that_is_gone_after_it(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_TMPDIR": "/tmp/the-leads-own"}):
            self.assertTrue(self.merge()["ok"])
        runs = self.mcp_runs()
        self.assertEqual(len(runs), 4)
        seen = set()
        for run in runs:
            tmp = Path(run["tmpdir"])
            self.assertIn("CLAUDE_CODE_TMPDIR", run["env_keys"])
            self.assertTrue(run["tmpdir_isdir"], tmp)  # it exists while the run is going
            self.assertNotEqual(str(tmp), "/tmp/the-leads-own")  # the lead's value is never passed on
            self.assertTrue(tmp.is_relative_to(Path(run["cwd"]).resolve()) or tmp.name.startswith("vt-"), tmp)
            self.assertFalse(tmp.exists(), tmp)  # removed after the run
            seen.add(tmp)
        self.assertEqual(len(seen), 4)

    def test_the_temp_directory_of_a_run_cut_by_the_limit_is_gone_too(self):
        self.scenario(limit=["read", 0])
        self.merge()
        (run,) = self.mcp_runs()
        self.assertTrue(run["tmpdir_isdir"])
        self.assertFalse(Path(run["tmpdir"]).exists())

    # --- a usage limit ---

    def test_a_usage_limit_during_the_first_read(self):
        self.scenario(limit=["read", 0])
        out = self.merge()
        self.assert_refused(out, "pr_unknown", "wait")
        self.assertIsNotNone(lead.active_pause())
        self.assertEqual(self.mcp_runs("merge"), [])
        self.assertNotIn("failed", self.entry())

    def test_a_usage_limit_during_the_ci_look(self):
        self.scenario(limit=["read", 1])
        out = self.merge()
        self.assert_refused(out, "ci_pending", "wait")
        self.assertIsNotNone(lead.active_pause())
        self.assertEqual(self.kinds(), ["read", "read"])  # the second one is the limited run: no calls, no merge

    # --- the command of a run ---

    def test_every_run_has_the_profile_of_a_confined_run_and_only_the_github_server(self):
        hostile = {"GITHUB_TOKEN": "ghp_secret_one", "GH_TOKEN": "gho_secret_two",
                   "GITHUB_PERSONAL_ACCESS_TOKEN": "github_pat_secret_three", "VENTURE_ROLE": "lead",
                   "HERDR_PANE_ID": "w1:p1", runner.SCRUB_VAR: "1", "ANTHROPIC_API_KEY": "sk-secret-four"}
        with mock.patch.dict(os.environ, hostile):
            out = self.merge()
        self.assertTrue(out["ok"], out)
        runs = self.mcp_runs()
        self.assertEqual(len(runs), 4)
        for run in runs:
            argv = run["argv"]
            self.assertEqual(argv[0], "-p")
            self.assertEqual(argv[-2:], ["--tools", ""])  # last, and no tool of Claude Code's own
            self.assertIn("--strict-mcp-config", argv)
            self.assertIn("--no-session-persistence", argv)
            self.assertEqual((flag(argv, "--permission-mode"), flag(argv, "--setting-sources")), ("dontAsk", ""))
            for absent in ("--dangerously-skip-permissions", "--allowedTools", "--allowed-tools", "--effort"):
                self.assertNotIn(absent, argv)
            config_text = flag(argv, "--mcp-config")
            servers = json.loads(config_text)["mcpServers"]
            self.assertEqual(list(servers), ["github"])
            self.assertEqual(servers["github"]["type"], "http")
            self.assertNotIn("headers", servers["github"])  # no token anywhere in what the run is given
            for secret in ("ghp_secret_one", "gho_secret_two", "github_pat_secret_three", "sk-secret-four"):
                self.assertNotIn(secret, " ".join(argv))
            self.assertTrue(Path(run["cwd"]).resolve().is_relative_to(self.config.log_dir.resolve()), run["cwd"])
            self.assertNotEqual(Path(run["cwd"]).resolve(), self.repo.resolve())
            self.assertFalse(Path(run["cwd"]).resolve().is_relative_to(self.repo.resolve()))
            self.assertEqual(run["settings"]["permissions"]["allow"], [MERGE if run["kind"] == "merge" else READ])
            self.assertTrue(run["settings"]["disableAllHooks"])
            names = set(run["env_keys"])
            for name in (*hostile, "GH_LOG", "GH_SCRIPT", "GH_ORIGIN", "VENTURE_STATE_DIR", "VENTURE_CONFIG"):
                self.assertNotIn(name, names)
            self.assertIn("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", names)

    def test_each_run_has_a_log_directory_of_its_own_with_the_prompt(self):
        self.merge()
        dirs = {Path(run["cwd"]) for run in self.mcp_runs()}
        self.assertEqual(len(dirs), 4)
        for path in dirs:
            prompt = (path / "prompt.txt").read_text()
            self.assertTrue(any(tool in prompt for tool in (READ, MERGE)))
            self.assertEqual((path / "pinned.txt").read_text().strip(), "")  # the reason of a refusal: none

    # --- other repos ---

    def test_a_repo_that_is_not_in_github_mcp_never_starts_an_mcp_run(self):
        for names in ([], ["someone/else"]):
            with self.subTest(names):
                self.config.automerge.github_mcp = names
                self.gh_ready.return_value = True
                self.gh(self.pr())
                self.assertFalse(self.config.merge_via_mcp(self.repo))
                merges = len(self.merge_calls())
                self.assert_merged(self.merge(), self.head)
                self.assertEqual(self.mcp_runs(), [])
                self.assertEqual(len(self.merge_calls()) - merges, 1)
                self.seed_go_base()  # the next subtest merges the same branch again
                self.tested()


class McpBaseBranchTest(McpMixin, BaseBranchBase):
    """The MCP path into a base branch other than main."""

    def test_the_merge_goes_into_the_base(self):
        target = self.tip()
        main = git(self.origin, "rev-parse", "main")
        out = self.merge()
        self.assertEqual((out["ok"], out["outcome"], out["head"]), (True, "Done", self.head), out)
        self.assertEqual(self.kinds(), ["read", "read", "merge", "verify"])
        self.assertEqual(git(self.origin, "rev-parse", "dev^"), target)
        self.assertEqual(git(self.origin, "rev-parse", "main"), main)
        self.assert_no_gh()

    def test_a_merge_that_landed_on_main_is_unverified(self):
        target = self.tip()
        self.scenario(after=self.world(state="closed", merged=True, base="main", sha="@merge"))
        self.assert_unverified(self.merge(), target)

    def test_a_pr_into_main_is_a_humans(self):
        self.scenario(before=[pr_texts(base="main")])
        self.assert_refused(self.merge(), "wrong_base", "human")
        self.assertEqual(self.kinds(), ["read"])

    def test_main_goes_into_the_base_before_the_read_pins_anything(self):
        self.advance_main("other", "main\n")
        main = git(self.origin, "rev-parse", "main")
        self.untested()
        out = self.merge()
        self.assertEqual((out["ok"], out["outcome"]), (True, "Done"), out)
        self.assertTrue(self.is_ancestor(main, "dev"))
        (call,) = self.mcp_runs("merge")
        self.assertEqual(call["inputs"][0]["expectedHeadSha"], self.origin_head())


if __name__ == "__main__":
    unittest.main()
