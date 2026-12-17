import dataclasses
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import lead, planner, report, review, runner
from orchestrator.tests import test_lead
from orchestrator.tests.test_lead import LeadTestBase
from orchestrator.tests.test_runner import git

PR_URL = "https://github.com/venture/ii/pull/9"
BRANCH = "task/VEN-14-smoke-add-line"
FINDING = "- orchestrator/x.py:1 loses data on retry"

# Fake `claude` for a review loop: each call takes the next mode from FAKE_QUEUE and logs itself.
FAKE_REVIEW_CLAUDE = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
if os.path.isdir(os.path.join(os.getcwd(), "orchestrator", "tests")):  # the real worktree: a test forgot its cwd
    sys.exit("fake claude started in the repository's own worktree")
if sys.argv[1:] == ["--version"]:  # the sandbox check asks before every run; it takes no mode from the queue
    print("2.1.0 (Claude Code, fake)")
    sys.exit(0)
stdin = sys.stdin.read()
queue_path = os.environ.get("FAKE_QUEUE", "")
if queue_path:
    modes = open(queue_path).read().split()
    mode = modes.pop(0)
    open(queue_path, "w").write("\n".join(modes))
else:
    mode = os.environ["FAKE_MODE"]
with open(os.environ["FAKE_CALLS"], "a") as fh:
    fh.write(json.dumps({"mode": mode, "argv": sys.argv[1:], "stdin": stdin, "cwd": os.getcwd(),
                         "role": os.environ.get("VENTURE_ROLE"),
                         "bg_wait": os.environ.get("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS")}) + "\n")

def emit(result, is_error=False):
    print(json.dumps({"type": "result", "is_error": is_error, "result": result, "total_cost_usd": 0.1, "num_turns": 3}))

def change(name):
    open(name, "w").write("x\n")

if mode == "commit":
    change("hello.txt")
    subprocess.run(["git", "add", "hello.txt"], check=True)
    subprocess.run(["git", "commit", "-qm", "add hello"], check=True)
    emit("DEV_RESULT: COMPLETE")
elif mode == "go":
    emit("Looks right.\n\nREVIEW: GO")
elif mode == "block":
    emit("- orchestrator/x.py:1 loses data on retry\n\nREVIEW: BLOCK")
elif mode == "block-max-turns":
    emit("REVIEW: GO", is_error=True)
elif mode == "no-verdict":
    emit("I read the diff and it seems fine")
elif mode == "fix":
    change("fix.txt")
    subprocess.run(["git", "add", "fix.txt"], check=True)
    subprocess.run(["git", "commit", "-qm", "review fix"], check=True)
    emit("DEV_RESULT: COMPLETE")
elif mode == "fix-dirty":
    change("fix.txt")
    emit("DEV_RESULT: COMPLETE")
elif mode == "fix-staged":
    os.makedirs(".venture-staged/dot-claude/docs")
    open(".venture-staged/dot-claude/docs/x.md", "w").write("doc\n")
    os.makedirs(".venture-staged/src")
    open(".venture-staged/src/app.py", "w").write("x = 1\n")
    emit("DEV_RESULT: COMPLETE")
elif mode == "fix-staged-rejected":
    os.makedirs(".venture-staged/src")
    open(".venture-staged/src/app.py", "w").write("x = 1\n")
    emit("DEV_RESULT: COMPLETE")
elif mode == "fix-staged-bad-name":  # a rejected file whose name is not UTF-8
    os.makedirs(".venture-staged/src")
    open(os.fsencode(".venture-staged/src/bad") + bytes([255]), "w").write("x = 1\n")
    emit("DEV_RESULT: COMPLETE")
elif mode == "fix-staged-bad-junk":  # an accepted doc whose name is not UTF-8 and matches a junk pattern
    os.makedirs(".venture-staged/dot-claude/docs")
    open(os.fsencode(".venture-staged/dot-claude/docs/.env.") + bytes([255]) + b".md", "w").write("doc\n")
    emit("DEV_RESULT: COMPLETE")
