import unittest

from orchestrator.conflicts import conflict, make_task, parse_list, select_tasks


def task(ref, repo="a/b", zone="orchestrator", depends_on=None, title=""):
    return make_task(ref, repo, zone, depends_on, title)


class ParseListTest(unittest.TestCase):
    def test_board_shapes(self):
        for value in ("x, y", '["x", "y"]', ["x", "y"], "x;y\n"):
            self.assertEqual([v for v in parse_list(value)], ["x", "y"], value)

    def test_empty_shapes(self):
        for value in (None, "", "  ", "[]", [], 5):
            self.assertEqual(parse_list(value), [], value)

    def test_broken_json_stays_text(self):
        self.assertEqual(parse_list("[x"), ["[x"])


class ConflictTest(unittest.TestCase):
    def test_different_repos_run_together(self):
        self.assertIsNone(conflict(task("VEN-1", "a/b"), task("VEN-2", "c/d")))

    def test_disjoint_zones_run_together(self):
        self.assertIsNone(conflict(task("VEN-1", zone="lead, runner"), task("VEN-2", zone="skills")))

    def test_shared_zone_conflicts(self):
        self.assertIn("same zone: runner", conflict(task("VEN-1", zone="lead, runner"), task("VEN-2", zone="Runner")))

    def test_no_zone_conflicts_within_its_repo(self):
        for a, b in ((task("VEN-1", zone=""), task("VEN-2")), (task("VEN-1"), task("VEN-2", zone="")),
                     (task("VEN-1", zone=""), task("VEN-2", zone=""))):
            self.assertIn("no zone", conflict(a, b))

    def test_no_zone_is_free_in_another_repo(self):
        self.assertIsNone(conflict(task("VEN-1", "a/b", ""), task("VEN-2", "c/d", "")))

    def test_dependency_conflicts_either_way_and_across_repos(self):
        a, b = task("VEN-1", "a/b", "x", depends_on="VEN-2"), task("VEN-2", "c/d", "y")
        self.assertEqual(conflict(a, b), "VEN-1 depends on VEN-2")
        self.assertEqual(conflict(b, a), "VEN-1 depends on VEN-2")

    def test_dependency_by_title_prefix_at_a_word_boundary(self):
        a = task("VEN-1", zone="x", depends_on="ORC-1")
        self.assertIsNotNone(conflict(a, task("VEN-2", zone="y", title="ORC-1. Something")))
        self.assertIsNone(conflict(a, task("VEN-3", zone="y", title="ORC-10. Something")))

    def test_unknown_repo_conflicts(self):
        self.assertEqual(conflict(task("VEN-1", ""), task("VEN-2", "c/d", "other")), "repo unknown")


class SelectTasksTest(unittest.TestCase):
    def test_two_free_tasks_start_and_the_conflicting_third_waits(self):
        ready = [task("VEN-1", zone="a"), task("VEN-2", zone="b"), task("VEN-3", zone="a")]
        out = select_tasks(ready, [], 3)
        self.assertEqual([t.ref for t in out["take"]], ["VEN-1", "VEN-2"])
        self.assertEqual(out["wait"], [{"ref": "VEN-3", "reason": "conflict",
                                        "blocked_by": [{"ref": "VEN-1", "reason": "same zone: a"}]}])

    def test_active_task_blocks_its_zone(self):
        out = select_tasks([task("VEN-1", zone="a"), task("VEN-2", zone="b")], [task("VEN-9", zone="a")], 2)
        self.assertEqual([t.ref for t in out["take"]], ["VEN-2"])
        self.assertEqual(out["wait"][0]["blocked_by"][0]["ref"], "VEN-9")

    def test_no_slots_takes_nothing(self):
        out = select_tasks([task("VEN-1")], [], 0)
        self.assertEqual((out["take"], out["wait"][0]["reason"]), ([], "no_slot"))

    def test_slot_limit_keeps_order(self):
        out = select_tasks([task("VEN-1", zone="a"), task("VEN-2", zone="b")], [], 1)
        self.assertEqual([t.ref for t in out["take"]], ["VEN-1"])
        self.assertEqual(out["wait"][0], {"ref": "VEN-2", "reason": "no_slot", "blocked_by": []})


if __name__ == "__main__":
    unittest.main()
