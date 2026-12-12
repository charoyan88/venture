import csv
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from orchestrator import board, board_schema, lead, planner, runner
from orchestrator.board import BoardError, Comment, Epic, Task
from orchestrator.config import Config
from orchestrator.tests.test_planner import PlannerBase, plan_text, task as plan_task
from orchestrator.tests.test_runner import GIT_ENV, git

REPO = "venture/ii"
OTHER = "other/repo"
PR = "https://github.com/venture/ii/pull/7"
SECRET = "ghp_abcdefghijklmnop1234"
ROOT = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 11, 1, 10, 0, 0, tzinfo=timezone.utc)


def at(minutes: int) -> str:
    return (T0 + timedelta(minutes=minutes)).isoformat(timespec="seconds")


def mk_task(number, title=None, status="Ready", executor="Claude Code", priority="P1", repo=REPO, zone=(),
            depends=(), pr="", author="human", minutes=None, body="", comments=()):
    return Task(f"VEN-{number}", title or f"Task {number}", status, executor, priority, repo, list(zone),
                [f"VEN-{d}" if isinstance(d, int) else d for d in depends], pr, author,
                at(number if minutes is None else minutes), body, list(comments))


def mk_epic(number, kind="goal", title=None, status="Ready", repo=REPO, priority="P1", phase="", author="human",
            minutes=None, body="", comments=(), tasks=()):
    return Epic(f"VEN-{number}", kind, title or f"Epic {number}", status, repo, priority, phase, author,
                at(number if minutes is None else minutes), body, list(comments), list(tasks))


def make_board(epics, zones=("api", "db"), next_id=100):
    return board.create_board({"version": 1, "next_id": next_id, "zones": list(zones)}, list(epics),
                              "test board", "import")


def sample_epic():
    """The epic of the format section's example."""
    return Epic("VEN-60", "goal", "App: user onboarding", "In progress", "venture/app", "P1", "MVP",
                "human", "2026-11-11T10:00:00+00:00", "The user must …",
                [Comment("2026-11-11T10:20:00+00:00", "planner", "The planner created tasks: VEN-61")],
                [Task("VEN-61", "User model", "Ready", "Claude Code", "P1", "venture/app", ["api", "db"],
                      [], "", "planner", "2026-11-11T10:19:00+00:00", "## What to do\n…\n## Done when\n…",
                      [Comment("2026-11-11T12:00:00+00:00", "lead", "review GO")])])


SAMPLE_TEXT = """<!-- venture:epic v1 -->
# VEN-60 · App: user onboarding

- kind: goal
- status: In progress
- repo: venture/app
- priority: P1
- phase: MVP
- author: human
- created: 2026-11-11T10:00:00+00:00

<!-- venture:body -->
The user must …

<!-- venture:comment -->
**2026-11-11T10:20:00+00:00 · planner**
The planner created tasks: VEN-61

<!-- venture:task -->
## VEN-61 · User model

- status: Ready
- executor: Claude Code
- priority: P1
- repo: venture/app
- zone: api, db
- depends-on:
- pr:
- author: planner
- created: 2026-11-11T10:19:00+00:00

<!-- venture:body -->
## What to do
…
## Done when
…

<!-- venture:comment -->
**2026-11-11T12:00:00+00:00 · lead**
review GO
"""