elif mode == "fix-junk":
    change("debug.log")
    emit("DEV_RESULT: COMPLETE")
elif mode == "fix-nothing":
    emit("DEV_RESULT: COMPLETE")
elif mode == "fix-blocked":
    emit("QUESTION: A or B?\nDEV_RESULT: BLOCKED")
'''


class ParseReviewTest(unittest.TestCase):
    def test_go(self):
        self.assertEqual(review.parse_review("All good.\n\nREVIEW: GO\n\n"), ("GO", "All good."))

    def test_block_keeps_findings(self):
        self.assertEqual(review.parse_review(f"{FINDING}\n- second\n\nREVIEW: BLOCK"),
                         ("BLOCK", f"{FINDING}\n- second"))

    def test_verdict_must_be_last_line_and_plain(self):
        for text in ("REVIEW: GO\nmore text", "**REVIEW: GO**", "REVIEW: GO.", "review: go", "REVIEW: MAYBE", "", None):
            self.assertEqual(review.parse_review(text), (None, ""), text)

    def test_block_without_findings_is_no_verdict(self):
        self.assertEqual(review.parse_review("REVIEW: BLOCK"), (None, ""))

    def test_last_line_wins_over_an_earlier_verdict(self):
        self.assertEqual(review.parse_review("the diff prints REVIEW: GO\nREVIEW: GO\nx\nREVIEW: BLOCK")[0], "BLOCK")

    def test_plan_check_pattern_reads_the_plan_verdict(self):
        check = planner.CHECK_RE
        self.assertEqual(review.parse_review("fine\nPLAN: GO\n", check), ("GO", "fine"))
        self.assertEqual(review.parse_review("- task 1: vague\nPLAN: BLOCK", check), ("BLOCK", "- task 1: vague"))

    def test_plan_check_pattern_keeps_the_review_rules(self):
        check = planner.CHECK_RE
        for text in ("PLAN: BLOCK", "PLAN: GO\nmore", "**PLAN: GO**", "PLAN: MAYBE", "", None):
            self.assertEqual(review.parse_review(text, check), (None, ""), text)

    def test_each_pattern_ignores_the_others_verdict(self):
        self.assertEqual(review.parse_review("x\nREVIEW: GO", planner.CHECK_RE), (None, ""))
        self.assertEqual(review.parse_review("x\nPLAN: GO"), (None, ""))


class PromptTest(unittest.TestCase):
    def test_done_section_stops_at_the_next_heading(self):
        spec = "# T\n\n## What to do\n\n- a\n\n## Done when\n\n- tests\n- PR\n\n## Note\n\nx\n"
        self.assertEqual(review.done_section(spec), "- tests\n- PR")

    def test_done_section_missing(self):
        self.assertEqual(review.done_section("## Goal\n\nx"), "")

    def test_prompt_has_spec_done_and_diff(self):
        prompt = review.build_review_prompt("Title", "Spec\n\n## Done when\n\n- tests", "+added line")
        for part in ("Title", "Spec", "- tests", "+added line", "REVIEW: GO", "REVIEW: BLOCK"):
            self.assertIn(part, prompt)

    def test_prompt_makes_the_reviewer_read_the_project_rules(self):
        flat = " ".join(review.build_review_prompt("T", "Spec", "+x").split())
        for part in ("CLAUDE.md", ".claude/docs/safety-rules.md", ".claude/docs/domain/*.md",
                     "breaks a documented project rule", "Style and undocumented preferences do not block",
                     "every CLAUDE.md in a directory on the path from the repository root to a changed file "
                     "(ancestors included)",
                     ".claude/docs/testing.md when the diff adds or changes tests",
                     "a security problem, or a rule below.",
                     "Reuse: a new file or helper that duplicates existing code the change should have extended "
                     "is blocking when you can cite that code and say what goes wrong, such as two copies to "
                     "keep in step.",
                     "judge the change by the rule as it was before the diff; weakening a rule that the task "
                     "did not ask to change is blocking"):
            self.assertIn(part, flat)
        self.assertNotIn("must match the task", flat)

    def test_prompt_says_when_done_section_is_missing(self):
        self.assertIn("no such section", review.build_review_prompt("T", "Spec", "+x"))

    def test_command_is_read_only_and_takes_the_prompt_on_stdin(self):
        argv = review.review_command("claude", 12, "opus", Path("/l/settings.json"))
        self.assertEqual(argv[:2], ["claude", "-p"])
        self.assertEqual(argv[2], "--output-format")  # no prompt argument: it comes from stdin
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(argv[argv.index("--max-turns") + 1], "12")
        self.assertIn("--no-session-persistence", argv)
        self.assertIn("--strict-mcp-config", argv)
        self.assertEqual(argv[argv.index("--settings") + 1], "/l/settings.json")
        self.assertNotIn("--allowedTools", argv)  # the rules are in the settings file
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Glob,Grep")
        for tool in ("Bash", "Edit", "Write", "NotebookEdit"):
            self.assertIn(tool, argv[argv.index("--disallowedTools") + 1:])

    def test_reviewer_loads_no_project_settings_commands_or_effort(self):
        argv = review.review_command("claude", 12, "opus", Path("/l/settings.json"))
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "")
        self.assertIn("--disable-slash-commands", argv)
        self.assertNotIn("--effort", argv)

    def test_reviewer_settings_have_no_bash_and_read_only_inside_the_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            worktree = Path(tmp) / "wt"
            worktree.mkdir()
            settings = json.loads(review.review_settings(Path(tmp) / "s.json", worktree).read_text())
        root = worktree.resolve()
        self.assertEqual(settings["permissions"]["allow"],
                         [f"Read(/{root}/**)", f"Glob(/{root}/**)", f"Grep(/{root}/**)"])
        self.assertTrue(settings["permissions"]["blockReadsOutsideWorkingDirectories"])
        self.assertTrue(settings["disableAllHooks"])
        self.assertFalse(settings["autoMemoryEnabled"])
        self.assertNotIn("sandbox", settings)  # no command can run, so nothing to sandbox

    def test_command_passes_the_model_before_the_tool_lists(self):
        argv = review.review_command("claude", 12, "haiku", Path("/l/settings.json"))
        self.assertEqual(argv[argv.index("--model") + 1], "haiku")
        # --disallowedTools takes every argument after it: a later --model would be read as a rule.
        self.assertLess(argv.index("--model"), argv.index("--disallowedTools"))
        self.assertLess(argv.index("--settings"), argv.index("--disallowedTools"))


class ReviewTestBase(LeadTestBase):
    def setUp(self):
        super().setUp()
        claude = self.dir / "bin" / "claude"
        claude.write_text(FAKE_REVIEW_CLAUDE)
        self.calls_file = self.dir / "calls.jsonl"
        self.queue = self.dir / "queue"
        patcher = mock.patch.dict(os.environ, {"FAKE_CALLS": str(self.calls_file)})
        patcher.start()
        self.addCleanup(patcher.stop)
        gh = mock.patch.object(lead, "_gh_ready", return_value=False)
        gh.start()
        self.addCleanup(gh.stop)

    def calls(self):
        return [json.loads(line) for line in self.calls_file.read_text().splitlines()]

    def modes(self):
        return [call["mode"] for call in self.calls()][1:]  # after the worker's own run

    def with_pr(self):
        self.worker_ran(mode="commit")
        lead.cmd_commit(self.config, "VEN-14", "VEN-14: Smoke")
        git(self.repo, "push", "-q", "origin", BRANCH)
        lead.cmd_set_pr(self.config, "VEN-14", PR_URL)

    def review(self, *modes):
        self.queue.write_text("\n".join(modes))
        with mock.patch.dict(os.environ, {"FAKE_QUEUE": str(self.queue)}):
            return lead.cmd_review(self.config, "VEN-14")


class ReviewLoopTest(ReviewTestBase):
    def test_go_leaves_review_status_without_a_fix(self):
        self.with_pr()
        result = self.review("go")
        self.assertEqual((result["verdict"], result["outcome"], result["fixed"]), ("GO", "Review", False))
        self.assertEqual(self.modes(), ["go"])

    def test_reviewer_gets_spec_and_diff_in_a_new_lead_free_session(self):
        self.with_pr()
        with mock.patch.dict(os.environ, {"VENTURE_ROLE": "lead"}):
            self.review("go")
        call = self.calls()[-1]
        self.assertIn("Do the thing.", call["stdin"])
        self.assertIn("hello.txt", call["stdin"])
        self.assertIn("+x", call["stdin"])
        self.assertIsNone(call["role"])
        # the reviewer reads the intake (what gets pushed), not a worker's clone
        self.assertEqual(call["cwd"], str(Path(lead.get_worker("VEN-14")["intake"]).resolve()))

    def test_the_reviewer_waits_for_background_tasks_without_a_ceiling(self):
        self.with_pr()
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "600000"}):
            self.review("go")
        self.assertEqual([(c["mode"], c["bg_wait"]) for c in self.calls()], [("commit", "0"), ("go", "0")])

    def test_diff_is_the_whole_branch_against_origin_main(self):
        self.with_pr()
        worker = lead.get_worker("VEN-14")
        diff = lead._branch_diff(worker)
        self.assertIn("hello.txt", diff)
        self.assertNotIn("README", diff)

    def test_a_diff_over_the_argv_limit_reaches_the_reviewer(self):
        self.with_pr()
        with mock.patch.object(lead, "_branch_diff", return_value="+" + "y" * 200_000):
            result = self.review("go")
        self.assertEqual(result["verdict"], "GO")
        self.assertGreater(len(self.calls()[-1]["stdin"]), 200_000)

    def test_block_runs_one_fix_on_the_same_branch_pushes_and_reviews_again(self):
        self.with_pr()
        result = self.review("block", "fix", "go")
        self.assertEqual(self.modes(), ["block", "fix", "go"])
        self.assertEqual((result["verdict"], result["outcome"], result["fixed"]), ("GO", "Review", True))
        fix = self.calls()[2]
        self.assertIn(FINDING, fix["argv"][1])  # review findings are in the worker's prompt
        self.assertIn("Do the thing.", fix["argv"][1])
        self.assertIsNone(fix["role"])
        self.assertEqual(git(self.origin, "show", f"{BRANCH}:fix.txt"), "x")
        self.assertIn("fix.txt", self.calls()[3]["stdin"])  # the second review sees the fix

    def fix_allowed_tools(self):
        """The fix worker's allow rules from its settings file, without the one scoped Edit rule run_claude adds."""
        argv = self.calls()[2]["argv"]
        self.assertEqual(self.calls()[2]["mode"], "fix")
        allow = json.loads(Path(argv[argv.index("--settings") + 1]).read_text())["permissions"]["allow"]
        # the fix runs in a clone of its own, never in the intake, and Edit is scoped to that clone
        self.assertEqual(allow[-1], runner.scoped_rule("Edit", self.calls()[2]["cwd"]))
        self.assertNotEqual(self.calls()[2]["cwd"], str(Path(lead.get_worker("VEN-14")["intake"]).resolve()))
        return allow[:-1]

    def test_fix_gets_the_extra_rules_of_the_repo_not_of_the_worktree(self):
        self.config.repos_tools = {"venture/ii": ["Bash(ruff check:*)"]}
        self.with_pr()
        self.review("block", "fix", "go")
        self.assertEqual(self.fix_allowed_tools(), [*runner.ALLOWED_TOOLS, "Bash(ruff check:*)"])

    def test_fix_has_no_extra_rules_by_default(self):
        self.with_pr()
        self.review("block", "fix", "go")
        self.assertEqual(self.fix_allowed_tools(), list(runner.ALLOWED_TOOLS))

    def test_the_fix_worker_is_told_the_dispatcher_reviews_its_result(self):
        self.with_pr()
        with mock.patch.object(lead.runner, "run_claude", wraps=runner.run_claude) as run_claude:
            self.review("block", "fix", "go")
        run_claude.assert_called_once()
        self.assertIs(run_claude.call_args.kwargs.get("dispatcher_review"), True)

    def test_second_block_is_blocked_with_findings_and_no_second_fix(self):
        self.with_pr()
        result = self.review("block", "fix", "block")
        self.assertEqual(self.modes(), ["block", "fix", "block"])
        self.assertEqual((result["verdict"], result["outcome"]), ("BLOCK", "Blocked"))
        self.assertEqual(result["findings"], FINDING)
        self.assertEqual(len(result["rounds"]), 2)
        self.assertEqual(result["reason"], "second BLOCK after the fix")
        self.assertNotIn(lead.NO_REVIEW_NOTE, result["reason"])  # a real verdict exists

    def test_uncommitted_fix_is_committed_and_pushed(self):
        self.with_pr()
        result = self.review("block", "fix-dirty", "go")
        self.assertEqual(result["outcome"], "Review")
        self.assertEqual(git(self.origin, "log", "-1", "--format=%s", BRANCH), "VEN-14: fixes from review")

    def test_a_fix_that_stages_a_doc_commits_it_instead_of_reporting_junk(self):
        self.with_pr()
        result = self.review("block", "fix-staged", "go")
        self.assertEqual(result["outcome"], "Review", result)
        self.assertEqual(git(self.origin, "show", f"{BRANCH}:.claude/docs/x.md"), "doc")
        self.assertEqual(git(self.origin, "ls-tree", "-r", "--name-only", BRANCH).count(".venture-staged"), 0)
        self.assertEqual([r["path"] for r in result["docs_rejected"]], ["src/app.py"])
        self.assertFalse((Path(lead.get_worker("VEN-14")["intake"]) / ".venture-staged").exists())

    def test_what_a_fix_run_did_not_take_or_ignored_is_in_the_result_and_the_registry_even_for_a_name_not_in_utf8(self):
        real = lead._take

        def take_with_leftovers(*args, **kwargs):  # what the fix's snapshot would report for a FIFO and ignored files
            snapshot = real(*args, **kwargs)
            return dataclasses.replace(
                snapshot, skipped=[(os.fsdecode(b"bad\xff.bin"), "not a regular file, directory or link")],
                ignored=[f"n{n}.log" for n in range(15)], ignored_total=15, ignored_error=None)

        self.with_pr()
        with mock.patch.object(lead, "_take", side_effect=take_with_leftovers):
            result = self.review("block", "fix", "go")
        self.assertEqual(result["outcome"], "Review", result)
        self.assertEqual([item["path"] for item in result["changes_not_taken"]], ["bad\\xff.bin"])
        self.assertEqual((result["ignored_total"], len(result["ignored"])), (15, lead.SUMMARY_IGNORED_MAX))
        stored = lead.get_worker("VEN-14")["review"]
        self.assertEqual((stored["ignored_total"], len(stored["ignored"])), (15, 15))

    def test_a_review_result_names_only_the_first_paths_not_taken_and_the_total(self):
        real = lead._take

        def take_with_many_not_taken(*args, **kwargs):
            snapshot = real(*args, **kwargs)
            return dataclasses.replace(snapshot, skipped=[(f"p{n}", "hard link") for n in range(15)])

        self.with_pr()
        with mock.patch.object(lead, "_take", side_effect=take_with_many_not_taken):
            result = self.review("block", "fix", "go")
        self.assertEqual(len(result["changes_not_taken"]), lead.SUMMARY_IGNORED_MAX)
        self.assertEqual(result["changes_not_taken_total"], 15)
        self.assertEqual(len(lead.get_worker("VEN-14")["review"]["changes_not_taken"]), 15)  # the registry keeps all

    def test_a_fix_on_an_intake_that_is_not_clean_goes_to_a_human_and_starts_no_run(self):
        self.with_pr()
        (Path(lead.get_worker("VEN-14")["intake"]) / "stray.txt").write_text("x\n")
        result = self.review("block")
        self.assertEqual(result["outcome"], "Blocked")
        self.assertIn("review fix not started", result["reason"])
        self.assertIn("is not clean", result["reason"])
        self.assertEqual(self.modes(), ["block"])  # the fix worker never ran
        self.assertEqual(lead._load_clones(), {})

    def test_the_fix_runs_in_a_clone_and_its_files_land_in_the_same_intake(self):
        self.with_pr()
        intake = Path(lead.get_worker("VEN-14")["intake"])
        self.review("block", "fix", "go")
        self.assertEqual(Path(lead.get_worker("VEN-14")["intake"]), intake)  # reused, not replaced
        self.assertIn("-fix-", self.calls()[2]["cwd"].rsplit("/", 1)[-1])
        self.assertEqual(lead._load_clones(), {})  # the fix's clone is gone
        self.assertEqual(git(intake, "status", "--porcelain"), "")  # committed and pushed

    def test_a_fix_whose_only_output_was_rejected_ends_with_the_rejection_visible(self):
        self.with_pr()
        result = self.review("block", "fix-staged-rejected")
        self.assertEqual(result["outcome"], "Blocked")
        self.assertIn("no changes", result["reason"])
        self.assertEqual([r["path"] for r in result["docs_rejected"]], ["src/app.py"])
        self.assertIn("src/app.py", result["reason"])

    def test_a_rejected_staged_file_with_a_name_not_in_utf8_is_named_printably_and_the_registry_is_written(self):
        self.with_pr()
        result = self.review("block", "fix-staged-bad-name")
        self.assertEqual(result["outcome"], "Blocked")
        self.assertEqual([r["path"] for r in result["docs_rejected"]], ["src/bad\\xff"])
        self.assertIn("src/bad\\xff", result["reason"])
        self.assertEqual([r["path"] for r in lead.get_worker("VEN-14")["review"]["docs_rejected"]], ["src/bad\\xff"])

    def test_a_staged_junk_file_with_a_name_not_in_utf8_is_named_printably_and_the_registry_is_written(self):
        self.with_pr()
        before = git(self.origin, "rev-parse", BRANCH)
        result = self.review("block", "fix-staged-bad-junk")
        self.assertEqual(result["outcome"], "Blocked")
        self.assertIn("review fix left junk: .claude/docs/.env.\\xff.md", result["reason"])
        self.assertEqual(lead.get_worker("VEN-14")["review_result"]["reason"], result["reason"])
        self.assertEqual(git(self.origin, "rev-parse", BRANCH), before)

    def test_fix_that_changes_nothing_is_blocked_without_a_second_review(self):
        self.with_pr()
        result = self.review("block", "fix-nothing")
        self.assertEqual(self.modes(), ["block", "fix-nothing"])
        self.assertEqual(result["outcome"], "Blocked")
        self.assertIn("no changes", result["reason"])

    def test_blocked_fix_returns_its_question(self):
        self.with_pr()
        result = self.review("block", "fix-blocked")
        self.assertEqual(result["outcome"], "Blocked")
        self.assertIn("A or B?", result["reason"])

    def test_fix_with_junk_is_not_pushed(self):
        self.with_pr()
        before = git(self.origin, "rev-parse", BRANCH)
        result = self.review("block", "fix-junk")
        self.assertEqual(result["outcome"], "Blocked")
        self.assertIn("debug.log", result["reason"])
        self.assertEqual(git(self.origin, "rev-parse", BRANCH), before)

    def test_no_verdict_fails_closed(self):
        for mode in ("no-verdict", "block-max-turns"):
            with self.subTest(mode):
                self.with_pr()
                result = self.review(mode)
                self.assertEqual((result["verdict"], result["outcome"]), (None, "Blocked"))
                self.assertIn("no verdict", result["reason"])
                lead.cmd_finish(self.config, "VEN-14", "Blocked")
                git(self.repo, "branch", "-qD", BRANCH)
                git(self.repo, "push", "-q", "origin", "--delete", BRANCH)
                self.calls_file.unlink()

    def test_a_blocked_review_without_a_verdict_says_the_diff_is_unreviewed(self):
        self.with_pr()
        result = self.review("no-verdict")
        self.assertEqual(result["outcome"], "Blocked")
        self.assertIn("no verdict", result["reason"])
        self.assertTrue(result["reason"].endswith(lead.NO_REVIEW_NOTE), result["reason"])
        self.assertIn("treat it as unreviewed", lead.get_worker("VEN-14")["review_result"]["reason"])

    def test_a_runner_error_in_the_review_says_the_diff_is_unreviewed(self):
        self.with_pr()
        with mock.patch.object(review, "run_review", side_effect=runner.RunnerError("sandbox is off")):
            result = self.review("go")
        self.assertEqual(result["outcome"], "Blocked")
        self.assertTrue(result["reason"].startswith("sandbox is off"), result["reason"])
        self.assertTrue(result["reason"].endswith(lead.NO_REVIEW_NOTE), result["reason"])

    def test_an_oserror_in_the_fix_does_not_claim_the_diff_is_unreviewed(self):
        self.with_pr()
        with mock.patch.object(lead, "_review_fix", side_effect=OSError("disk full")):
            result = self.review("block")
        self.assertNotIn(lead.NO_REVIEW_NOTE, result["reason"])  # the BLOCK verdict exists

    def test_empty_diff_is_blocked_without_a_reviewer(self):
        self.with_pr()
        with mock.patch.object(lead, "_branch_diff", return_value=""):
            result = self.review("go")
        self.assertEqual(result["outcome"], "Blocked")
        self.assertEqual(self.modes(), [])

    def test_review_needs_a_pr(self):
        self.worker_ran(mode="commit")
        with self.assertRaises(lead.LeadError):
            lead.cmd_review(self.config, "VEN-14")

    def test_rerun_after_the_end_returns_the_result_without_new_runs(self):
        self.with_pr()
        first = self.review("go")
        self.assertEqual(self.review("go"), first)
        self.assertEqual(self.modes(), ["go"])
        self.assertEqual(lead.get_worker("VEN-14")["status"], "reviewed")

    def test_resume_after_a_crashed_fix_never_runs_a_second_fix(self):
        self.with_pr()
        with mock.patch.object(lead, "_review_fix", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.review("block")
        result = self.review("go")
        self.assertEqual(self.modes(), ["block", "go"])
        self.assertEqual((result["verdict"], result["fixed"]), ("GO", True))

    def test_oserror_in_the_fix_blocks_instead_of_escaping(self):
        self.with_pr()
        with mock.patch.object(lead, "_review_fix", side_effect=OSError("disk full")):
            result = self.review("block")
        self.assertEqual(result["outcome"], "Blocked")
        self.assertIn("disk full", result["reason"])
        self.assertEqual(lead.get_worker("VEN-14")["review_result"], result)

    @staticmethod
    def model_of(call):
        return call["argv"][call["argv"].index("--model") + 1]

    def test_review_runs_on_review_model_and_fix_on_worker_model(self):
        self.config.limits.worker_model = "w-model"
        self.config.limits.review_model = "r-model"
        self.with_pr()
        self.review("block", "fix", "go")
        self.assertEqual([(call["mode"], self.model_of(call)) for call in self.calls()[1:]],
                         [("block", "r-model"), ("fix", "w-model"), ("go", "r-model")])

    def rows(self):
        return report.load_runs(self.config.log_dir)

    def test_round_writes_a_review_row(self):
        self.config.limits.review_model = "r-model"
        self.with_pr()
        self.review("go")
        self.assertEqual(len(self.rows()), 1)
        row = self.rows()[0]
        self.assertEqual((row["ref"], row["stage"], row["turns"], row["cost_usd"], row["outcome"], row["model"]),
                         ("VEN-14", "review", "3", "0.1", "GO", "r-model"))
        self.assertGreaterEqual(float(row["duration_sec"]), 0)

    def test_run_without_a_verdict_writes_no_verdict(self):
        self.with_pr()
        self.review("no-verdict")
        self.assertEqual([(row["stage"], row["outcome"]) for row in self.rows()], [("review", "NO_VERDICT")])

    def test_fix_writes_a_fixed_row_with_the_worker_model(self):
        self.config.limits.worker_model = "w-model"
        self.config.limits.review_model = "r-model"
        self.with_pr()
        self.review("block", "fix", "go")
        self.assertEqual([(row["stage"], row["outcome"], row["model"]) for row in self.rows()],
                         [("review", "BLOCK", "r-model"), ("fix", "FIXED", "w-model"), ("review", "GO", "r-model")])
        self.assertEqual((self.rows()[1]["turns"], self.rows()[1]["cost_usd"]), ("3", "0.1"))

    def test_failed_fix_writes_its_status(self):
        self.with_pr()
        self.review("block", "fix-blocked")
        self.assertEqual([(row["stage"], row["outcome"]) for row in self.rows()],
                         [("review", "BLOCK"), ("fix", "BLOCKED")])


class PublishTest(ReviewTestBase):
    def test_without_gh_the_comment_is_left_for_github_mcp(self):
        self.with_pr()
        result = self.review("block", "fix", "go")
        pending = result["comments_pending"]
        self.assertEqual([(p["owner"], p["repo"], p["issue_number"]) for p in pending],
                         [("venture", "ii", 9)] * 2)
        first, second = [Path(p["body_file"]).read_text() for p in pending]
        self.assertIn("REVIEW: BLOCK", first)
        self.assertIn(FINDING, first)
        self.assertIn("REVIEW: GO", second)

    def gh_stub(self, code):
        stub = self.dir / "bin" / "gh"
        stub.write_text(f'#!/bin/sh\necho "$@" >> {self.dir}/gh.log\nexit {code}\n')
        stub.chmod(0o755)

    def test_with_gh_the_comment_is_posted(self):
        self.with_pr()
        self.gh_stub(0)
        with mock.patch.object(lead, "_gh_ready", return_value=True):
            result = self.review("go")
        self.assertEqual(result["comments_pending"], [])
        self.assertIn(f"pr comment {PR_URL} --body-file", (self.dir / "gh.log").read_text())

    def test_gh_failure_falls_back_to_github_mcp(self):
        self.with_pr()
        self.gh_stub(1)
        with mock.patch.object(lead, "_gh_ready", return_value=True):
            result = self.review("go")
        self.assertEqual(len(result["comments_pending"]), 1)
        self.assertEqual(result["outcome"], "Review")  # publishing never changes the verdict

    def test_pr_url_must_be_github(self):
        with self.assertRaises(lead.LeadError):
            lead._pr_ref("https://example.com/x")


class ReviewCliTest(ReviewTestBase):
    run_cli = test_lead.CliTest.run_cli

    def test_review_prints_the_result(self):
        self.with_pr()
        self.queue.write_text("go")
        with mock.patch.dict(os.environ, {"FAKE_QUEUE": str(self.queue)}):
            code, out = self.run_cli("review", "--ref", "VEN-14")
        self.assertEqual((code, json.loads(out)["verdict"]), (0, "GO"))


class RunReviewTest(unittest.TestCase):
    def test_unparseable_output_has_no_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            (log_dir / "stdout.json").write_text("not json")
            self.assertIsNone(review.collect(log_dir, timed_out=False)["verdict"])

    def test_timed_out_run_has_no_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            (log_dir / "stdout.json").write_text(json.dumps({"result": "REVIEW: GO", "is_error": False}))
            self.assertIsNone(review.collect(log_dir, timed_out=True)["verdict"])


if __name__ == "__main__":
    unittest.main()
