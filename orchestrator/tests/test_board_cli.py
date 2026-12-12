import json
import shutil
import unittest
from unittest import mock

from orchestrator import board, cli as venture_cli, lead
from orchestrator.tests.test_board import PR, REPO, BoardTestBase, make_board, mk_epic, mk_task
from orchestrator.tests.test_cli import run

ROW_KEYS = {"ref", "kind", "epic", "title", "status", "executor", "priority", "repo", "zone", "depends_on", "pr",
            "author", "created", "file"}


class BoardCliBase(BoardTestBase):
    """`venture board ...` through cli.main, on a temp state dir with the default config (backend files)."""

    def setUp(self):
        super().setUp()
        self.env = {"VENTURE_CONFIG": str(self.dir / "missing.toml"), "VENTURE_ENV": str(self.dir / "missing.env")}

    def cli(self, *argv, role=None, command="board"):
        """(exit code, the JSON the command printed or None, stderr)."""
        env = {**self.env, **({"VENTURE_ROLE": role} if role else {})}
        code, out, err = run([command, *argv], env)
        return code, json.loads(out) if out.strip() else None, err

    def refs(self, rows):
        return [r["ref"] for r in rows]


class ReadActionsTest(BoardCliBase):
    def setUp(self):
        super().setUp()
        self.standard()

    def test_list_prints_rows_in_the_order_of_the_board_and_filters_by_exact_match(self):
        code, out, _ = self.cli("list")
        self.assertEqual(code, 0)
        self.assertEqual(self.refs(out["rows"]), ["VEN-1", "VEN-2", "VEN-3", "VEN-4"])
        self.assertEqual(set(out["rows"][1]), ROW_KEYS)
        self.assertEqual(self.refs(self.cli("list", "--status", "Ready")[1]["rows"]), ["VEN-2"])
        self.assertEqual(self.refs(self.cli("list", "--kind", "goal")[1]["rows"]), ["VEN-1"])
        self.assertEqual(self.refs(self.cli("list", "--epic", "VEN-1", "--kind", "task")[1]["rows"]),
                         ["VEN-2", "VEN-3", "VEN-4"])
        self.assertEqual(self.refs(self.cli("list", "--status", "Review", "--executor", "Claude Code", "--repo",
                                            REPO)[1]["rows"]), ["VEN-4"])
        self.assertEqual(self.cli("list", "--status", "Ready", "--repo", "other/repo")[1], {"rows": []})

    def test_show_one_row_an_epic_with_its_tasks_and_full_text(self):
        code, out, _ = self.cli("show", "--ref", "VEN-1")
        self.assertEqual((code, out["tasks"], "body" in out), (0, ["VEN-2", "VEN-3", "VEN-4"], False))
        full = self.cli("show", "--ref", "VEN-2", "--full")[1]
        self.assertEqual((full["body"], full["comments"]), ("Task text", []))
        self.assertEqual(self.cli("show", "--ref", "VEN-4")[1]["pr"], PR)

    def test_spec_writes_the_file_for_the_worker_and_prints_its_path(self):
        code, out, _ = self.cli("spec", "--ref", "VEN-2")
        self.assertEqual((code, out["ref"]), (0, "VEN-2"))
        self.assertEqual(out["spec_file"], str(self.state / "specs" / "VEN-2.md"))
        self.assertEqual((self.state / "specs" / "VEN-2.md").read_text(encoding="utf-8"), "# VEN-2: Task 2\n\nTask text\n")

    def test_an_unknown_ref_is_an_error_with_exit_1(self):
        for argv in (("show", "--ref", "VEN-99"), ("spec", "--ref", "VEN-99"), ("set", "--ref", "VEN-99", "--status", "Done")):
            with self.subTest(argv):
                code, out, _ = self.cli(*argv)
                self.assertEqual(code, 1)
                self.assertIn("VEN-99 is not on the board", out["error"])

    def test_a_broken_board_stops_every_action(self):
        self.put("stray.txt", "x")
        for argv in (("list",), ("show", "--ref", "VEN-1"), ("spec", "--ref", "VEN-2"), ("zones",),
                     ("set", "--ref", "VEN-2", "--status", "Done"), ("close-goals",)):
            with self.subTest(argv):
                code, out, _ = self.cli(*argv)
                self.assertEqual(code, 1)
                self.assertIn("stray.txt: unexpected file", out["error"])

    def test_no_board_is_an_error_that_names_init(self):
        shutil.rmtree(board.board_dir())
        code, out, _ = self.cli("list")
        self.assertEqual(code, 1)
        self.assertIn("venture board init", out["error"])