class BoardTestBase(unittest.TestCase):
    """A temp state dir (VENTURE_STATE_DIR and HOME), the git identity of the suite and no VENTURE_ROLE."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.state = self.dir / "state"
        patcher = mock.patch.dict(os.environ, {**GIT_ENV, "VENTURE_STATE_DIR": str(self.state), "HOME": str(self.dir)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("VENTURE_ROLE", "VENTURE_INSTANCE", "VENTURE_CONFIG", "VENTURE_SHARED_DIR"):
            os.environ.pop(name, None)
        self.config = Config()

    def as_lead(self):
        return mock.patch.dict(os.environ, {"VENTURE_ROLE": "lead"})

    def log(self):
        """Commit subjects of the board, newest first."""
        return git(board.board_dir(), "log", "--format=%s").splitlines()

    def file(self, text, name="body.md"):
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def epics(self):
        with board._read() as (_meta, epics):
            return epics

    def meta(self):
        with board._read() as (meta, _epics):
            return meta

    def find(self, ref):
        for epic in self.epics():
            if epic.ref == ref:
                return epic
            for item in epic.tasks:
                if item.ref == ref:
                    return item
        raise KeyError(ref)

    def runs(self):
        path = self.state / "runs.csv"
        return list(csv.DictReader(path.read_text().splitlines())) if path.exists() else []

    def put(self, name, text):
        (board.board_dir() / name).write_text(text, encoding="utf-8")

    def standard(self):
        """A goal VEN-1 (In progress) with a Ready task VEN-2, a Backlog task VEN-3 and a Review task VEN-4."""
        make_board([mk_epic(1, status="In progress", body="Goal text", tasks=[
            mk_task(2, body="Task text"), mk_task(3, status="Backlog"), mk_task(4, status="Review", pr=PR)])])


# --- Format -------------------------------------------------------------------------------------------------------

class FormatTest(unittest.TestCase):
    def test_the_example_of_the_format_section_is_what_render_writes_and_parse_reads(self):
        self.assertEqual(board.render(sample_epic()), SAMPLE_TEXT)
        self.assertEqual(board.parse(SAMPLE_TEXT, "VEN-60-app.md"), sample_epic())

    def test_round_trip_of_the_three_kinds_with_tasks_and_comments(self):
        for kind, repo in (("goal", REPO), ("finding", REPO), ("feature", "")):
            with self.subTest(kind):
                epic = Epic("VEN-5", kind, "Heading", "Backlog", repo, "P2", "Phase", "lead", at(5), "text",
                            [Comment(at(6), "human", "one\ntwo")],
                            [mk_task(6, comments=[Comment(at(7), "lead", "x"), Comment(at(8), "import", "y")]),
                             mk_task(7, executor="Human", zone=["api"], depends=[6], pr=PR)])
                self.assertEqual(board.parse(board.render(epic), "VEN-5-x.md"), epic)

    def test_the_orchestrator_executor_is_read_and_written(self):
        epic = mk_epic(5, tasks=[mk_task(6, executor="Orchestrator", status="Review", pr=PR)])
        text = board.render(epic)
        self.assertIn("- executor: Orchestrator\n", text)
        self.assertEqual(board.parse(text, "VEN-5-x.md"), epic)

    def test_awkward_text_survives(self):
        bodies = ["# h1\n## h2\n---\n```\ncode\n```", "a\n\nb\n\n\nc", "\nleading blank line", "    indented\n\ttab",
                  "· dot · and · dots", "**bold · author**", "- key: value", "<!-- other comment -->",
                  "<!-- venture:body --> not a whole line", "x" * 5000, ""]
        for body in bodies:
            with self.subTest(body[:20]):
                epic = mk_epic(1, title="a · b · c", body=body, comments=[Comment(at(2), "human", body or "x")],
                               tasks=[mk_task(2, title="· lead dot", body=body)])
                self.assertEqual(board.parse(board.render(epic), "VEN-1-x.md"), epic)

    def test_empty_optional_fields_are_written_as_key_colon(self):
        text = board.render(mk_epic(1, priority="", phase="", tasks=[mk_task(2, priority="")]))
        self.assertIn("\n- priority:\n", text)
        self.assertIn("\n- phase:\n", text)
        self.assertIn("\n- zone:\n- depends-on:\n- pr:\n", text)
        parsed = board.parse(text, "VEN-1-epic-1.md")
        self.assertEqual((parsed.priority, parsed.phase, parsed.tasks[0].zone, parsed.tasks[0].pr), ("", "", [], ""))

    def test_crlf_is_normalized_and_trailing_empty_lines_are_dropped(self):
        epic = mk_epic(1, body="a\r\nb\r\n\r\n\n", comments=[Comment(at(2), "human", "c\r\nd\n\n")])
        parsed = board.parse(board.render(epic), "VEN-1-x.md")
        self.assertEqual((parsed.body, parsed.comments[0].text), ("a\nb", "c\nd"))

    def test_surrounding_whitespace_of_a_one_line_value_is_dropped(self):
        parsed = board.parse(board.render(mk_epic(1, title="  padded  ", phase=" p ")), "VEN-1-x.md")
        self.assertEqual((parsed.title, parsed.phase), ("padded", "p"))

    def test_the_file_ends_with_exactly_one_newline(self):
        for epic in (mk_epic(1), mk_epic(1, body="x\n\n\n", comments=[Comment(at(1), "human", "y\n\n")])):
            text = board.render(epic)
            self.assertTrue(text.endswith("\n") and not text.endswith("\n\n"), repr(text[-20:]))

    def test_the_separator_constant_has_the_nine_characters(self):
        self.assertEqual(sorted(board.SEPARATORS), sorted("\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"))
        self.assertEqual(len(board.SEPARATORS), 9)
        source = (ROOT / "orchestrator" / "board.py").read_text(encoding="utf-8")
        self.assertFalse(any(ch in source for ch in "\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"))  # none written raw


class ParseErrorTest(unittest.TestCase):
    NAME = "VEN-60-x.md"

    def broken(self, text, name=None):
        with self.assertRaises(BoardError) as ctx:
            board.parse(text, name or self.NAME)
        return str(ctx.exception)

    def mutated(self, old, new, nth=0):
        """(message, line number of the changed line) after replacing the nth line equal to `old` by `new`."""
        lines = SAMPLE_TEXT.split("\n")
        index = [i for i, line in enumerate(lines) if line == old][nth]
        lines[index:index + 1] = [] if new is None else new.split("\n")
        return self.broken("\n".join(lines)), index + 1

    def test_a_bad_value_names_the_line_and_the_field(self):
        cases = [("- kind: goal", "- kind: epic", 0, "kind"), ("- status: In progress", "- status: Doing", 0, "status"),
                 ("- repo: venture/app", "- repo: app", 0, "repo"),
                 ("- priority: P1", "- priority: P9", 0, "priority"), ("- author: human", "- author: bot", 0, "author"),
                 ("- created: 2026-11-11T10:00:00+00:00", "- created: yesterday", 0, "created"),
                 ("- created: 2026-11-11T10:00:00+00:00", "- created: 2026-13-45T10:00:00+00:00", 0, "created"),
                 ("- created: 2026-11-11T10:00:00", "- created: 2026-11-11T10:00:00", 0, None),
                 ("- executor: Claude Code", "- executor: Bob", 0, "executor"),
                 ("- status: Ready", "- status: ready", 0, "status"),
                 ("- zone: api, db", "- zone: api,db", 0, "zone"), ("- zone: api, db", "- zone: api, api", 0, "zone"),
                 ("- depends-on:", "- depends-on: 61", 0, "depends-on"),
                 ("- depends-on:", "- depends-on: VEN-61", 0, "itself"),
                 ("- pr:", "- pr: http://github.com/a/b/pull/1", 0, "pull request"),
                 ("- pr:", "- pr: https://github.com/a/b/pull/0", 0, "pull request"),
                 ("- phase: MVP", "- phase: MVP ", 0, "whitespace")]
        for old, new, nth, word in cases:
            if word is None or old not in SAMPLE_TEXT.split("\n"):
                continue
            with self.subTest(new):
                message, line = self.mutated(old, new, nth)
                self.assertIn(f"{self.NAME}:{line}:", message)
                self.assertIn(word, message)

    def test_a_key_that_is_unknown_missing_duplicated_or_out_of_order(self):
        cases = {"unknown": ("- phase: MVP", "- fase: MVP"), "missing": ("- phase: MVP", None),
                 "duplicated": ("- phase: MVP", "- repo: venture/app"),
                 "out of order": ("- repo: venture/app", "- priority: P1\n- repo: venture/app")}
        for label, (old, new) in cases.items():
            with self.subTest(label):
                message, line = self.mutated(old, new)
                self.assertIn(f"{self.NAME}:", message)
                self.assertRegex(message, r"expected the field `- \w[\w-]*:` here")
        message, line = self.mutated("- phase: MVP", "- fase: MVP")
        self.assertIn(f"{self.NAME}:{line}:", message)
        self.assertIn("- phase", message)

    def test_an_empty_value_with_a_trailing_space_is_not_what_render_writes(self):
        message, line = self.mutated("- depends-on:", "- depends-on: ")
        self.assertIn(f"{self.NAME}:{line}:", message)

    def test_a_task_field_out_of_order(self):
        message, line = self.mutated("- executor: Claude Code", "- priority: P1\n- executor: Claude Code")
        self.assertIn(f"{self.NAME}:{line}:", message)

    def test_missing_or_extra_markers(self):
        message, line = self.mutated("<!-- venture:epic v1 -->", None)
        self.assertIn(f"{self.NAME}:1:", message)
        message, line = self.mutated("<!-- venture:task -->", "<!-- venture:epic v1 -->")
        self.assertIn(f"{self.NAME}:{line}:", message)
        self.assertIn("second epic marker", message)
        message, line = self.mutated("<!-- venture:body -->", None)  # the epic's body marker: a comment follows the fields
        self.assertIn("body marker is missing", message)
        message, line = self.mutated("<!-- venture:body -->", "<!-- venture:body -->\n\n<!-- venture:body -->")
        self.assertIn("body marker must follow a heading", message)
        message, line = self.mutated("<!-- venture:comment -->", "<!-- venture:task -->")
        self.assertIn(self.NAME, message)
        text = SAMPLE_TEXT.replace("<!-- venture:body -->\n## What", "<!-- venture:comment -->\n**x**\n## What")
        self.assertIn(self.NAME, self.broken(text))

    def test_a_task_with_no_body_marker_at_the_end(self):
        text = SAMPLE_TEXT.split("<!-- venture:body -->\n## What")[0]
        self.assertIn("body marker is missing", self.broken(text))

    def test_the_text_must_start_with_the_epic_marker(self):
        self.assertIn(f"{self.NAME}:1:", self.broken("hello\n" + SAMPLE_TEXT))
        self.assertIn(f"{self.NAME}:1:", self.broken(""))

    def test_a_bom_and_a_missing_final_newline(self):
        self.assertIn(f"{self.NAME}:1:", self.broken("\ufeff" + SAMPLE_TEXT))
        message = self.broken(SAMPLE_TEXT.rstrip("\n"))
        self.assertIn(f"{self.NAME}:{len(SAMPLE_TEXT.splitlines())}:", message)
        self.assertIn("newline", message)

    def test_the_heading_ref_must_be_the_file_names_ref(self):
        message = self.broken(SAMPLE_TEXT, "VEN-61-x.md")
        self.assertIn("VEN-61-x.md:2:", message)
        self.assertIn("does not match", message)
        self.assertIn("notes.md:2:", self.broken(SAMPLE_TEXT, "notes.md"))

    def test_the_heading_shape(self):
        message, line = self.mutated("# VEN-60 · App: user onboarding", "# VEN-60 App")
        self.assertIn(f"{self.NAME}:{line}:", message)
        message, line = self.mutated("## VEN-61 · User model", "## VEN-61 ·  User model")
        self.assertIn(f"{self.NAME}:{line}:", message)
        message, line = self.mutated("## VEN-61 · User model", "## VEN-0 · User model")
        self.assertIn(f"{self.NAME}:{line}:", message)
        message, line = self.mutated("## VEN-61 · User model", "# VEN-61 · User model")
        self.assertIn(f"{self.NAME}:{line}:", message)

    def test_a_line_after_the_fields_that_is_not_the_one_empty_line(self):
        message, line = self.mutated("- created: 2026-11-11T10:00:00+00:00",
                                     "- created: 2026-11-11T10:00:00+00:00\nstray")
        self.assertIn(f"{self.NAME}:{line + 1}:", message)

    def test_comment_problems(self):
        message, line = self.mutated("**2026-11-11T10:20:00+00:00 · planner**", "no header")
        self.assertIn(f"{self.NAME}:{line}:", message)
        message, line = self.mutated("**2026-11-11T10:20:00+00:00 · planner**", "**2026-11-11T10:20:00+00:00 · bot**")
        self.assertIn(f"{self.NAME}:{line}:", message)
        message, line = self.mutated("The planner created tasks: VEN-61", None)
        self.assertIn(f"{self.NAME}:{line - 1}:", message)
        self.assertIn("empty", message)

    def test_nul_and_separators_in_the_file_name_their_line(self):
        for ch in ("\0", *board.SEPARATORS):
            with self.subTest(repr(ch)):
                message = self.broken(SAMPLE_TEXT.replace("The user must", f"The user{ch}must"))
                self.assertIn(f"{self.NAME}:13:", message)

    def test_a_secret_in_a_hand_edited_body_does_not_stop_the_board(self):
        text = SAMPLE_TEXT.replace("The user must …", f"token {SECRET}")
        self.assertIn(SECRET, board.parse(text, self.NAME).body)


# --- Text rules ---------------------------------------------------------------------------------------------------

class TextRulesTest(unittest.TestCase):
    def test_every_separator_is_a_problem_in_every_kind_of_text_and_a_space_in_a_comment(self):
        for ch in board.SEPARATORS:
            with self.subTest(repr(ch)):
                self.assertIn("separator", board.text_problem(f"a{ch}b", True))
                self.assertIn("separator", board.text_problem(f"a{ch}b", False))
                self.assertEqual(board.comment_text(f"a{ch}b"), "a b")
                for epic in (mk_epic(1, title=f"a{ch}b"), mk_epic(1, body=f"a{ch}b"), mk_epic(1, phase=f"a{ch}b"),
                             mk_epic(1, tasks=[mk_task(2, title=f"a{ch}b")]), mk_epic(1, tasks=[mk_task(2, body=f"a{ch}b")])):
                    with self.assertRaises(BoardError):
                        board.render(epic)
                stored = mk_epic(1, comments=[Comment(at(2), "human", board.comment_text(f"x{ch}y"))])
                self.assertEqual(board.parse(board.render(stored), "VEN-1-x.md"), stored)

    def test_a_marker_line_is_refused_in_a_body_and_a_title_and_indented_in_a_comment(self):
        for marker in (board.EPIC_MARK, board.TASK_MARK, board.BODY_MARK, board.COMMENT_MARK):
            with self.subTest(marker):
                self.assertIn("marker", board.text_problem(f"a\n{marker}\nb", False))
                with self.assertRaises(BoardError):
                    board.render(mk_epic(1, body=f"a\n{marker}"))
                with self.assertRaises(BoardError):
                    board.render(mk_epic(1, tasks=[mk_task(2, body=marker)]))
                self.assertEqual(board.comment_text(f"a\n{marker}\nb"), f"a\n {marker}\nb")
                with self.assertRaises(BoardError):  # a comment that was not made through comment_text
                    board.render(mk_epic(1, comments=[Comment(at(2), "human", f"a\n{marker}")]))
        self.assertIsNone(board.text_problem("not a whole line <!-- venture:task -->", False))
        self.assertIsNone(board.text_problem(" <!-- venture:task -->", False))

    def test_a_line_break_or_nul_in_a_one_line_value(self):
        for text in ("a\nb", "a\r\nb", "a\0b"):
            with self.subTest(repr(text)):
                self.assertIsNotNone(board.text_problem(text, True))
                with self.assertRaises(BoardError):
                    board.render(mk_epic(1, title=text))
        self.assertIsNone(board.text_problem("a\nb", False))
        self.assertIn("NUL", board.text_problem("a\0b", False))
        with self.assertRaises(BoardError):
            board.comment_text("a\0b")

    def test_a_secret_is_refused_in_text_and_redacted_in_a_comment(self):
        self.assertIn("secret", board.text_problem(f"x {SECRET}", True))
        self.assertIn("secret", board.text_problem(f"x {SECRET}", False))
        self.assertEqual(board.comment_text(f"token {SECRET} here"), "token [redacted] here")

    def test_comment_text_steps(self):
        self.assertEqual(board.comment_text("a\r\nb\n\n\n"), "a\nb")
        self.assertEqual(board.comment_text("\n\nleading blank lines stay"), "\n\nleading blank lines stay")
        for text in ("", "  ", "\n\n", " \x0b "):
            with self.subTest(repr(text)), self.assertRaises(BoardError):
                board.comment_text(text)


# --- Whole-board integrity ----------------------------------------------------------------------------------------

class IntegrityTest(BoardTestBase):
    def setUp(self):
        super().setUp()
        make_board([mk_epic(1, tasks=[mk_task(2, zone=["api"])])])

    def broken(self):
        with self.assertRaises(BoardError) as ctx:
            board.cmd_list(self.config)
        return str(ctx.exception)

    def test_a_good_board_loads(self):
        self.assertEqual([row["ref"] for row in board.cmd_list(self.config)["rows"]], ["VEN-1", "VEN-2"])

    def test_every_operation_fails_on_a_broken_board_reads_included(self):
        self.put("notes.txt", "x")
        for call in (lambda: board.cmd_list(self.config), lambda: board.cmd_show(self.config, "VEN-1"),
                     lambda: board.plan_rows(), lambda: board.gate_lists(), lambda: board.FileBoard().rows(),
                     lambda: board.cmd_set(self.config, "VEN-2", comment="x"), lambda: board.cmd_zones(self.config)):
            with self.assertRaisesRegex(BoardError, "notes.txt: unexpected file"):
                call()

    def test_a_duplicate_ref_across_files(self):
        self.put("VEN-1-copy.md", board.render(mk_epic(1, title="copy")))
        self.assertRegex(self.broken(), r"VEN-1-.*\.md:\d*:? ?VEN-1 is also in VEN-1-")

    def test_a_duplicate_ref_between_an_epic_and_a_task(self):
        self.put("VEN-5-x.md", board.render(mk_epic(5, tasks=[mk_task(2, title="same ref")])))
        self.assertIn("VEN-2 is also in", self.broken())

    def test_a_ref_that_is_not_below_next_id(self):
        self.put("VEN-100-x.md", board.render(mk_epic(100)))
        self.assertIn("VEN-100 is not below next_id 100", self.broken())

    def test_an_unknown_dependency(self):
        self.put("VEN-5-x.md", board.render(mk_epic(5, tasks=[mk_task(6, depends=[99])])))
        message = self.broken()
        self.assertIn("VEN-5-x.md:", message)
        self.assertIn("depends on VEN-99, which is not on the board", message)

    def test_a_dependency_may_name_an_epic_or_a_task_of_another_file(self):
        self.put("VEN-5-x.md", board.render(mk_epic(5, tasks=[mk_task(6, depends=[1, 2])])))
        self.assertEqual(len(board.cmd_list(self.config)["rows"]), 4)

    def test_a_self_dependency(self):
        with self.assertRaisesRegex(BoardError, "itself"):
            board.render(mk_epic(5, tasks=[mk_task(6, depends=[6])]))
        text = board.render(mk_epic(5, tasks=[mk_task(6)])).replace("- depends-on:", "- depends-on: VEN-6")
        self.put("VEN-5-x.md", text)
        self.assertRegex(self.broken(), r"VEN-5-x\.md:\d+:.*itself")

    def test_an_unknown_zone(self):
        self.put("VEN-5-x.md", board.render(mk_epic(5, tasks=[mk_task(6, zone=["api", "nope"])])))
        self.assertIn("zone 'nope' is not in the zones of meta.json", self.broken())

    def test_an_empty_repo_on_a_task_a_goal_and_a_finding_but_not_on_a_feature(self):
        for epic in (mk_epic(5, repo=""), mk_epic(5, kind="finding", repo=""), mk_epic(5, tasks=[mk_task(6, repo="")])):
            with self.subTest(epic.kind):
                self.put("VEN-5-x.md", board.render(epic))
                self.assertIn("has no repo", self.broken())
        self.put("VEN-5-x.md", board.render(mk_epic(5, kind="feature", repo="")))
        self.assertEqual(len(board.cmd_list(self.config)["rows"]), 3)

    def test_an_unexpected_file_and_the_known_ones(self):
        (board.board_dir() / ".VEN-1-x.md.123.tmp").write_text("junk")
        self.put("notices.md", "- a note\n")
        self.assertEqual(len(board.cmd_list(self.config)["rows"]), 2)
        for name in ("notes.txt", "VEN-1.txt", "ven-7-x.md", "VEN-7-Bad Name.md"):
            with self.subTest(name):
                self.put(name, "x")
                self.assertIn(f"{name}: unexpected file", self.broken())
                (board.board_dir() / name).unlink()
        (board.board_dir() / "VEN-8-dir.md").mkdir()
        self.assertIn("VEN-8-dir.md: unexpected file", self.broken())

    def test_invalid_utf8_is_an_error_with_the_file_name(self):
        (board.board_dir() / "VEN-5-x.md").write_bytes(b"<!-- venture:epic v1 -->\n\xff\xfe\n")
        self.assertIn("VEN-5-x.md:1: not valid UTF-8", self.broken())

    def test_garbled_or_misshapen_meta(self):
        good = json.loads((board.board_dir() / "meta.json").read_text())
        bad = ["{", "[]", "", json.dumps({**good, "extra": 1}), json.dumps({"version": 1, "next_id": 5}),
               json.dumps({**good, "version": 2}), json.dumps({**good, "version": True}),
               json.dumps({**good, "next_id": "5"}), json.dumps({**good, "next_id": 0}),
               json.dumps({**good, "next_id": True}), json.dumps({**good, "zones": "api"}),
               json.dumps({**good, "zones": [1]}), json.dumps({**good, "zones": ["a", "a"]}),
               json.dumps({**good, "zones": [""]}), json.dumps({**good, "zones": ["a,b"]}),
               json.dumps({**good, "zones": ["a\nb"]}), json.dumps({**good, "zones": [" a"]})]
        for text in bad:
            with self.subTest(text):
                self.put("meta.json", text)
                self.assertIn("meta.json:1:", self.broken())

    def test_no_board(self):
        with mock.patch.dict(os.environ, {"VENTURE_STATE_DIR": str(self.dir / "empty-state")}):
            with self.assertRaisesRegex(BoardError, "there is no board"):
                board.cmd_list(self.config)
            self.assertFalse(board.board_dir().exists())


# --- Store: init, locking, atomic writes, commits, IDs ------------------------------------------------------------

class StoreTest(BoardTestBase):
    def test_init_creates_the_directory_the_repository_the_files_and_one_commit(self):
        out = board.cmd_init(self.config, 1000)
        directory = board.board_dir()
        self.assertEqual(out, {"dir": str(directory), "next_id": 1000})
        self.assertTrue((directory / ".git").is_dir())
        self.assertEqual((directory / ".gitignore").read_text(), ".*.tmp\n")
        self.assertEqual(json.loads((directory / "meta.json").read_text()), {"version": 1, "next_id": 1000, "zones": []})
        self.assertEqual(self.log(), ["init board [human]"])
        self.assertEqual(git(directory, "status", "--porcelain"), "")
        self.assertEqual(sorted(path.name for path in directory.iterdir()), [".git", ".gitignore", "meta.json"])

    def test_init_refuses_an_existing_board_and_changes_nothing(self):
        board.cmd_init(self.config, 5)
        out = board.cmd_init(self.config, 99)
        self.assertEqual((out["ok"], out["reason"]), (False, "exists"))
        self.assertEqual(self.meta()["next_id"], 5)
        self.assertEqual(len(self.log()), 1)

    def test_init_needs_a_positive_number(self):
        for value in (0, -1, "5", True):
            with self.subTest(value), self.assertRaises(BoardError):
                board.cmd_init(self.config, value)
        self.assertFalse(board.board_dir().exists())

    def test_the_first_id_is_the_next_id_and_ids_are_sequential(self):
        board.cmd_init(self.config, 1000)
        board.cmd_zones(self.config, "api")
        goal = board.cmd_new(self.config, "goal", REPO, "G", self.file("g"))
        item = board.cmd_task(self.config, goal["ref"], "T", self.file("t"))
        other = board.cmd_task(self.config, goal["ref"], "U", self.file("u"))
        self.assertEqual((goal["ref"], item["ref"], other["ref"]), ("VEN-1000", "VEN-1001", "VEN-1002"))
        self.assertEqual(self.meta()["next_id"], 1003)

    def test_every_write_is_one_commit_with_the_documented_message(self):
        board.cmd_init(self.config, 1)
        expected = ["init board [human]"]
        steps = [
            (lambda: board.cmd_zones(self.config, "api, db"), "zones: set api, db [human]"),
            (lambda: board.cmd_new(self.config, "goal", REPO, "Goal", self.file("g")), "VEN-1: new goal [human]"),
            (lambda: board.cmd_task(self.config, "VEN-1", "Task", self.file("t")), "VEN-2: new task in VEN-1 [human]"),
            (lambda: board.cmd_set(self.config, "VEN-2", status="In progress", comment="c"),
             "VEN-2: status In progress, comment [human]"),
            (lambda: board.cmd_set(self.config, "VEN-2", pr=PR, title="New title"), "VEN-2: pr, title [human]"),
            (lambda: board.cmd_set(self.config, "VEN-1", status="In progress"), "VEN-1: status In progress [human]"),
            (lambda: board.cmd_set(self.config, "VEN-2", status="Done"), "VEN-2: status Done [human]"),
            (lambda: board.cmd_close_goals(self.config), "close-goals: closed VEN-1 [human]"),
            (lambda: board.notice("a notice"), "notices: a line added [human]"),
        ]
        for call, message in steps:
            with self.subTest(message):
                call()
                expected.insert(0, message)
                self.assertEqual(self.log(), expected)
        self.assertEqual(git(board.board_dir(), "status", "--porcelain"), "")

    def test_the_lead_is_the_author_of_its_commits_and_comments(self):
        self.standard()
        with self.as_lead():
            board.cmd_set(self.config, "VEN-2", status="Blocked", comment="why")
        self.assertEqual(self.log()[0], "VEN-2: status Blocked, comment [lead]")
        self.assertEqual(self.find("VEN-2").comments[0].author, "lead")

    def test_a_no_op_makes_no_commit(self):
        self.standard()
        before = self.log()
        self.assertEqual(board.cmd_set(self.config, "VEN-2", status="Ready", executor="Claude Code", priority="P1",
                                       repo=REPO, title="Task 2")["changed"], [])
        self.assertEqual(board.cmd_close_goals(self.config)["closed"], [])
        self.assertEqual(board.cmd_zones(self.config, "api, db")["zones"], ["api", "db"])
        board.FileBoard().set_status("VEN-2", "Ready")
        self.assertEqual(self.log(), before)

    def test_a_failing_os_replace_leaves_the_old_file_and_no_temporary_file(self):
        self.standard()
        directory = board.board_dir()
        epic_file = directory / self.epics()[0].file
        before = epic_file.read_bytes()
        with mock.patch.object(os, "replace", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(BoardError, "disk full"):
                board.cmd_set(self.config, "VEN-2", comment="x")
        self.assertEqual(epic_file.read_bytes(), before)
        self.assertEqual([p.name for p in directory.iterdir() if p.name.endswith(".tmp")], [])
        self.assertEqual(git(directory, "status", "--porcelain"), "")
        board.cmd_set(self.config, "VEN-2", comment="works again")

    def test_a_failing_commit_leaves_the_write_on_disk_reports_it_and_the_next_write_commits_it(self):
        self.standard()
        real = runner.wgit

        def failing(repo, *args, **kwargs):
            if args[0] == "commit":
                raise runner.RunnerError("git commit: boom")
            return real(repo, *args, **kwargs)

        with mock.patch.object(runner, "wgit", failing):
            out = board.cmd_set(self.config, "VEN-2", comment="kept")
        self.assertIn("boom", out["commit_error"])
        self.assertEqual(out["changed"], ["comment"])
        self.assertEqual(self.find("VEN-2").comments[0].text, "kept")
        rows = [row for row in self.runs() if row["event"] == "board"]
        self.assertEqual([(row["ref"], row["status"]) for row in rows], [("VEN-2", "commit_error")])
        self.assertIn("boom", rows[0]["detail"])
        self.assertNotEqual(git(board.board_dir(), "status", "--porcelain"), "")
        out = board.cmd_set(self.config, "VEN-2", comment="second")
        self.assertNotIn("commit_error", out)
        self.assertEqual(git(board.board_dir(), "status", "--porcelain"), "")
        self.assertIn("VEN-2: comment [human]", self.log()[0])

    def test_a_failing_commit_in_the_planner_and_notice_paths_is_a_runs_row_not_an_exception(self):
        self.standard()
        real = runner.wgit

        def failing(repo, *args, **kwargs):
            if args[0] == "commit":
                raise runner.RunnerError("git commit: boom")
            return real(repo, *args, **kwargs)

        with mock.patch.object(runner, "wgit", failing):
            board.FileBoard().comment("VEN-2", "from the planner")
            self.assertTrue(board.notice("still written"))
        self.assertEqual([row["ref"] for row in self.runs() if row["event"] == "board"], ["VEN-2", "notices"])
        self.assertIn("still written", (board.board_dir() / "notices.md").read_text())

    def test_every_board_git_call_has_a_timeout(self):
        real = runner.wgit
        seen = []

        def recording(repo, *args, **kwargs):
            seen.append((args[0], kwargs.get("timeout")))
            return real(repo, *args, **kwargs)

        with mock.patch.object(runner, "wgit", recording):
            board.cmd_init(self.config, 1)
            board.cmd_zones(self.config, "api")
        self.assertEqual({name for name, _ in seen}, {"init", "add", "commit"})
        self.assertEqual({timeout for _, timeout in seen}, {board.GIT_TIMEOUT_SEC})
        self.assertEqual(board.GIT_TIMEOUT_SEC, 30)

    def test_a_git_timeout_is_a_commit_error(self):
        self.standard()
        real = subprocess.run

        def slow(cmd, *args, **kwargs):
            if "var" in cmd:  # runner._identity, not the git call the timeout is about
                return real(cmd, *args, **kwargs)
            raise subprocess.TimeoutExpired("git", 30)

        with mock.patch.object(subprocess, "run", slow):
            out = board.cmd_set(self.config, "VEN-2", comment="slow git")
        self.assertIn("timed out", out["commit_error"])

    def test_init_fails_on_a_git_error_and_leaves_no_directory_so_a_rerun_is_not_refused(self):
        real = runner.wgit

        def failing(repo, *args, **kwargs):
            if args[0] == "commit":
                raise runner.RunnerError("git commit: boom")
            return real(repo, *args, **kwargs)

        with mock.patch.object(runner, "wgit", failing):
            with self.assertRaisesRegex(BoardError, "boom"):
                board.cmd_init(self.config, 5)
        self.assertFalse(board.board_dir().exists())
        board.cmd_init(self.config, 5)
        self.assertEqual(self.log(), ["init board [human]"])

    def test_create_board_revalidates_what_it_wrote(self):
        epics = [mk_epic(1, tasks=[mk_task(2, depends=[99])])]
        with self.assertRaisesRegex(BoardError, "depends on VEN-99"):
            make_board(epics)
        self.assertFalse(board.board_dir().exists())
        for epics, message in (([mk_epic(1), mk_epic(1, title="again")], "also in"),
                               ([mk_epic(150)], "not below next_id"), ([mk_epic(1, tasks=[mk_task(2, zone=["x"])])], "zone"),
                               ([mk_epic(1, repo="")], "no repo")):
            with self.subTest(message), self.assertRaisesRegex(BoardError, message):
                make_board(epics)
            self.assertFalse(board.board_dir().exists())
        with self.assertRaises(BoardError):
            board.create_board({"version": 1, "next_id": "x", "zones": []}, [], "m", "import")
        self.assertFalse(board.board_dir().exists())

    def test_create_board_makes_one_commit_names_the_files_and_refuses_an_existing_board(self):
        paths = make_board([mk_epic(1, title="App onboarding", tasks=[mk_task(2)]), mk_epic(3, kind="feature", repo="")])
        self.assertEqual([path.name for path in paths], ["VEN-1-app-onboarding.md", "VEN-3-epic-3.md"])
        self.assertEqual(self.log(), ["test board [import]"])
        with self.assertRaisesRegex(BoardError, "already exists"):
            make_board([mk_epic(1)])
        self.assertEqual(len(self.epics()), 2)
        self.assertTrue(all(epic.file for epic in self.epics()))

    def test_a_crash_between_the_meta_and_the_epic_write_leaves_a_gap_and_never_a_reuse(self):
        board.cmd_init(self.config, 10)
        board.cmd_zones(self.config, "api")
        real = board._write_atomic
        calls = []

        def crashing(directory, name, data):
            calls.append(name)
            if name != "meta.json":
                raise OSError("power cut")
            return real(directory, name, data)

        with mock.patch.object(board, "_write_atomic", crashing):
            with self.assertRaisesRegex(BoardError, "power cut"):
                board.cmd_new(self.config, "goal", REPO, "Lost", self.file("x"))
        self.assertEqual(calls[:2], ["meta.json", "VEN-10-lost.md"])
        self.assertEqual(self.meta()["next_id"], 11)  # the number is spent, no epic has it
        self.assertEqual(self.epics(), [])
        out = board.cmd_new(self.config, "goal", REPO, "Kept", self.file("x"))
        self.assertEqual(out["ref"], "VEN-11")
        self.assertEqual(self.meta()["next_id"], 12)
        self.assertEqual(git(board.board_dir(), "status", "--porcelain"), "")

    def test_a_failed_write_changes_nothing_on_disk(self):
        self.standard()
        before = {p.name: p.read_bytes() for p in board.board_dir().iterdir() if p.is_file()}
        for call in (lambda: board.cmd_set(self.config, "VEN-2", priority="P7"),
                     lambda: board.cmd_set(self.config, "VEN-2", depends_on="VEN-77"),
                     lambda: board.cmd_set(self.config, "VEN-2", zone="nope"),
                     lambda: board.cmd_set(self.config, "VEN-2", pr="x", comment="never"),
                     lambda: board.cmd_new(self.config, "goal", "", "No repo", self.file("g"))):
            with self.assertRaises(BoardError):
                call()
        after = {p.name: p.read_bytes() for p in board.board_dir().iterdir() if p.is_file()}
        self.assertEqual(after, before)
        self.assertEqual(len(self.log()), 1)

    def test_two_processes_appending_twenty_comments_each_lose_none(self):
        self.standard()
        code = ("import sys\nsys.path.insert(0, sys.argv[1])\nfrom orchestrator import board\n"
                "for i in range(20):\n    board.cmd_set(None, 'VEN-2', comment=f'{sys.argv[2]} {i}')\n")
        procs = [subprocess.Popen([sys.executable, "-I", "-c", code, str(ROOT), name], cwd=self.dir,
                                  env=os.environ.copy(), stderr=subprocess.PIPE, text=True) for name in ("a", "b")]
        errors = [proc.communicate(timeout=300)[1] for proc in procs]
        self.assertEqual([proc.returncode for proc in procs], [0, 0], errors)
        texts = [comment.text for comment in self.find("VEN-2").comments]
        self.assertEqual(len(texts), 40)
        self.assertEqual(sorted(texts), sorted(f"{name} {i}" for name in "ab" for i in range(20)))
        for name in "ab":  # each writer's own order is kept
            mine = [text for text in texts if text.startswith(name)]
            self.assertEqual(mine, [f"{name} {i}" for i in range(20)])
        self.assertEqual(len(self.log()), 1 + 40)
        self.assertEqual(git(board.board_dir(), "status", "--porcelain"), "")

    def test_a_reader_and_a_writer_use_the_board_lock_not_the_registry_lock(self):
        self.standard()
        with lead.state_lock():  # held: the registry lock is another lock
            self.assertEqual(len(board.cmd_list(self.config)["rows"]), 4)
            board.cmd_set(self.config, "VEN-2", comment="no deadlock")
        self.assertTrue((self.state / "board.lock").exists())

    def test_a_reader_waits_while_another_process_holds_the_board_lock_exclusively(self):
        self.standard()
        code = ("import sys\nsys.path.insert(0, sys.argv[1])\nfrom orchestrator import board\n"
                "print('start', flush=True)\nboard.cmd_list(None)\n")
        with (self.state / "board.lock").open("a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            proc = subprocess.Popen([sys.executable, "-I", "-c", code, str(ROOT)], cwd=self.dir, env=os.environ.copy(),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.addCleanup(proc.kill)
            self.assertEqual(proc.stdout.readline(), "start\n")
            time.sleep(1)
            self.assertIsNone(proc.poll())  # still waiting for the lock
        errors = proc.communicate(timeout=60)[1]
        self.assertEqual(proc.returncode, 0, errors)

    def test_a_board_locked_by_another_process_is_a_board_error_at_the_deadline(self):
        self.standard()
        with (self.state / "board.lock").open("a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            started = time.monotonic()
            with mock.patch.object(board, "LOCK_WAIT_SEC", 0.3):
                for call in (lambda: board.cmd_list(self.config), lambda: board.cmd_set(self.config, "VEN-2", comment="x")):
                    with self.assertRaisesRegex(BoardError, "board: the board is locked by another process"):
                        call()
            self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(self.find("VEN-2").comments, [])
        self.assertEqual(board.cmd_set(self.config, "VEN-2", comment="free again")["changed"], ["comment"])
        self.assertEqual(board.LOCK_WAIT_SEC, 120)

    def test_an_index_lock_older_than_two_git_timeouts_is_removed_and_a_fresh_one_is_left(self):
        self.standard()
        lock = board.board_dir() / ".git" / "index.lock"
        lock.write_text("")
        old = time.time() - 3 * board.GIT_TIMEOUT_SEC
        os.utime(lock, (old, old))
        out = board.cmd_set(self.config, "VEN-2", comment="after a killed git")
        self.assertNotIn("commit_error", out)
        self.assertFalse(lock.exists())
        self.assertEqual(git(board.board_dir(), "status", "--porcelain"), "")
        lock.write_text("")  # a git that is running now
        out = board.cmd_set(self.config, "VEN-2", comment="while git runs")
        self.assertIn("commit_error", out)
        self.assertTrue(lock.exists())

    def test_create_board_builds_aside_and_a_failure_after_the_files_leaves_no_board_and_no_temporary_directory(self):
        real = runner.wgit
        seen = []

        def failing(repo, *args, **kwargs):
            seen.append((args[0], board.board_dir().exists(), repo.name.startswith(".board-new.")))
            if args[0] == "commit":
                raise runner.RunnerError("git commit: boom")
            return real(repo, *args, **kwargs)

        with mock.patch.object(runner, "wgit", failing):
            with self.assertRaisesRegex(BoardError, "boom"):
                make_board([mk_epic(1)])
        self.assertEqual(seen, [("init", False, True), ("add", False, True), ("commit", False, True)])
        self.assertEqual(sorted(path.name for path in self.state.iterdir() if path.name != "runs.csv"), ["board.lock"])
        paths = make_board([mk_epic(1)])  # and the rerun is not refused
        self.assertEqual(paths, [board.board_dir() / "VEN-1-epic-1.md"])
        self.assertEqual(sorted(path.name for path in self.state.iterdir()), ["board", "board.lock"])

    def test_a_temporary_directory_of_a_killed_run_is_neither_the_board_nor_in_the_way(self):
        stale = self.state / ".board-new.99999"
        stale.mkdir(parents=True)
        (stale / "meta.json").write_text('{"version": 1, "next_id": 5, "zones": []}\n')
        with self.assertRaisesRegex(BoardError, "there is no board"):
            board.cmd_list(self.config)
        make_board([mk_epic(1)])
        self.assertFalse(stale.exists())
        self.assertEqual(len(self.epics()), 1)

    def test_a_notice_is_committed_as_the_operator_whatever_the_role(self):
        self.standard()
        with self.as_lead():
            self.assertTrue(board.notice("update done"))
        self.assertEqual(self.log()[0], "notices: a line added [human]")

    def test_the_board_is_not_a_git_repository(self):
        self.standard()
        import shutil
        shutil.rmtree(board.board_dir() / ".git")
        with self.assertRaisesRegex(BoardError, "not a Git repository"):
            board.cmd_set(self.config, "VEN-2", comment="x")


class NextIdTest(BoardTestBase):
    """The floor of the numbers in use: `board._next_id` and `board.cmd_init`, which takes the same floor."""

    def checkout(self, *branches, remote=()):
        path = self.dir / "checkout"
        subprocess.run(["git", "init", "-q", str(path)], check=True, env=GIT_ENV)
        git(path, "commit", "-q", "--allow-empty", "-m", "x")
        for name in branches:
            git(path, "branch", name)
        for name in remote:
            git(path, "update-ref", f"refs/remotes/origin/{name}", "HEAD")
        self.config.repos = {REPO: path}
        return path

    def floor(self):
        problems = []
        number = board._next_id(self.config, problems)
        return number, problems

    def test_an_empty_state_starts_at_one(self):
        self.assertEqual(self.floor(), (1, []))

    def test_a_registry_worker_key_raises_it(self):
        lead.save_registry({"workers": {"VEN-70": {}}})
        self.assertEqual(self.floor(), (71, []))

    def test_a_planner_key_counts_too(self):
        lead.save_registry({"workers": {}, "planners": {"VEN-71": {}}})
        self.assertEqual(self.floor(), (72, []))

    def test_a_merge_key_raises_it(self):
        lead._write_json(lead.merge_path(), {"VEN-500": {}, "other": {}})
        self.assertEqual(self.floor(), (501, []))

    def test_an_outside_key_raises_it(self):
        lead._write_json(lead.outside_path(), {"VEN-600": {}})
        self.assertEqual(self.floor(), (601, []))

    def test_a_local_or_remote_task_branch_raises_it(self):
        self.checkout("task/VEN-500-x")
        self.assertEqual(self.floor(), (501, []))
        import shutil
        shutil.rmtree(self.dir / "checkout")
        self.checkout(remote=("task/VEN-700-y",))
        self.assertEqual(self.floor(), (701, []))

    def test_other_branches_and_lookalikes_do_not_count(self):
        self.checkout("feature/VEN-900-x", "task/VEN-901", "task/VEN-902x", "task/ven-903-x")
        self.assertEqual(self.floor(), (902, []))  # only task/VEN-901 counts

    def test_a_checkout_whose_branches_cannot_be_listed_is_a_problem(self):
        self.config.repos = {REPO: self.dir / "not-a-checkout"}
        _number, problems = self.floor()
        self.assertEqual(len(problems), 1)
        self.assertIn(f"repo {REPO}: cannot list the task branches", problems[0])

    def test_init_takes_the_same_floor_a_number_in_use_is_refused_and_the_one_above_is_taken(self):
        self.checkout("task/VEN-500-x")
        for number in (1, 499, 500):
            with self.subTest(number):
                out = board.cmd_init(self.config, number)
                self.assertEqual((out["ok"], out["reason"]), (False, "next_id_in_use"))
                self.assertIn("at least 501", out["detail"])
                self.assertFalse(board.board_dir().exists())
        lead.save_registry({"workers": {"VEN-700": {}}})
        self.assertEqual(board.cmd_init(self.config, 600)["reason"], "next_id_in_use")
        self.assertEqual(board.cmd_init(self.config, 701)["next_id"], 701)

    def test_init_with_a_checkout_whose_branches_cannot_be_listed_is_an_error_not_a_guess(self):
        self.config.repos = {REPO: self.dir / "not-a-checkout"}
        with self.assertRaisesRegex(BoardError, "cannot list the task branches"):
            board.cmd_init(self.config, 1000)
        self.assertFalse(board.board_dir().exists())


# --- Queries ------------------------------------------------------------------------------------------------------

class QueryTest(BoardTestBase):
    def ready_board(self):
        make_board([
            mk_epic(1, status="In progress", tasks=[
                mk_task(10, priority="P2", minutes=10), mk_task(11, priority="P0", minutes=11),
                mk_task(12, priority="P1", minutes=12), mk_task(13, priority="", minutes=13),
                mk_task(14, priority="P1", minutes=5), mk_task(15, priority="P1", minutes=5),
                mk_task(16, status="Backlog", priority="P0"), mk_task(17, executor="Human", priority="P0"),
                mk_task(18, depends=[19]), mk_task(19, status="In progress"),
                mk_task(20, depends=[21], minutes=20), mk_task(21, status="Done"),
                mk_task(22, status="Blocked"), mk_task(23, status="Review", pr=PR),
            ])])

    def test_ready_order_is_priority_then_created_then_number(self):
        self.ready_board()
        ready, _review = board.plan_rows()
        self.assertEqual([row["ref"] for row in ready],
                         ["VEN-11", "VEN-14", "VEN-15", "VEN-12", "VEN-20", "VEN-10", "VEN-13"])

    def test_created_is_compared_as_a_time_not_as_text(self):
        make_board([mk_epic(1, status="In progress", tasks=[
            Task("VEN-2", "late", "Ready", "Claude Code", "P1", REPO, [], [], "", "human", "2026-11-01T12:00:00+03:00"),
            Task("VEN-3", "early", "Ready", "Claude Code", "P1", REPO, [], [], "", "human", "2026-11-01T10:00:00+00:00")])])
        self.assertEqual([row["ref"] for row in board.plan_rows()[0]], ["VEN-2", "VEN-3"])  # 09:00 UTC is before 10:00

    def test_backlog_other_executors_and_unmet_dependencies_are_not_ready(self):
        self.ready_board()
        ready = {row["ref"] for row in board.plan_rows()[0]}
        for ref in ("VEN-16", "VEN-17", "VEN-18", "VEN-19", "VEN-22", "VEN-23", "VEN-21", "VEN-1"):
            self.assertNotIn(ref, ready)
        self.assertIn("VEN-20", ready)  # its dependency is Done

    def test_plan_rows_and_the_gate_use_the_same_ready_and_review_rule(self):
        self.ready_board()
        ready, review = board.plan_rows()
        lists = board.gate_lists()
        self.assertEqual(sorted(row["ref"] for row in ready), lists["ready"])
        self.assertEqual(sorted(row["ref"] for row in review), lists["review"])
        self.assertEqual(lists["review"], ["VEN-23"])

    def test_a_dependency_on_an_epic_is_met_when_the_epic_is_done(self):
        make_board([mk_epic(1, status="In progress", tasks=[mk_task(2, depends=[3]), mk_task(3, status="Done")]),
                    mk_epic(4, status="In progress", tasks=[mk_task(5, depends=[1], minutes=50)])])
        self.assertEqual([row["ref"] for row in board.plan_rows()[0]], ["VEN-2"])
        self.assertEqual(board.gate_lists()["ready"], ["VEN-2"])
        board.cmd_set(self.config, "VEN-1", status="Done")
        self.assertEqual([row["ref"] for row in board.plan_rows()[0]], ["VEN-2", "VEN-5"])
        self.assertEqual(board.gate_lists()["ready"], ["VEN-2", "VEN-5"])

    def test_gate_lists_follow_the_four_rules(self):
        make_board([
            mk_epic(1, kind="goal", status="Ready", tasks=[mk_task(11, executor="Human", status="Review", pr=PR)]),
            mk_epic(2, kind="goal", status="Ready", repo=OTHER), mk_epic(3, kind="goal", status="Backlog"),
            mk_epic(4, kind="goal", status="Review", tasks=[mk_task(12, status="Done")]),
            mk_epic(5, kind="finding", status="Backlog", title="Finding: a", repo="b/two"),
            mk_epic(6, kind="finding", status="Backlog", title="Finding: b", repo="b/two"),
            mk_epic(7, kind="finding", status="Backlog", title="Finding: c", repo="a/one"),
            mk_epic(8, kind="finding", status="Ready", title="Finding: d", repo="c/three"),
            mk_epic(9, kind="finding", status="Done", title="Finding: e", repo="d/four"),
            mk_epic(10, kind="feature", status="Ready", repo="", tasks=[mk_task(13, status="Ready")]),
        ])
        self.assertEqual(board.gate_lists(), {"ready": ["VEN-13"], "review": ["VEN-11"],
                                              "goals": ["VEN-1", "VEN-2"], "findings": ["a/one", "b/two"]})

    def test_gate_lists_of_an_empty_board(self):
        make_board([])
        self.assertEqual(board.gate_lists(), {"ready": [], "review": [], "goals": [], "findings": []})
        self.assertEqual(board.plan_rows(), ([], []))

    def test_plan_rows_have_the_shape_lead_board_rows_accepts(self):
        self.ready_board()
        ready, review = board.plan_rows()
        path = self.file(json.dumps({"ready": ready, "review": review}), "rows.json")
        self.assertEqual(lead._board_rows(path), (ready, review))
        for row in (*ready, *review):
            for key in ("ref", "title", "repo", "zone", "depends_on", "pr"):
                self.assertIn(key, row)
        self.assertEqual(review[0]["pr"], PR)
        self.assertEqual(lead.REF_RE.match(ready[0]["ref"]).group(0), ready[0]["ref"])

    def test_plan_rows_zone_and_depends_have_the_text_form_the_conflict_check_reads(self):
        make_board([mk_epic(1, status="In progress", tasks=[mk_task(2, zone=["api", "db"], depends=[3]),
                                                           mk_task(3, status="Done")])])
        row = board.plan_rows()[0][0]
        self.assertEqual((row["zone"], row["depends_on"]), ("api, db", "VEN-3"))
        task = lead._row_task(Config(repos={REPO: self.dir}), row)
        self.assertEqual((sorted(task.zones), task.depends_on), (["api", "db"], ("VEN-3",)))

    def test_an_orchestrator_row_is_not_ready_but_holds_its_zone_and_is_listed(self):
        make_board([mk_epic(1, status="In progress", tasks=[
            mk_task(2, executor="Orchestrator"), mk_task(3, executor="Orchestrator", status="Review", pr=PR),
            mk_task(4, minutes=4)])])
        self.assertEqual([row["ref"] for row in board.plan_rows()[0]], ["VEN-4"])
        self.assertEqual(board.gate_lists()["ready"], ["VEN-4"])
        self.assertEqual(board.gate_lists()["review"], ["VEN-3"])
        listed = [row["ref"] for row in board.cmd_list(self.config, executor="Orchestrator")["rows"]]
        self.assertEqual(listed, ["VEN-2", "VEN-3"])
        self.assertEqual([row["ref"] for row in board.cmd_list(self.config, status="Review", executor="Orchestrator")["rows"]],
                         ["VEN-3"])

    def test_review_covers_every_executor_but_not_epics(self):
        make_board([mk_epic(1, status="Review", tasks=[mk_task(2, status="Review", executor="Human", pr=PR)])])
        self.assertEqual([row["ref"] for row in board.plan_rows()[1]], ["VEN-2"])

    def pr_board(self):
        make_board([mk_epic(1, status="In progress", tasks=[
            mk_task(2, status="Blocked", pr=PR), mk_task(3, status="In progress", pr=PR),
            mk_task(4, status="Ready", pr=PR), mk_task(5, status="Review", pr=PR),
            mk_task(6, status="Done", pr=PR), mk_task(7, status="Review"),
            mk_task(8, status="Blocked"), mk_task(9, status="Backlog", pr=PR, executor="Human")])])

    def test_every_task_with_a_pr_but_a_done_one_holds_a_zone_whatever_its_status(self):
        self.pr_board()
        review = [row["ref"] for row in board.plan_rows()[1]]
        self.assertEqual(sorted(review), ["VEN-2", "VEN-3", "VEN-4", "VEN-5", "VEN-9"])
        self.assertNotIn("VEN-6", review)  # Done: its PR is merged or abandoned
        self.assertNotIn("VEN-7", review)  # Review without a PR is not a holder: nothing to conflict with
        self.assertNotIn("VEN-8", review)  # Blocked without a PR

    def test_the_gate_review_list_is_the_plan_review_list(self):
        self.pr_board()
        lists = board.gate_lists()
        self.assertEqual(lists["review"], ["VEN-2", "VEN-3", "VEN-4", "VEN-5", "VEN-9"])
        self.assertEqual(lists["review"], sorted(row["ref"] for row in board.plan_rows()[1]))

    def test_a_blocked_task_with_a_pr_stays_out_of_ready_but_in_review(self):
        self.pr_board()
        self.assertNotIn("VEN-2", [row["ref"] for row in board.plan_rows()[0]])
        self.assertIn("VEN-2", board.gate_lists()["review"])

    def test_marking_the_task_done_releases_it_from_review(self):
        self.pr_board()
        board.cmd_set(self.config, "VEN-2", status="Done")
        self.assertNotIn("VEN-2", board.gate_lists()["review"])
        self.assertNotIn("VEN-2", [row["ref"] for row in board.plan_rows()[1]])

    def test_close_goals(self):
        make_board([
            mk_epic(1, kind="goal", status="In progress", tasks=[mk_task(11, status="Done"), mk_task(12, status="Done")]),
            mk_epic(2, kind="feature", status="In progress", repo="", tasks=[mk_task(13, status="Done")]),
            mk_epic(3, kind="finding", status="In progress", tasks=[mk_task(14, status="Done")]),
            mk_epic(4, kind="goal", status="In progress"),
            mk_epic(5, kind="goal", status="In progress", tasks=[mk_task(15, status="Done"), mk_task(16, status="Backlog")]),
            mk_epic(6, kind="goal", status="Ready", tasks=[mk_task(17, status="Done")]),
            mk_epic(7, kind="goal", status="Blocked", tasks=[mk_task(18, status="Done")]),
            mk_epic(8, kind="goal", status="In progress", tasks=[mk_task(19, status="Review")]),
        ])
        with self.as_lead():
            out = board.cmd_close_goals(self.config)
        self.assertEqual(out, {"closed": ["VEN-1", "VEN-2"]})
        statuses = {epic.ref: epic.status for epic in self.epics()}
        self.assertEqual(statuses, {"VEN-1": "Done", "VEN-2": "Done", "VEN-3": "In progress", "VEN-4": "In progress",
                                    "VEN-5": "In progress", "VEN-6": "Ready", "VEN-7": "Blocked", "VEN-8": "In progress"})
        comment = self.find("VEN-1").comments[-1]
        self.assertEqual((comment.text, comment.author), ("all tasks of the goal are done", "lead"))
        self.assertEqual(self.log()[0], "close-goals: closed VEN-1, VEN-2 [lead]")
        self.assertEqual(board.cmd_close_goals(self.config), {"closed": []})
        self.assertEqual(len(self.log()), 2)

    def test_list_order_and_filters(self):
        self.standard()
        board.cmd_set(self.config, "VEN-3", executor="Human")
        rows = board.cmd_list(self.config)["rows"]
        self.assertEqual([row["ref"] for row in rows], ["VEN-1", "VEN-2", "VEN-3", "VEN-4"])
        listed = lambda **filters: [row["ref"] for row in board.cmd_list(self.config, **filters)["rows"]]  # noqa: E731
        self.assertEqual(listed(kind="task"), ["VEN-2", "VEN-3", "VEN-4"])
        self.assertEqual(listed(kind="goal"), ["VEN-1"])
        self.assertEqual(listed(status="Review"), ["VEN-4"])
        self.assertEqual(listed(executor="Human"), ["VEN-3"])
        self.assertEqual(listed(repo=REPO), ["VEN-1", "VEN-2", "VEN-3", "VEN-4"])
        self.assertEqual(listed(repo=OTHER), [])
        self.assertEqual(listed(epic="VEN-1"), ["VEN-1", "VEN-2", "VEN-3", "VEN-4"])
        self.assertEqual(listed(status="Review", kind="task", executor="Claude Code"), ["VEN-4"])
        self.assertEqual(listed(status="Ready", kind="goal"), [])

    def test_the_row_object(self):
        self.standard()
        board.cmd_set(self.config, "VEN-2", zone="api, db", depends_on="VEN-3")
        row = next(r for r in board.cmd_list(self.config)["rows"] if r["ref"] == "VEN-2")
        self.assertEqual(row, {"ref": "VEN-2", "kind": "task", "epic": "VEN-1", "title": "Task 2", "status": "Ready",
                               "executor": "Claude Code", "priority": "P1", "repo": REPO, "zone": "api, db",
                               "depends_on": "VEN-3", "pr": "", "author": "human", "created": at(2),
                               "file": str(board.board_dir() / self.epics()[0].file)})
        goal = board.cmd_list(self.config, kind="goal")["rows"][0]
        self.assertEqual((goal["epic"], goal["executor"], goal["zone"], goal["depends_on"], goal["pr"]),
                         ("VEN-1", "", "", "", ""))

    def test_show(self):
        self.standard()
        board.cmd_set(self.config, "VEN-2", comment="hello")
        epic = board.cmd_show(self.config, "VEN-1")
        self.assertEqual((epic["kind"], epic["tasks"]), ("goal", ["VEN-2", "VEN-3", "VEN-4"]))
        self.assertNotIn("body", epic)
        full = board.cmd_show(self.config, "VEN-2", full=True)
        self.assertEqual((full["body"], full["kind"], full["epic"]), ("Task text", "task", "VEN-1"))
        self.assertEqual([(c["author"], c["text"]) for c in full["comments"]], [("human", "hello")])
        self.assertEqual(set(full["comments"][0]), {"at", "author", "text"})
        self.assertNotIn("tasks", full)
        self.assertEqual(board.cmd_show(self.config, "VEN-1", full=True)["body"], "Goal text")
        with self.assertRaisesRegex(BoardError, "VEN-99 is not on the board"):
            board.cmd_show(self.config, "VEN-99")

    def test_spec(self):
        self.standard()
        out = board.cmd_spec(self.config, "VEN-2")
        path = self.state / "specs" / "VEN-2.md"
        self.assertEqual(out, {"ref": "VEN-2", "spec_file": str(path)})
        self.assertEqual(path.read_text(encoding="utf-8"), "# VEN-2: Task 2\n\nTask text\n")
        board.cmd_set(self.config, "VEN-2", title="Renamed")
        board.cmd_spec(self.config, "VEN-2")
        self.assertEqual(path.read_text(encoding="utf-8"), "# VEN-2: Renamed\n\nTask text\n")
        self.assertEqual(board.cmd_spec(self.config, "VEN-1")["spec_file"], str(self.state / "specs" / "VEN-1.md"))
        with self.assertRaises(BoardError):
            board.cmd_spec(self.config, "../x")
        self.assertEqual(len(self.log()), 2)  # a spec is not a board write


# --- Commands -----------------------------------------------------------------------------------------------------

class SetTest(BoardTestBase):
    def setUp(self):
        super().setUp()
        self.standard()

    def test_each_field(self):
        cases = [("status", "In progress", "status"), ("executor", "Human", "executor"), ("pr", PR, "pr"),
                 ("title", "A new title", "title"), ("priority", "P0", "priority"), ("repo", OTHER, "repo"),
                 ("zone", "api, db", "zone"), ("depends_on", "VEN-3, VEN-4", "depends-on")]
        for argument, value, name in cases:
            with self.subTest(argument):
                out = board.cmd_set(self.config, "VEN-2", **{argument: value})
                self.assertEqual((out["ref"], out["changed"]), ("VEN-2", [name]))
                self.assertNotIn("commit_error", out)
        task = self.find("VEN-2")
        self.assertEqual((task.status, task.executor, task.pr, task.title, task.priority, task.repo, task.zone,
                          task.depends_on), ("In progress", "Human", PR, "A new title", "P0", OTHER, ["api", "db"],
                                              ["VEN-3", "VEN-4"]))
        self.assertEqual(board.cmd_set(self.config, "VEN-2", zone="")["changed"], ["zone"])
        self.assertEqual(self.find("VEN-2").zone, [])
        self.assertEqual(board.cmd_set(self.config, "VEN-2", pr="")["changed"], ["pr"])
        self.assertEqual(self.find("VEN-2").pr, "")

    def test_the_body_comment_and_comment_file(self):
        out = board.cmd_set(self.config, "VEN-2", body_file=self.file("New body\n\n## Done when\nx\n\n"))
        self.assertEqual(out["changed"], ["body"])
        self.assertEqual(self.find("VEN-2").body, "New body\n\n## Done when\nx")
        out = board.cmd_set(self.config, "VEN-2", comment="one", comment_file=None)
        self.assertEqual(out["changed"], ["comment"])
        out = board.cmd_set(self.config, "VEN-2", comment_file=self.file("from a file\nsecond line\n"))
        self.assertEqual(out["changed"], ["comment"])
        comments = self.find("VEN-2").comments
        self.assertEqual([(c.author, c.text) for c in comments], [("human", "one"), ("human", "from a file\nsecond line")])
        self.assertTrue(all(board.TIME_RE.fullmatch(c.at) for c in comments))
        with self.assertRaisesRegex(BoardError, "not both"):
            board.cmd_set(self.config, "VEN-2", comment="a", comment_file=self.file("b"))
        with self.assertRaisesRegex(BoardError, "cannot read the comment file"):
            board.cmd_set(self.config, "VEN-2", comment_file=self.dir / "missing.md")
        with self.assertRaisesRegex(BoardError, "empty"):
            board.cmd_set(self.config, "VEN-2", comment="  ")

    def test_several_fields_and_a_comment_are_one_commit_and_the_row_is_the_new_one(self):
        out = board.cmd_set(self.config, "VEN-2", status="Review", pr=PR, comment_file=self.file("done"))
        self.assertEqual(out["changed"], ["status", "pr", "comment"])
        self.assertEqual((out["row"]["status"], out["row"]["pr"]), ("Review", PR))
        self.assertEqual(self.log()[0], "VEN-2: status Review, pr, comment [human]")
        self.assertEqual(len(self.log()), 2)

    def test_an_epic_takes_status_comment_and_the_human_fields_except_the_task_ones(self):
        out = board.cmd_set(self.config, "VEN-1", status="Blocked", comment="why", title="Renamed", priority="P2",
                            repo=OTHER, phase="Phase B", body_file=self.file("new goal text"))
        self.assertEqual(out["changed"], ["status", "title", "body", "priority", "repo", "phase", "comment"])
        epic = self.find("VEN-1")
        self.assertEqual((epic.status, epic.title, epic.priority, epic.repo, epic.phase, epic.body),
                         ("Blocked", "Renamed", "P2", OTHER, "Phase B", "new goal text"))
        for argument, value in (("executor", "Human"), ("pr", PR), ("zone", "api"), ("depends_on", "VEN-2")):
            with self.subTest(argument), self.assertRaisesRegex(BoardError, "is an epic"):
                board.cmd_set(self.config, "VEN-1", **{argument: value})
        with self.assertRaisesRegex(BoardError, "is a task"):
            board.cmd_set(self.config, "VEN-2", phase="x")

    def test_bad_values(self):
        for argument, value in (("status", "Doing"), ("executor", "Bob"), ("pr", "http://x"), ("priority", "P7"),
                                ("repo", "norepo"), ("zone", "nope"), ("depends_on", "VEN-77"),
                                ("depends_on", "VEN-2"), ("title", ""), ("title", "a\nb"), ("title", f"t {SECRET}"),
                                ("title", "a\x0bb")):
            with self.subTest(f"{argument}={value}"), self.assertRaises(BoardError):
                board.cmd_set(self.config, "VEN-2", **{argument: value})
        with self.assertRaisesRegex(BoardError, "marker"):
            board.cmd_set(self.config, "VEN-2", body_file=self.file(f"x\n{board.TASK_MARK}"))
        with self.assertRaisesRegex(BoardError, "secret"):
            board.cmd_set(self.config, "VEN-2", body_file=self.file(f"x {SECRET}"))
        with self.assertRaisesRegex(BoardError, "VEN-99 is not on the board"):
            board.cmd_set(self.config, "VEN-99", status="Done")
        self.assertEqual(len(self.log()), 1)

    def test_a_comment_is_redacted_and_a_title_or_body_with_a_secret_is_refused(self):
        board.cmd_set(self.config, "VEN-2", comment=f"the token was {SECRET}, rotate it")
        self.assertEqual(self.find("VEN-2").comments[0].text, "the token was [redacted], rotate it")
        self.assertNotIn(SECRET, "".join(p.read_text() for p in board.board_dir().glob("*.md")))
        with self.assertRaisesRegex(BoardError, "secret"):
            board.cmd_set(self.config, "VEN-2", title=f"leak {SECRET}")

    def test_a_marker_line_in_a_comment_writes_the_status_and_the_comment_and_the_board_loads(self):
        before = len(self.find("VEN-1").tasks)
        out = board.cmd_set(self.config, "VEN-2", status="Blocked", comment=board.TASK_MARK)
        self.assertEqual(out["changed"], ["status", "comment"])
        self.assertEqual(self.find("VEN-2").status, "Blocked")
        self.assertEqual(self.find("VEN-2").comments[0].text, f" {board.TASK_MARK}")
        self.assertEqual(len(self.find("VEN-1").tasks), before)
        self.assertEqual(len(board.cmd_list(self.config)["rows"]), 4)

    def test_a_carriage_return_cannot_smuggle_a_marker_into_a_comment(self):
        before = [(t.ref, t.status) for t in self.find("VEN-1").tasks]
        board.cmd_set(self.config, "VEN-2", comment=f"x\r{board.TASK_MARK}")
        board.cmd_set(self.config, "VEN-2", comment=f"y\r\n{board.BODY_MARK}\u2028{board.COMMENT_MARK}")
        self.assertEqual([(t.ref, t.status) for t in self.find("VEN-1").tasks], before)
        self.assertEqual(self.find("VEN-2").comments[0].text, f"x {board.TASK_MARK}")
        self.assertEqual(self.find("VEN-2").comments[1].text, f"y\n{board.BODY_MARK} {board.COMMENT_MARK}")
        raw = (board.board_dir() / self.epics()[0].file).read_bytes()
        self.assertEqual(raw.count(b"\r"), 0)

    def test_the_lead_may_not_change_the_human_fields(self):
        before = self.log()
        calls = {"title": "x", "body_file": self.file("x"), "priority": "P0", "zone": "api", "depends_on": "VEN-3",
                 "repo": OTHER, "phase": "p"}
        with self.as_lead():
            for argument, value in calls.items():
                for ref in ("VEN-2", "VEN-1"):
                    with self.subTest(f"{argument} {ref}"):
                        out = board.cmd_set(self.config, ref, status="Blocked", **{argument: value})
                        self.assertEqual((out["ok"], out["reason"]), (False, "human_only"))
                        self.assertIn(argument.replace("_file", "").replace("_", "-"), out["detail"])
        self.assertEqual(self.log(), before)
        self.assertEqual(self.find("VEN-2").status, "Ready")  # not even the status next to the refused field

    def test_the_lead_may_not_move_a_backlog_row_or_hand_a_task_to_claude_code(self):
        before = self.log()
        with self.as_lead():
            for status in ("Ready", "In progress", "Done", "Blocked"):
                with self.subTest(status):
                    out = board.cmd_set(self.config, "VEN-3", status=status)
                    self.assertEqual((out["ok"], out["reason"]), (False, "human_only"))
            out = board.cmd_set(self.config, "VEN-2", executor="Claude Code")
            self.assertEqual((out["ok"], out["reason"]), (False, "human_only"))
            out = board.cmd_set(self.config, "VEN-3", executor="Claude Code", status="Backlog")
            self.assertEqual(out["reason"], "human_only")
        self.assertEqual(self.log(), before)
        self.assertEqual(self.find("VEN-3").status, "Backlog")

    def test_the_lead_may_hand_a_task_to_the_orchestrator_like_to_a_human(self):
        with self.as_lead():
            out = board.cmd_set(self.config, "VEN-2", executor="Orchestrator", comment="sensitive")
            self.assertEqual(out["changed"], ["executor", "comment"])
        self.assertEqual(self.find("VEN-2").executor, "Orchestrator")
        self.assertEqual(self.find("VEN-2").comments[-1].author, "lead")

    def test_the_lead_may_not_take_a_task_off_the_operators_list(self):
        with self.as_lead():
            board.cmd_set(self.config, "VEN-2", executor="Human")
            before = self.log()
            for executor in ("Orchestrator", "Claude Code"):
                with self.subTest(executor):
                    out = board.cmd_set(self.config, "VEN-2", executor=executor, comment="mine now")
                    self.assertEqual((out["ok"], out["reason"]), (False, "human_only"))
            self.assertEqual(board.cmd_set(self.config, "VEN-2", executor="Human", comment="still")["changed"],
                             ["comment"])  # the same executor is no move
        self.assertEqual(self.find("VEN-2").executor, "Human")
        self.assertEqual(len(self.log()), len(before) + 1)  # only that comment
        out = board.cmd_set(self.config, "VEN-2", executor="Orchestrator")  # the operator may
        self.assertEqual(out["changed"], ["executor"])

    def test_what_the_lead_may_do(self):
        with self.as_lead():
            self.assertEqual(board.cmd_set(self.config, "VEN-2", status="In progress")["changed"], ["status"])
            self.assertEqual(board.cmd_set(self.config, "VEN-2", pr=PR, status="Review")["changed"], ["status", "pr"])
            self.assertEqual(board.cmd_set(self.config, "VEN-2", executor="Human", comment="hand-off")["changed"],
                             ["executor", "comment"])
            self.assertEqual(board.cmd_set(self.config, "VEN-3", status="Backlog")["changed"], [])  # no change at all
            self.assertEqual(board.cmd_set(self.config, "VEN-1", status="Blocked", comment="why")["changed"],
                             ["status", "comment"])
            self.assertEqual(board.cmd_set(self.config, "VEN-4", status="Done", comment="merged")["changed"],
                             ["status", "comment"])
        self.assertEqual(self.find("VEN-2").comments[0].author, "lead")

    def test_new_and_task_are_refused_for_the_lead(self):
        before = self.log()
        with self.as_lead():
            for out in (board.cmd_new(self.config, "goal", REPO, "G", self.file("g")),
                        board.cmd_task(self.config, "VEN-1", "T", self.file("t")),
                        board.cmd_zones(self.config, "api"), board.cmd_init(self.config, 5)):
                self.assertEqual((out["ok"], out["reason"]), (False, "human_only"))
        self.assertEqual(self.log(), before)

    def test_an_unset_or_empty_role_is_the_operator_and_any_other_value_than_lead_may_not_write(self):
        with mock.patch.dict(os.environ, {"VENTURE_ROLE": ""}):
            self.assertEqual(board.cmd_set(self.config, "VEN-2", title="by nobody")["changed"], ["title"])
        before = self.log()
        for role in ("worker", "human", "Lead"):
            with self.subTest(role), mock.patch.dict(os.environ, {"VENTURE_ROLE": role}):
                for out in (board.cmd_set(self.config, "VEN-2", comment="x"),
                            board.cmd_set(self.config, "VEN-2", title=f"by {role}"), board.cmd_close_goals(self.config),
                            board.cmd_new(self.config, "goal", REPO, "G", self.file("g")),
                            board.cmd_task(self.config, "VEN-1", "T", self.file("t")), board.cmd_zones(self.config, "api"),
                            board.cmd_init(self.config, 5)):
                    self.assertEqual((out["ok"], out["reason"]), (False, "role"))
                    self.assertIn(role, out["detail"])
                self.assertEqual(len(board.cmd_list(self.config)["rows"]), 4)  # a read is still fine
                self.assertEqual(board.cmd_zones(self.config), {"zones": ["api", "db"]})
        self.assertEqual(self.log(), before)
        self.assertEqual(self.find("VEN-2").title, "by nobody")

    def test_a_title_that_breaks_the_finding_prefix_rule_is_refused_in_both_directions(self):
        board.FileBoard().create_page(
            {board_schema.PROP_TITLE: {"title": [{"text": {"content": f"{board_schema.FINDING_PREFIX} a flaw"}}]},
             board_schema.PROP_STATUS: {"status": {"name": "Backlog"}},
             board_schema.PROP_ASSIGNEE: {"select": {"name": board_schema.PLANNER}}, board_schema.PROP_REPO: {"select": {"name": REPO}}}, [])
        finding = next(epic.ref for epic in self.epics() if epic.kind == "finding")
        before = self.log()
        out = board.cmd_set(self.config, "VEN-1", title=f"{board_schema.FINDING_PREFIX} renamed goal")
        self.assertEqual((out["ok"], out["reason"]), (False, "finding_title"))
        out = board.cmd_set(self.config, finding, title="A flaw without the prefix")
        self.assertEqual((out["ok"], out["reason"]), (False, "finding_title"))
        self.assertEqual(self.log(), before)
        self.assertEqual(board.cmd_set(self.config, "VEN-1", title="Renamed goal")["changed"], ["title"])
        self.assertEqual(board.cmd_set(self.config, finding, title=f"{board_schema.FINDING_PREFIX} renamed")["changed"], ["title"])
        self.assertEqual(board.cmd_set(self.config, "VEN-2", title=f"{board_schema.FINDING_PREFIX} a task")["changed"], ["title"])

    def test_a_dependency_cycle_is_refused_naming_it_and_nothing_is_written(self):
        board.cmd_set(self.config, "VEN-2", depends_on="VEN-3")
        with self.assertRaisesRegex(BoardError, "cycle: VEN-3 -> VEN-2 -> VEN-3"):
            board.cmd_set(self.config, "VEN-3", depends_on="VEN-2")
        board.cmd_set(self.config, "VEN-3", depends_on="VEN-4")
        before = self.log()
        with self.assertRaisesRegex(BoardError, "cycle: VEN-4 -> VEN-2 -> VEN-3 -> VEN-4"):
            board.cmd_set(self.config, "VEN-4", depends_on="VEN-2", comment="never")
        self.assertEqual(self.find("VEN-3").depends_on, ["VEN-4"])
        self.assertEqual((self.find("VEN-4").depends_on, self.find("VEN-4").comments), ([], []))
        self.assertEqual(self.log(), before)
        self.assertEqual(board.cmd_set(self.config, "VEN-2", depends_on="VEN-3, VEN-4")["changed"], ["depends-on"])


class CreateTest(BoardTestBase):
    def setUp(self):
        super().setUp()
        board.cmd_init(self.config, 1)
        board.cmd_zones(self.config, "api, db")

    def test_new_goal_and_feature(self):
        goal = board.cmd_new(self.config, "goal", REPO, "  The goal  ", self.file("Goal text\n\n"), priority="P1",
                             phase="MVP")
        feature = board.cmd_new(self.config, "feature", "", "Loose tasks", self.file(""))
        self.assertEqual((goal["ref"], feature["ref"]), ("VEN-1", "VEN-2"))
        self.assertEqual(goal["file"], str(board.board_dir() / "VEN-1-the-goal.md"))
        self.assertTrue(Path(goal["file"]).is_file())
        epic, loose = self.epics()
        self.assertEqual((epic.kind, epic.status, epic.title, epic.repo, epic.priority, epic.phase, epic.author,
                          epic.body), ("goal", "Ready", "The goal", REPO, "P1", "MVP", "human", "Goal text"))
        self.assertEqual((loose.kind, loose.status, loose.repo, loose.author), ("feature", "In progress", "", "human"))
        self.assertTrue(board.TIME_RE.fullmatch(epic.created))

    def test_new_refusals(self):
        out = board.cmd_new(self.config, "goal", REPO, "Finding: sneaky", self.file("x"))
        self.assertEqual((out["ok"], out["reason"]), (False, "finding_title"))
        out = board.cmd_new(self.config, "feature", REPO, "Finding: allowed on a feature", self.file("x"))
        self.assertEqual(out["ref"], "VEN-1")
        for kwargs in ({"kind": "finding"}, {"kind": "task"}, {"title": ""}, {"title": "a\nb"}, {"title": f"t {SECRET}"},
                       {"repo": "norepo"}, {"repo": ""}, {"priority": "P9"}):
            with self.subTest(kwargs), self.assertRaises(BoardError):
                board.cmd_new(self.config, **{"kind": "goal", "repo": REPO, "title": "T", "body_file": self.file("x"),
                                              **kwargs})
        with self.assertRaisesRegex(BoardError, "marker"):
            board.cmd_new(self.config, "goal", REPO, "T", self.file(board.BODY_MARK))
        with self.assertRaisesRegex(BoardError, "secret"):
            board.cmd_new(self.config, "goal", REPO, "T", self.file(f"x {SECRET}"))
        with self.assertRaisesRegex(BoardError, "cannot read the body file"):
            board.cmd_new(self.config, "goal", REPO, "T", self.dir / "missing")
        (self.dir / "bad.md").write_bytes(b"\xff")
        with self.assertRaisesRegex(BoardError, "cannot read the body file"):
            board.cmd_new(self.config, "goal", REPO, "T", self.dir / "bad.md")
        self.assertEqual([epic.ref for epic in self.epics()], ["VEN-1"])
        self.assertEqual(self.meta()["next_id"], 2)  # refused calls spent no number

    def test_task(self):
        board.cmd_new(self.config, "goal", REPO, "Goal", self.file("g"))
        out = board.cmd_task(self.config, "VEN-1", "A task", self.file("Do it"), priority="P2", zone="api, db")
        self.assertEqual(out["ref"], "VEN-2")
        self.assertEqual(out["file"], str(board.board_dir() / "VEN-1-goal.md"))
        item = self.find("VEN-2")
        self.assertEqual((item.status, item.executor, item.author, item.repo, item.priority, item.zone, item.body),
                         ("Ready", "Claude Code", "human", REPO, "P2", ["api", "db"], "Do it"))
        board.cmd_task(self.config, "VEN-1", "Held", self.file("x"), repo=OTHER, depends_on="VEN-2", status="Backlog")
        held = self.find("VEN-3")
        self.assertEqual((held.status, held.repo, held.depends_on), ("Backlog", OTHER, ["VEN-2"]))

    def test_task_refusals(self):
        board.cmd_new(self.config, "goal", REPO, "Goal", self.file("g"))
        board.cmd_new(self.config, "feature", "", "Loose", self.file("g"))
        board.cmd_task(self.config, "VEN-1", "A", self.file("x"))
        for kwargs, epic in (({"status": "Done"}, "VEN-1"), ({"status": "In progress"}, "VEN-1"),
                             ({"title": ""}, "VEN-1"), ({"zone": "nope"}, "VEN-1"), ({"depends_on": "VEN-99"}, "VEN-1"),
                             ({}, "VEN-2"),  # a feature has no repo to inherit
                             ({}, "VEN-99"), ({}, "VEN-3")):  # a missing epic; a task
            with self.subTest(f"{kwargs} {epic}"), self.assertRaises(BoardError):
                board.cmd_task(self.config, epic, **{"title": "T", "body_file": self.file("x"), **kwargs})
        self.assertEqual(board.cmd_task(self.config, "VEN-2", "ok", self.file("x"), repo=REPO)["ref"], "VEN-4")

    def test_zones(self):
        self.assertEqual(board.cmd_zones(self.config), {"zones": ["api", "db"]})
        board.cmd_new(self.config, "goal", REPO, "Goal", self.file("g"))
        board.cmd_task(self.config, "VEN-1", "A", self.file("x"), zone="api")
        out = board.cmd_zones(self.config, "db, ui")
        self.assertEqual((out["ok"], out["reason"]), (False, "zone_in_use"))
        self.assertIn("api", out["detail"])
        self.assertEqual(self.meta()["zones"], ["api", "db"])
        self.assertEqual(board.cmd_zones(self.config, "ui, api"), {"zones": ["ui", "api"]})
        self.assertEqual(self.meta()["zones"], ["ui", "api"])
        self.assertEqual(self.log()[0], "zones: set ui, api [human]")
        board.cmd_set(self.config, "VEN-2", zone="")
        for text in ("a, a", "a\nb"):
            with self.subTest(text), self.assertRaises(BoardError):
                board.cmd_zones(self.config, text)
        self.assertEqual(self.meta()["zones"], ["ui", "api"])
        self.assertEqual(board.cmd_zones(self.config, ""), {"zones": []})
        self.assertEqual(board.cmd_zones(self.config), {"zones": []})
        with self.as_lead():
            self.assertEqual(board.cmd_zones(self.config), {"zones": []})  # reading is for anyone


class NoticeTest(BoardTestBase):
    def test_a_notice_appends_a_line_and_commits(self):
        board.cmd_init(self.config, 1)
        self.assertTrue(board.notice("update: rolled back"))
        self.assertTrue(board.notice(f"second\nline with {SECRET}\x0b done"))
        text = (board.board_dir() / "notices.md").read_text(encoding="utf-8")
        first, second = text.splitlines()
        self.assertRegex(first, r"^- \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00 · update: rolled back$")
        self.assertTrue(second.endswith("· second line with [redacted] done"))
        self.assertEqual(self.log()[:2], ["notices: a line added [human]"] * 2)
        self.assertEqual(git(board.board_dir(), "status", "--porcelain"), "")
        self.assertEqual(len(self.epics()), 0)  # notices.md is never parsed

    def test_with_no_board_it_returns_false_and_creates_nothing(self):
        self.assertFalse(board.notice("nobody reads this"))
        self.assertFalse(board.board_dir().exists())
        board.board_dir().mkdir(parents=True)  # a directory with no meta.json is no board either
        self.assertFalse(board.notice("still no"))
        self.assertEqual(list(board.board_dir().iterdir()), [])

    def test_with_a_broken_board_it_returns_false(self):
        board.cmd_init(self.config, 1)
        self.put("meta.json", "{")
        self.assertFalse(board.notice("x"))
        self.assertFalse((board.board_dir() / "notices.md").exists())

    def test_an_os_error_returns_false(self):
        board.cmd_init(self.config, 1)
        with mock.patch.object(os, "replace", side_effect=OSError("read-only")):
            self.assertFalse(board.notice("x"))


# --- FileBoard ----------------------------------------------------------------------------------------------------

def written(**props):
    """Properties in the write form that board_schema.prop_value and copy_value make."""
    text = lambda content: [{"type": "text", "text": {"content": content}}]  # noqa: E731
    forms = {"Task": lambda v: {"title": text(v)}, "Status": lambda v: {"status": {"name": v}},
             "Unknown": lambda v: {"rich_text": text(v)}, "PR": lambda v: {"rich_text": text(v)},
             "Assignee": lambda v: {"select": {"name": v}}, "Priority": lambda v: {"select": {"name": v}},
             "Repo": lambda v: {"select": {"name": v} if v else None}, "Goal": lambda v: {"rich_text": text(v)},
             "Depends on": lambda v: {"rich_text": text(v)}, "Phase": lambda v: {"rich_text": text(v)},
             "Zone": lambda v: {"multi_select": [{"name": n} for n in v]}}
    return {name: forms[name](value) for name, value in props.items()}


def blocks(text):
    return board_schema.text_blocks(text)


class FileBoardTest(BoardTestBase):
    def setUp(self):
        super().setUp()
        make_board([
            mk_epic(1, "goal", "Goal", "Ready", priority="P1", phase="Phase A", author="human", body="Make X work",
                    tasks=[mk_task(2, "Done task", "Done", zone=["api"], author="planner", minutes=2),
                           mk_task(3, "Held", "Backlog", "Claude Code", "", OTHER, ["api", "db"], depends=[2], author="import",
                                   minutes=3, body="## What to do\nx")]),
            mk_epic(4, "finding", "Finding: leak", "Backlog", priority="", author="lead", body="Details"),
            mk_epic(5, "feature", "Loose", "In progress", repo="", author="import", tasks=[mk_task(6, "Loose task")]),
            mk_epic(7, "goal", "Planner goal", "Ready", author="planner"),
        ])
        self.fb = board.FileBoard()

    def test_rows_are_schema_rows_one_per_task_and_per_goal_or_finding(self):
        rows = self.fb.rows()
        self.assertTrue(all(isinstance(row, board_schema._Row) for row in rows))
        self.assertEqual([row.ref for row in rows], ["VEN-1", "VEN-2", "VEN-3", "VEN-4", "VEN-6", "VEN-7"])  # no feature header
        by_ref = {row.ref: row for row in rows}
        self.assertEqual((by_ref["VEN-1"].assignee, by_ref["VEN-1"].goal, by_ref["VEN-1"].status),
                         (board_schema.PLANNER, "", "Ready"))
        held = by_ref["VEN-3"]
        self.assertEqual((held.title, held.status, held.assignee, held.priority, held.depends, held.repo, held.zone,
                          held.goal, held.page_id, held.created), ("Held", "Backlog", "Claude Code", "", "VEN-2", OTHER,
                                                                   "api, db", "VEN-1", "VEN-3", at(3)))
        self.assertEqual(by_ref["VEN-6"].goal, "VEN-5")

    def test_schema_passes_the_planner_preflight_and_names_the_zones(self):
        schema = self.fb.schema()
        planner.preflight(schema)
        self.assertEqual(planner._options(schema["Zone"]), ["api", "db"])
        self.assertEqual(schema["Zone"]["type"], "multi_select")
        self.assertEqual(schema["Goal"]["type"], "rich_text")
        self.assertEqual(planner._options(schema["Assignee"]), ["Claude Code", "Planner", "Human"])
        self.assertEqual(planner._options(schema["Status"]), list(board.STATUSES))
        self.assertEqual(planner._options(schema["Priority"]), ["P0", "P1", "P2"])
        self.assertEqual(schema["ID"]["type"], "unique_id")

    def test_empty_zones_fail_the_preflight(self):
        for epic in self.epics():
            for item in epic.tasks:
                board.cmd_set(self.config, item.ref, zone="")
        board.cmd_zones(self.config, "")
        with self.assertRaisesRegex(lead.LeadError, "'Zone' has no options"):
            planner.preflight(self.fb.schema())

    def test_page_is_the_read_form_and_schema_row_round_trips_it(self):
        page = self.fb.page("VEN-3")
        self.assertEqual((page["id"], page["url"], page["created_time"], page["created_by"]),
                         ("VEN-3", "", at(3), {"id": "human"}))
        props = page["properties"]
        self.assertEqual(props["ID"], {"type": "unique_id", "unique_id": {"prefix": "VEN", "number": 3}})
        self.assertEqual(props["Task"], {"type": "title", "title": [{"plain_text": "Held"}]})
        self.assertEqual(props["Status"], {"type": "status", "status": {"name": "Backlog"}})
        self.assertEqual(props["Assignee"], {"type": "select", "select": {"name": "Claude Code"}})
        self.assertEqual(props["Priority"], {"type": "select", "select": None})
        self.assertEqual(props["Repo"], {"type": "select", "select": {"name": OTHER}})
        self.assertEqual(props["Depends on"], {"type": "rich_text", "rich_text": [{"plain_text": "VEN-2"}]})
        self.assertEqual(props["Zone"], {"type": "multi_select", "multi_select": [{"name": "api"}, {"name": "db"}]})
        self.assertEqual(props["Goal"], {"type": "rich_text", "rich_text": [{"plain_text": "VEN-1"}]})
        self.assertEqual(props["Phase"], {"type": "rich_text", "rich_text": [{"plain_text": "Phase A"}]})  # the epic's
        row = board_schema._row(page)
        self.assertEqual((row.ref, row.title, row.status, row.assignee, row.priority, row.depends, row.repo, row.zone,
                          row.goal, row.created, row.created_by_id),
                         ("VEN-3", "Held", "Backlog", "Claude Code", "", "VEN-2", OTHER, "api, db", "VEN-1", at(3), "human"))
        goal = self.fb.page("VEN-1")
        self.assertEqual(goal["properties"]["Assignee"], {"type": "select", "select": {"name": "Planner"}})
        self.assertEqual(goal["properties"]["Goal"], {"type": "rich_text", "rich_text": []})
        self.assertEqual(goal["properties"]["Depends on"], {"type": "rich_text", "rich_text": []})
        self.assertEqual(goal["properties"]["Zone"], {"type": "multi_select", "multi_select": []})
        empty = self.fb.page("VEN-4")["properties"]
        self.assertEqual((empty["Phase"], empty["Priority"]), ({"type": "rich_text", "rich_text": []},
                                                                {"type": "select", "select": None}))
        with self.assertRaisesRegex(BoardError, "VEN-99 is not on the board"):
            self.fb.page("VEN-99")

    def test_the_copy_value_the_planner_uses_reads_the_pages_repo_and_phase(self):
        props = self.fb.page("VEN-1")["properties"]
        self.assertEqual(board_schema.copy_value(props["Repo"]), {"select": {"name": REPO}})
        self.assertEqual(board_schema.copy_value(props["Phase"]), {"rich_text": [{"type": "text", "text": {"content": "Phase A"}}]})
        self.assertEqual(board_schema.copy_value(self.fb.page("VEN-4")["properties"]["Priority"]), {"select": None})

    def test_created_by_follows_the_author(self):
        got = {ref: self.fb.page(ref)["created_by"]["id"] for ref in ("VEN-1", "VEN-2", "VEN-3", "VEN-4", "VEN-7")}
        self.assertEqual(got, {"VEN-1": "human", "VEN-2": "venture", "VEN-3": "human", "VEN-4": "venture",
                               "VEN-7": "venture"})

    def test_me_makes_the_planner_call_a_human_goal_a_goal_and_a_planner_goal_nothing(self):
        self.assertEqual(self.fb.me(), "venture")
        human = board_schema._row(self.fb.page("VEN-1"))
        machine = board_schema._row(self.fb.page("VEN-7"))
        self.assertEqual(planner._kind(human, self.fb.me()), "goal")
        self.assertIsNone(planner._kind(machine, self.fb.me()))
        self.assertEqual(planner._kind(board_schema._row(self.fb.page("VEN-4")), self.fb.me()), "finding")

    def test_page_markdown_is_the_body(self):
        self.assertEqual(self.fb.page_markdown("VEN-1"), "Make X work")
        self.assertEqual(self.fb.page_markdown("VEN-3"), "## What to do\nx")
        self.assertEqual(self.fb.page_markdown("VEN-7"), "")
        with self.assertRaises(BoardError):
            self.fb.page_markdown("VEN-99")

    def test_create_page_with_a_goal_makes_a_task_in_that_goals_file(self):
        props = written(**{"Task": "New task", "Status": "Ready", "Assignee": "Claude Code", "Priority": "P2",
                           "Goal": "VEN-1", "Zone": ["api", "db"], "Repo": REPO, "Phase": "Phase A",
                           "Depends on": "VEN-2, VEN-3"})
        page = self.fb.create_page(props, blocks("## What to do\nspec\n\n## Done when\ndone"))
        self.assertEqual(page["id"], "VEN-100")
        row = board_schema._row(page)
        self.assertEqual((row.ref, row.goal, row.title, row.depends, row.repo, row.zone, row.status, row.created_by_id),
                         ("VEN-100", "VEN-1", "New task", "VEN-2, VEN-3", REPO, "api, db", "Ready", "venture"))
        item = self.find("VEN-100")
        self.assertEqual((item.author, item.executor, item.priority, item.pr), ("planner", "Claude Code", "P2", ""))
        self.assertEqual(item.body, "## What to do\nspec\n## Done when\ndone")
        self.assertIn("VEN-100", [t.ref for t in self.find("VEN-1").tasks])
        self.assertEqual(self.log()[0], "VEN-100: created in VEN-1 [planner]")
        self.assertEqual(self.meta()["next_id"], 101)

    def test_create_page_copies_an_empty_repo_and_phase_as_planner_does_for_a_feature_epic(self):
        props = written(**{"Task": "In a feature", "Status": "Backlog", "Assignee": "Claude Code", "Priority": "P1",
                           "Goal": "VEN-5", "Repo": REPO, "Phase": ""})
        self.assertEqual(self.fb.create_page(props, blocks("x"))["id"], "VEN-100")

    def test_create_page_with_finding_properties_makes_a_finding_epic(self):
        props = written(**{"Task": "Finding: new leak", "Status": "Backlog", "Assignee": "Planner", "Repo": REPO})
        page = self.fb.create_page(props, blocks("The essence.\n\n- and a link\n## head"))
        self.assertEqual(page["id"], "VEN-100")
        row = board_schema._row(page)
        self.assertEqual((row.title, row.status, row.assignee, row.repo, row.goal), ("Finding: new leak", "Backlog",
                                                                                      "Planner", REPO, ""))
        epic = self.find("VEN-100")
        self.assertEqual((epic.kind, epic.author, epic.priority, epic.phase), ("finding", "lead", "", ""))
        self.assertEqual(epic.body, "The essence.\n- and a link\n## head")
        self.assertEqual(self.log()[0], "VEN-100: new finding [lead]")
        self.assertTrue((board.board_dir() / "VEN-100-finding-new-leak.md").is_file())

    def test_create_page_refuses_everything_else(self):
        good = {"Task": "T", "Status": "Ready", "Assignee": "Claude Code", "Priority": "P1", "Repo": REPO}
        cases = [
            ({**good, "Goal": "VEN-1", "Unknown": "x"}, "unknown properties"),
            ({**good, "Goal": "VEN-1", "PR": "x"}, "unknown properties"),
            (good, "needs 'Goal'"),  # no goal and not a finding
            ({"Task": "Finding: x", "Status": "Backlog", "Assignee": "Claude Code", "Repo": REPO}, "needs 'Goal'"),
            ({"Task": "Not a finding", "Status": "Backlog", "Assignee": "Planner", "Repo": REPO}, "needs 'Goal'"),
            ({"Task": "Finding: x", "Status": "Backlog", "Assignee": "Planner", "Repo": REPO,
              "Priority": "P1"}, "needs 'Goal'"),
            ({**good, "Goal": "VEN-99"}, "not on the board"), ({**good, "Goal": "VEN-2"}, "is a task"),
            ({**good, "Goal": "VEN-1", "Assignee": "Planner"}, "executor"),
            ({**good, "Goal": "VEN-1", "Status": "Done?"}, "status"), ({**good, "Goal": "VEN-1", "Task": ""}, "title"),
            ({**good, "Goal": "VEN-1", "Zone": ["nope"]}, "zone"), ({**good, "Goal": "VEN-1", "Repo": ""}, "no repo"),
            ({**good, "Goal": "VEN-1", "Depends on": "VEN-99"}, "VEN-99"),
            ({**good, "Goal": "VEN-1", "Priority": "P7"}, "priority"),
        ]
        before = self.log()
        for properties, message in cases:
            with self.subTest(message), self.assertRaisesRegex(BoardError, message):
                self.fb.create_page(written(**properties), blocks("x"))
        self.assertEqual(self.log(), before)
        self.assertEqual(self.meta()["next_id"], 100 + 0)  # nothing was written, so no number was spent

    def test_create_page_refuses_a_property_or_block_it_cannot_read(self):
        with self.assertRaisesRegex(BoardError, "relation"):
            self.fb.create_page({"Goal": {"relation": [{"id": "x"}]}}, [])
        with self.assertRaises(BoardError):
            self.fb.create_page({"Task": {"title": "not a list"}}, [])
        with self.assertRaises(BoardError):
            self.fb.create_page({"Task": {"title": [], "extra": 1}}, [])
        with self.assertRaisesRegex(BoardError, "numbered_list_item"):
            self.fb.create_page(written(**{"Task": "T", "Goal": "VEN-1"}), [{"type": "numbered_list_item"}])
        with self.assertRaises(BoardError):
            self.fb.create_page(written(**{"Task": "T", "Goal": "VEN-1"}), [{"type": "paragraph", "paragraph": {}}])

    def test_written_and_blocks_text_readers(self):
        text = lambda content: [{"type": "text", "text": {"content": content}}]  # noqa: E731
        self.assertEqual(board._written({"title": text("a") + text("b")}), "ab")
        self.assertEqual(board._written({"rich_text": []}), "")
        self.assertEqual(board._written({"select": {"name": "P1"}}), "P1")
        self.assertEqual(board._written({"select": None}), "")
        self.assertEqual(board._written({"status": {"name": "Ready"}}), "Ready")
        self.assertEqual(board._written({"multi_select": [{"name": "a"}, {"name": "b"}]}), "a, b")
        self.assertEqual(board._written({"multi_select": []}), "")
        for bad in ({"relation": []}, {"url": "x"}, {}, "x"):
            with self.subTest(bad), self.assertRaises(BoardError):
                board._written(bad)
        self.assertEqual(board._blocks_text(board_schema.text_blocks("## H\n- item\ntext\n\n  indented  ")),
                         "## H\n- item\ntext\nindented")
        self.assertEqual(board._blocks_text([]), "")

    def test_comment_appends_a_planner_comment_redacted(self):
        self.fb.comment("VEN-1", f"The planner created tasks: VEN-9 {SECRET}")
        comment = self.find("VEN-1").comments[0]
        self.assertEqual((comment.author, comment.text), ("planner", "The planner created tasks: VEN-9 [redacted]"))
        self.assertEqual(self.log()[0], "VEN-1: comment [planner]")
        self.fb.comment("VEN-3", "on a task")
        self.assertEqual(self.find("VEN-3").comments[0].text, "on a task")
        for ref, text in (("VEN-99", "x"), ("VEN-1", " ")):
            with self.subTest(ref), self.assertRaises(BoardError):
                self.fb.comment(ref, text)

    def test_comment_with_a_marker_line_keeps_the_board_loadable(self):
        self.fb.comment("VEN-1", f"plan failed:\n{board.TASK_MARK}")
        self.assertEqual(len(self.find("VEN-1").tasks), 2)

    def test_set_status(self):
        self.fb.set_status("VEN-1", "In progress")
        self.assertEqual(self.find("VEN-1").status, "In progress")
        self.assertEqual(self.log()[0], "VEN-1: status In progress [planner]")
        count = len(self.log())
        self.fb.set_status("VEN-1", "In progress")  # the value it already has
        self.assertEqual(len(self.log()), count)
        self.fb.set_status("VEN-3", "Ready")
        self.assertEqual(self.find("VEN-3").status, "Ready")
        for ref, status in (("VEN-99", "Done"), ("VEN-1", "Finished")):
            with self.subTest(ref), self.assertRaises(BoardError):
                self.fb.set_status(ref, status)

    def test_it_raises_only_board_errors(self):
        with mock.patch.object(os, "replace", side_effect=OSError("disk full")):
            for call in (lambda: self.fb.comment("VEN-1", "x"), lambda: self.fb.set_status("VEN-1", "Done"),
                         lambda: self.fb.create_page(written(**{"Task": "Finding: x", "Status": "Backlog",
                                                                "Assignee": "Planner", "Repo": REPO}), [])):
                with self.assertRaises(BoardError):
                    call()
        with mock.patch.object(Path, "read_bytes", side_effect=OSError("unreadable")):
            for call in (self.fb.rows, self.fb.schema, lambda: self.fb.page("VEN-1"), lambda: self.fb.page_markdown("VEN-1")):
                with self.assertRaises(BoardError):
                    call()
        self.put("meta.json", "{")
        with self.assertRaises(BoardError):
            self.fb.rows()


# --- The planner on a files board ---------------------------------------------------------------------------------

class FilesPlannerBase(PlannerBase):
    """PlannerBase with the files board where it seeds a FakeBoard: the same rows, numbered from VEN-100 on."""

    def seeded(self, board_=None, goal_priority="P1", **kinds):
        make_board([
            mk_epic(1, "goal", "Goal title", "Ready", priority=goal_priority, phase="Phase A", author="human",
                    body="Make X work"),
            mk_epic(2, "feature", "Imported", "In progress", repo="", author="import", tasks=[
                mk_task(3, "Existing task", "Ready", zone=["skills"]), mk_task(4, "Old done task", "Done"),
                mk_task(8, "Other repo task", "Ready", repo=OTHER)]),
        ], zones=planner_zones())
        return board.FileBoard()

    def titles(self, epic):
        return [item.title for item in self.epic(epic).tasks]

    def put(self, name, text):
        (board.board_dir() / name).write_text(text, encoding="utf-8")

    def epic(self, ref):
        with board._read() as (_meta, epics):
            return next(e for e in epics if e.ref == ref)

    def commits(self):
        return git(board.board_dir(), "log", "--format=%s").splitlines()


def planner_zones():
    from orchestrator.tests.test_planner import ZONES
    return ZONES


class PlannerOnFilesTest(FilesPlannerBase):
    def two_tasks(self):
        return [plan_task("Task A", depends_on=[2, "VEN-3"], zone=["orchestrator", "skills"], priority="P1"),
                plan_task("Task B", zone=["skills"], priority="P2", spec="B spec", done_when="B done")]

    def test_a_goal_is_planned_into_its_own_file(self):
        self.queue_run(self.two_tasks())
        result = self.plan()
        self.assertEqual((result["outcome"], result["reason"], result["tasks"]), ("planned", None, ["VEN-101", "VEN-100"]))
        goal = self.epic("VEN-1")
        self.assertEqual([(t.ref, t.title) for t in goal.tasks], [("VEN-100", "Task B"), ("VEN-101", "Task A")])
        self.assertEqual((goal.status, [c.text for c in goal.comments], goal.comments[0].author),
                         ("In progress", ["The planner created tasks: VEN-101, VEN-100"], "planner"))
        b, a = goal.tasks
        self.assertEqual((b.status, b.executor, b.priority, b.repo, b.zone, b.depends_on, b.author),
                         ("Ready", "Claude Code", "P2", REPO, ["skills"], [], "planner"))
        self.assertEqual((a.status, a.zone, a.depends_on, a.repo), ("Ready", ["orchestrator", "skills"], ["VEN-100", "VEN-3"], REPO))
        self.assertEqual(self.commits()[:5], ["VEN-1: status In progress [planner]", "VEN-1: comment [planner]",
                                              "VEN-101: created in VEN-1 [planner]", "VEN-100: created in VEN-1 [planner]",
                                              "test board [import]"])
        self.assertEqual(git(board.board_dir(), "status", "--porcelain"), "")
        self.assertIsNone(self.entry())

    def test_the_file_body_of_a_planned_task_is_the_spec_and_done_when_under_their_headings(self):
        self.queue_run([plan_task("Only", spec="Do the one thing.", done_when="`python3 -m unittest` passes.")])
        self.plan()
        self.assertEqual(self.epic("VEN-1").tasks[0].body,
                         "## What to do\nDo the one thing.\n## Done when\n`python3 -m unittest` passes.")
        from orchestrator import review
        self.assertTrue(review.DONE_RE.search(self.epic("VEN-1").tasks[0].body))

    def test_a_planned_task_carries_the_planned_title_goal_dependencies_and_repo_not_empty_ones(self):
        self.queue_run(self.two_tasks())
        self.plan()
        rows = {row.ref: row for row in self.board.rows()}
        a = rows["VEN-101"]
        self.assertEqual((a.title, a.goal, a.depends, a.repo, a.zone, a.priority, a.assignee),
                         ("Task A", "VEN-1", "VEN-100, VEN-3", REPO, "orchestrator, skills", "P1", "Claude Code"))
        self.assertEqual(rows["VEN-100"].goal, "VEN-1")

    def test_the_planned_tasks_are_ready_work_for_plan_rows_in_dependency_order(self):
        self.queue_run(self.two_tasks())
        self.plan()
        ready = [row["ref"] for row in board.plan_rows()[0]]
        self.assertIn("VEN-100", ready)
        self.assertNotIn("VEN-101", ready)  # it waits for VEN-100 and VEN-3
        self.assertEqual(board.gate_lists()["goals"], [])  # the goal is In progress now

    def test_a_finding_run_makes_backlog_tasks_in_the_findings_file_and_closes_the_finding(self):
        finding = planner.cmd_finding(self.config, REPO, "leaky thing", self.file_in("Details here."), client=self.board)
        ref = finding["ref"]
        self.assertEqual(ref, "VEN-100")
        # a finding made by `venture finding` has no priority, so the planner caps its tasks at P2
        self.queue_run([plan_task("Fix the leak", covers=[ref], priority="P2")],
                       findings=[{"ref": ref, "decision": "task", "reason": "why"}])
        result = self.plan(ref)
        self.assertEqual((result["outcome"], result["tasks"]), ("planned", ["VEN-101"]), result)
        epic = self.epic(ref)
        self.assertEqual((epic.kind, epic.status), ("finding", "Done"))
        self.assertEqual([(t.ref, t.status) for t in epic.tasks], [("VEN-101", "Backlog")])
        self.assertEqual(epic.comments[0].text, "Covered by tasks in Backlog (a human moves them to Ready): VEN-101")
        self.assertEqual(self.epic("VEN-1").status, "Ready")  # an unrelated goal is untouched
        self.assertEqual(self.commits()[:3], [f"{ref}: status Done [planner]", f"{ref}: comment [planner]",
                                              f"VEN-101: created in {ref} [planner]"])

    def test_a_goal_that_already_has_tasks_is_refused_and_set_blocked(self):
        make_extra = self.board.create_page(written(**{"Task": "Earlier", "Status": "Done", "Assignee": "Claude Code",
                                                       "Priority": "P1", "Goal": "VEN-1", "Repo": REPO}), blocks("x"))
        result = self.plan()
        self.assertEqual((result["ok"], result["reason"], result["outcome"]), (False, "already_planned", "Blocked"))
        self.assertIn(make_extra["id"], result["detail"])
        goal = self.epic("VEN-1")
        self.assertEqual(goal.status, "Blocked")
        self.assertIn("already_planned", goal.comments[0].text)
        self.assertEqual(self.calls(), [])

    def test_a_goal_written_by_the_planner_is_not_a_goal_and_is_set_blocked(self):
        with board._transaction("import") as tx:
            epic = Epic("VEN-%d" % tx.meta["next_id"], "goal", "Machine goal", "Ready", REPO, "P1", "", "planner",
                        lead.iso(), "made by the planner")
            tx.meta["next_id"] += 1
            tx.meta_dirty = True
            tx.add_epic(epic)
            tx.note(epic.ref, "seed")
        result = self.plan(epic.ref)
        self.assertEqual((result["ok"], result["reason"], result["outcome"]), (False, "not_a_goal", "Blocked"))
        self.assertEqual(self.epic(epic.ref).status, "Blocked")
        self.assertEqual(self.calls(), [])

    def test_a_ref_that_is_not_on_the_board_is_an_error_before_an_entry(self):
        with self.assertRaisesRegex(lead.LeadError, "VEN-77 is not on the board"):
            self.plan("VEN-77")
        self.assertIsNone(self.entry("VEN-77"))

    def test_venture_finding_files_one_finding_and_dedupes(self):
        first = planner.cmd_finding(self.config, REPO, "leaky thing", self.file_in("The essence and a link."), client=self.board)
        self.assertEqual(first, {"ref": "VEN-100", "created": True})
        again = planner.cmd_finding(self.config, REPO, "Finding: LEAKY thing", self.file_in("other text"), client=self.board)
        self.assertEqual(again, {"ref": "VEN-100", "created": False})
        epic = self.epic("VEN-100")
        self.assertEqual((epic.title, epic.status, epic.repo, epic.author, epic.kind),
                         ("Finding: leaky thing", "Backlog", REPO, "lead", "finding"))
        self.assertEqual(self.commits()[0], "VEN-100: new finding [lead]")
        self.assertEqual(len([c for c in self.commits() if "new finding" in c]), 1)
        other = planner.cmd_finding(self.config, REPO, "another", self.file_in("x"), client=self.board)
        self.assertEqual(other, {"ref": "VEN-101", "created": True})
        with mock.patch.dict(os.environ, {"VENTURE_ROLE": ""}):  # the lead may not move a Backlog row
            board.cmd_set(self.config, "VEN-100", status="Done")  # a closed finding may be filed again
        self.assertEqual(planner.cmd_finding(self.config, REPO, "leaky thing", self.file_in("x"), client=self.board),
                         {"ref": "VEN-102", "created": True})

    def test_a_finding_body_is_the_block_text_of_its_input(self):
        text = "- bullet\n\n## Heading  \n  indented line\n-  two spaces\nplain"
        planner.cmd_finding(self.config, REPO, "shapes", self.file_in(text), client=self.board)
        self.assertEqual(self.epic("VEN-100").body, board._blocks_text(board_schema.text_blocks(text)))
        plain = "The essence of it.\n  a second line, padded  \n\nA link: https://example.com/x"
        planner.cmd_finding(self.config, REPO, "plain", self.file_in(plain), client=self.board)
        self.assertEqual(self.epic("VEN-101").body, "\n".join(line.strip() for line in plain.splitlines() if line.strip()))

    def test_a_finding_in_another_repo_is_a_new_finding(self):
        planner.cmd_finding(self.config, REPO, "same title", self.file_in("x"), client=self.board)
        make_other = planner.cmd_finding(self.config, REPO, "same title", self.file_in("x"), client=self.board)
        self.assertFalse(make_other["created"])

    def test_give_up_with_a_board_that_cannot_write_the_status_returns_write_failed_not_an_error(self):
        self.queue_run([plan_task("A")])
        fb = self.board
        with mock.patch.object(fb, "comment", side_effect=BoardError("board: comment refused")), \
                mock.patch.object(fb, "set_status", side_effect=BoardError("board: status refused")):
            results = [self.plan(board=fb) for _ in range(planner.WRITE_ATTEMPTS)]
        self.assertEqual([r["outcome"] for r in results], ["write_failed"] * planner.WRITE_ATTEMPTS)
        self.assertEqual(results[-1]["attempts"], planner.WRITE_ATTEMPTS)
        self.assertIn("comment refused", results[-1]["reason"])
        self.assertEqual(results[-1]["tasks"], ["VEN-100"])
        self.assertIsNotNone(self.entry())
        self.assertEqual(self.epic("VEN-1").status, "Ready")

    def test_give_up_blocks_the_row_when_the_status_can_be_written_and_the_comment_cannot(self):
        self.queue_run([plan_task("A")])
        fb = self.board
        with mock.patch.object(fb, "comment", side_effect=BoardError("board: comment refused")):
            results = [self.plan(board=fb) for _ in range(planner.WRITE_ATTEMPTS)]
        self.assertEqual(results[-1]["outcome"], "Blocked")
        self.assertEqual(self.epic("VEN-1").status, "Blocked")
        self.assertIsNone(self.entry())

    def test_a_board_error_before_the_entry_exists_is_a_lead_error(self):
        self.put("meta.json", "{")
        with self.assertRaises(lead.LeadError):
            self.plan()

    def test_a_board_write_failure_after_the_models_ran_is_write_failed_and_resumes(self):
        self.queue_run([plan_task("Task 1"), plan_task("Task 2")])
        real = board._write_atomic
        calls = {"n": 0}

        def flaky(directory, name, data):
            calls["n"] += 1
            if calls["n"] == 4:  # the second task: its meta.json write (3) went through, its epic write fails
                raise OSError("disk hiccup")
            return real(directory, name, data)

        with mock.patch.object(board, "_write_atomic", flaky):
            failed = self.plan()
        self.assertEqual((failed["outcome"], failed["ok"], failed["tasks"]), ("write_failed", False, ["VEN-100"]))
        self.assertIn("disk hiccup", failed["reason"])
        result = self.plan()
        self.assertEqual((result["outcome"], result["tasks"]), ("planned", ["VEN-100", "VEN-102"]))  # VEN-101 is a gap
        self.assertEqual(self.titles("VEN-1"), ["Task 1", "Task 2"])
        self.assertEqual(len(self.calls()), 2)  # no new model run

    def file_in(self, text):
        path = self.dir / f"input-{len(list(self.dir.glob('input-*')))}.md"
        path.write_text(text, encoding="utf-8")
        return path

    def entry(self, ref="VEN-1"):
        return (lead.load_registry().get("planners") or {}).get(ref)


class PlannerClientTest(BoardTestBase):
    def test_board_client_is_the_files_board(self):
        self.assertIsInstance(planner.board_client(Config()), board.FileBoard)

    def test_the_planner_catches_schema_and_board_errors(self):
        import inspect
        source = inspect.getsource(planner._give_up)
        self.assertEqual(source.count("(board_schema.SchemaError, board.BoardError)"), 2)

    def test_lead_does_not_import_board_at_the_top(self):
        text = (ROOT / "orchestrator" / "lead.py").read_text(encoding="utf-8")
        self.assertFalse([line for line in text.splitlines() if line.startswith(("import board", "from orchestrator import board"))])


if __name__ == "__main__":
    unittest.main()