class WriteActionsTest(BoardCliBase):
    def test_init_zones_new_task_set_close_goals_end_to_end(self):
        code, out, _ = self.cli("init", "--next-id", "50")
        self.assertEqual((code, out), (0, {"dir": str(board.board_dir()), "next_id": 50}))
        self.assertEqual(self.cli("zones")[1], {"zones": []})
        self.assertEqual(self.cli("zones", "--set", "api, db")[1], {"zones": ["api", "db"]})
        body = self.file("The goal text\nin two lines\n")
        code, out, _ = self.cli("new", "--kind", "goal", "--repo", REPO, "--title", "Goal", "--body-file", str(body),
                                "--priority", "P1", "--phase", "MVP")
        self.assertEqual((code, out["ref"]), (0, "VEN-50"))
        self.assertTrue(out["file"].endswith(".md"))
        code, out, _ = self.cli("task", "--epic", "VEN-50", "--title", "Chore", "--body-file", str(body),
                                "--zone", "api", "--priority", "P0")
        self.assertEqual((code, out["ref"]), (0, "VEN-51"))
        self.assertEqual(self.cli("task", "--epic", "VEN-50", "--title", "B", "--body-file", str(body),
                                  "--status", "Backlog", "--depends-on", "VEN-51")[1]["ref"], "VEN-52")
        goal, task, backlog = (self.cli("show", "--ref", f"VEN-{n}")[1] for n in (50, 51, 52))
        self.assertEqual((goal["status"], goal["author"], goal["priority"]), ("Ready", "human", "P1"))
        self.assertEqual((task["status"], task["executor"], task["zone"], task["repo"]),
                         ("Ready", "Claude Code", "api", REPO))
        self.assertEqual((backlog["status"], backlog["depends_on"]), ("Backlog", "VEN-51"))
        # a worker finishes: set status, pr and a comment from a file, all in one commit
        note = self.file("review GO\nsecond line", "note.md")
        code, out, _ = self.cli("set", "--ref", "VEN-51", "--status", "Review", "--pr", PR, "--comment-file", str(note))
        self.assertEqual((code, out["changed"]), (0, ["status", "pr", "comment"]))
        self.assertEqual((out["row"]["status"], out["row"]["pr"]), ("Review", PR))
        self.assertEqual(self.cli("show", "--ref", "VEN-51", "--full")[1]["comments"][0]["text"], "review GO\nsecond line")
        self.assertEqual(self.log()[0], "VEN-51: status Review, pr, comment [human]")
        self.cli("set", "--ref", "VEN-51", "--status", "Done")
        self.cli("set", "--ref", "VEN-52", "--status", "Done")
        self.cli("set", "--ref", "VEN-50", "--status", "In progress")
        self.assertEqual(self.cli("close-goals")[1], {"closed": ["VEN-50"]})
        self.assertEqual(self.cli("show", "--ref", "VEN-50")[1]["status"], "Done")

    def test_a_no_op_prints_nothing_changed_and_makes_no_commit(self):
        self.standard()
        before = self.log()
        code, out, _ = self.cli("set", "--ref", "VEN-2", "--status", "Ready")
        self.assertEqual((code, out["changed"]), (0, []))
        self.assertEqual(self.log(), before)
        self.assertEqual(self.cli("close-goals")[1], {"closed": []})
        self.assertEqual(self.log(), before)

    def test_the_operator_sets_the_human_fields_of_a_task_and_of_an_epic(self):
        self.standard()
        body = self.file("new text")
        code, out, _ = self.cli("set", "--ref", "VEN-2", "--title", "Renamed", "--body-file", str(body), "--priority",
                                "P0", "--zone", "api, db", "--depends-on", "VEN-3", "--repo", "other/repo")
        self.assertEqual((code, out["changed"]), (0, ["title", "body", "priority", "zone", "depends-on", "repo"]))
        shown = self.cli("show", "--ref", "VEN-2", "--full")[1]
        self.assertEqual((shown["title"], shown["body"], shown["priority"], shown["zone"], shown["depends_on"],
                          shown["repo"]), ("Renamed", "new text", "P0", "api, db", "VEN-3", "other/repo"))
        self.assertEqual(self.cli("set", "--ref", "VEN-1", "--phase", "Late", "--title", "Epic")[1]["changed"],
                         ["title", "phase"])
        self.assertEqual(self.cli("set", "--ref", "VEN-2", "--pr", "")[1]["changed"], [])  # an empty pr is the pr it has
        self.assertEqual(self.cli("set", "--ref", "VEN-4", "--pr", "")[1]["changed"], ["pr"])  # and clears another

    def test_wrong_values_are_errors_with_exit_1(self):
        self.standard()
        for argv in (("set", "--ref", "VEN-2", "--status", "Doing"), ("set", "--ref", "VEN-2", "--executor", "Robot"),
                     ("set", "--ref", "VEN-2", "--pr", "nope"), ("set", "--ref", "VEN-1", "--executor", "Human"),
                     ("set", "--ref", "VEN-2", "--comment", "a", "--comment-file", "b"),
                     ("set", "--ref", "VEN-2", "--comment-file", "/nonexistent/note.md"),
                     ("task", "--epic", "VEN-2", "--title", "x", "--body-file", "/nonexistent"),
                     ("init", "--next-id", "0")):
            with self.subTest(argv):
                code, out, _ = self.cli(*argv)
                self.assertEqual(code, 1)
                self.assertIn("board:", out["error"])

    def test_a_secret_in_text_is_refused_and_in_a_comment_redacted(self):
        self.standard()
        secret = "ghp_abcdefghijklmnop1234"
        self.assertEqual(self.cli("set", "--ref", "VEN-2", "--title", f"t {secret}")[0], 1)
        code, out, _ = self.cli("set", "--ref", "VEN-2", "--comment", f"key {secret}")
        self.assertEqual(code, 0)
        self.assertEqual(self.cli("show", "--ref", "VEN-2", "--full")[1]["comments"][0]["text"], "key [redacted]")

    def test_refusals_exit_3_with_a_reason(self):
        self.standard()
        body = self.file("x")
        self.assertEqual(self.cli("init", "--next-id", "5"),
                         (3, {"ok": False, "reason": "exists", "detail": f"{board.board_dir()} already exists"}, ""))
        code, out, _ = self.cli("new", "--kind", "goal", "--repo", REPO, "--title", "Finding: x", "--body-file", str(body))
        self.assertEqual((code, out["reason"]), (3, "finding_title"))
        code, out, _ = self.cli("zones", "--set", "")  # no task of the standard board has a zone: allowed
        self.assertEqual((code, out), (0, {"zones": []}))
        self.cli("set", "--ref", "VEN-2", "--zone", "")
        self.assertEqual(self.cli("zones", "--set", "api")[0], 0)
        self.cli("set", "--ref", "VEN-2", "--zone", "api")
        code, out, _ = self.cli("zones", "--set", "db")
        self.assertEqual((code, out["reason"]), (3, "zone_in_use"))

    def test_usage_errors_exit_2(self):
        for argv in ((), ("nope",), ("set",), ("show",), ("new", "--kind", "goal"), ("task", "--title", "x"),
                     ("set", "--ref", "VEN-1", "--status"), ("init",)):
            with self.subTest(argv):
                self.assertEqual(self.cli(*argv)[0], 2)


class RoleGuardTest(BoardCliBase):
    """VENTURE_ROLE=lead is what the wrapper sets: the lead may move work along and nothing more (D11)."""

    def setUp(self):
        super().setUp()
        self.standard()

    def test_the_lead_is_refused_what_belongs_to_the_operator(self):
        body = self.file("x")
        for argv in (("new", "--kind", "goal", "--repo", REPO, "--title", "t", "--body-file", str(body)),
                     ("task", "--epic", "VEN-1", "--title", "t", "--body-file", str(body)),
                     ("zones", "--set", "api"), ("init", "--next-id", "5"),
                     ("set", "--ref", "VEN-2", "--title", "t"), ("set", "--ref", "VEN-2", "--priority", "P0"),
                     ("set", "--ref", "VEN-2", "--zone", "api"), ("set", "--ref", "VEN-2", "--depends-on", "VEN-3"),
                     ("set", "--ref", "VEN-2", "--repo", "a/b"), ("set", "--ref", "VEN-1", "--phase", "x"),
                     ("set", "--ref", "VEN-2", "--body-file", str(body)),
                     ("set", "--ref", "VEN-3", "--status", "Ready"),  # a Backlog row stays the operator's
                     ("set", "--ref", "VEN-2", "--executor", "Claude Code")):
            with self.subTest(argv):
                before = self.log()
                code, out, _ = self.cli(*argv, role="lead")
                self.assertEqual((code, out["ok"], out["reason"]), (3, False, "human_only"))
                self.assertEqual(self.log(), before)

    def test_the_lead_moves_work_along(self):
        note = self.file("review GO")
        code, out, _ = self.cli("set", "--ref", "VEN-2", "--status", "In progress", "--comment-file", str(note),
                                role="lead")
        self.assertEqual((code, out["changed"]), (0, ["status", "comment"]))
        self.assertEqual(self.log()[0], "VEN-2: status In progress, comment [lead]")
        self.assertEqual(self.cli("set", "--ref", "VEN-4", "--status", "Done", "--pr", PR, role="lead")[0], 0)
        self.assertEqual(self.cli("set", "--ref", "VEN-4", "--executor", "Human", role="lead")[0], 0)
        code, out, _ = self.cli("set", "--ref", "VEN-4", "--executor", "Orchestrator", role="lead")
        self.assertEqual((code, out["reason"]), (3, "human_only"))  # a row with Human is the operator's to release
        self.assertEqual(self.cli("set", "--ref", "VEN-4", "--executor", "Orchestrator")[0], 0)
        code, out, _ = self.cli("list", "--executor", "Orchestrator")
        self.assertEqual((code, [row["ref"] for row in out["rows"]]), (0, ["VEN-4"]))
        self.assertEqual(self.cli("set", "--ref", "VEN-3", "--comment", "a question", role="lead")[0], 0)  # not a move
        self.assertEqual(self.cli("close-goals", role="lead")[0], 0)
        for argv in (("list",), ("show", "--ref", "VEN-1", "--full"), ("spec", "--ref", "VEN-2"), ("zones",)):
            self.assertEqual(self.cli(*argv, role="lead")[0], 0, argv)

    def test_the_lead_closes_a_review_row_of_the_operator_whose_pr_was_merged_by_hand(self):
        self.assertEqual(self.cli("set", "--ref", "VEN-4", "--executor", "Human", role="lead")[0], 0)
        code, out, _ = self.cli("list", "--status", "Review", "--executor", "Human", role="lead")
        self.assertEqual((code, [(row["ref"], row["pr"]) for row in out["rows"]]), (0, [("VEN-4", PR)]))
        code, out, _ = self.cli("set", "--ref", "VEN-4", "--status", "Done", "--comment", f"merged: {PR}",
                                role="lead")
        self.assertEqual((code, out["changed"]), (0, ["status", "comment"]))
        self.assertEqual((out["row"]["status"], out["row"]["executor"], out["row"]["pr"]), ("Done", "Human", PR))
        self.assertEqual(self.log()[0], "VEN-4: status Done, comment [lead]")
        self.assertEqual(self.find("VEN-4").comments[-1].text, f"merged: {PR}")

    def test_no_role_is_the_operator_and_any_other_role_but_lead_may_only_read(self):
        self.assertEqual(self.cli("set", "--ref", "VEN-2", "--title", "Renamed")[0], 0)
        for role in ("human", "worker"):
            before = self.log()
            code, out, _ = self.cli("set", "--ref", "VEN-2", "--title", role, role=role)
            self.assertEqual((code, out["ok"], out["reason"]), (3, False, "role"))
            self.assertEqual(self.cli("list", role=role)[0], 0)
            self.assertEqual(self.log(), before)


class PlanTest(BoardCliBase):
    """`venture plan` without --board-file reads the files board itself."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(lead, "_gh_ready", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def plan(self, *argv, config=None):
        env = {**self.env, **({"VENTURE_CONFIG": str(config)} if config else {})}
        code, out, err = run(["plan", *argv], env)
        return code, json.loads(out) if out.strip() else None, err

    def test_ready_rows_come_from_the_board_best_first_with_the_row_shape_of_board_json(self):
        make_board([mk_epic(1, status="In progress", tasks=[
            mk_task(2, priority="P2", zone=["api"]), mk_task(3, priority="P0", zone=["db"]),
            mk_task(4, status="Backlog"), mk_task(5, depends=[2], zone=["db"]),
            mk_task(6, executor="Human"), mk_task(7, status="Review", pr=PR, zone=["api"])])])
        code, out, _ = self.plan()
        self.assertEqual(code, 0)
        self.assertEqual([row["ref"] for row in out["take"]], ["VEN-3"])  # VEN-2 waits: VEN-7 holds zone api
        self.assertEqual(out["take"][0]["zone"], "db")
        self.assertEqual({item["ref"]: item["reason"] for item in out["wait"]}, {"VEN-2": "conflict"})
        self.assertEqual(out["busy"], ["VEN-7"])  # the Review task with its PR holds its zone

    def test_a_board_file_still_wins_on_files(self):
        make_board([mk_epic(1, status="In progress", tasks=[mk_task(2)])])
        rows = self.file(json.dumps({"ready": [{"ref": "VEN-9", "title": "From the file", "repo": REPO, "zone": "x",
                                                "depends_on": "", "pr": ""}], "review": []}), "board.json")
        code, out, _ = self.plan("--board-file", str(rows))
        self.assertEqual((code, [row["ref"] for row in out["take"]]), (0, ["VEN-9"]))

    def test_a_broken_board_is_an_error(self):
        make_board([mk_epic(1, status="In progress", tasks=[mk_task(2)])])
        self.put("stray.txt", "x")
        code, out, _ = self.plan()
        self.assertEqual(code, 1)
        self.assertIn("stray.txt: unexpected file", out["error"])


class DryRunDescribeTest(BoardCliBase):
    def dry_run(self, config=None):
        env = {**self.env, **({"VENTURE_CONFIG": str(config)} if config else {})}
        return run(["dry-run"], env)

    def test_describe_names_the_files_board_and_its_directory(self):
        code, out, _ = self.dry_run()
        self.assertEqual(code, 0)
        self.assertIn(f"board:       files ({board.board_dir()})", out)

    def test_a_removed_notion_config_is_an_error(self):
        cfg = self.dir / "notion.toml"
        cfg.write_text('[board]\nbackend = "notion"\n')
        code, _, _ = self.dry_run(cfg)
        self.assertNotEqual(code, 0)  # Notion support was removed: a config error

    def test_no_board_yet_is_not_a_failure(self):
        code, out, _ = self.dry_run()
        self.assertEqual(code, 0)
        self.assertIn("would take: nothing (there is no board", out)

    def test_it_prints_the_first_ready_task_and_its_body(self):
        make_board([mk_epic(1, status="In progress", tasks=[
            mk_task(2, priority="P2", body="second"), mk_task(3, priority="P0", title="First", body="## Goal\ntext")])])
        code, out, _ = self.dry_run()
        self.assertEqual(code, 0)
        self.assertIn("would take: VEN-3 First", out)
        self.assertIn("  priority:  P0", out)
        self.assertIn(f"  repo:      {REPO}", out)
        self.assertIn(f"  file:      {board.board_dir()}/VEN-1-", out)
        self.assertIn("    ## Goal\n    text", out)
        self.assertNotIn("second", out)

    def test_nothing_ready(self):
        make_board([mk_epic(1, status="In progress", tasks=[mk_task(2, status="Backlog")])])
        self.assertIn("would take: nothing (no Ready task", self.dry_run()[1])

    def test_a_broken_board_exits_1(self):
        make_board([mk_epic(1, status="In progress", tasks=[mk_task(2)])])
        self.put("stray.txt", "x")
        code, _, err = self.dry_run()
        self.assertEqual(code, 1)
        self.assertIn("board error:", err)
        self.assertIn("stray.txt: unexpected file", err)


class RegistrationTest(BoardCliBase):
    def test_board_is_a_lead_command_and_in_the_help(self):
        self.assertIn("board", venture_cli.LEAD_COMMANDS)
        self.assertIn("board", run(["--help"], self.env)[1].split())
        out = run(["board", "--help"], self.env)[1]
        for action in ("list", "show", "spec", "set", "close-goals", "new", "task", "zones", "init"):
            self.assertIn(action, out)
        self.assertNotIn("backend", out)  # there is no `venture board backend` any more


if __name__ == "__main__":
    unittest.main()
