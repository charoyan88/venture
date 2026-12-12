import unittest

from orchestrator.board_schema import (
    SchemaError,
    _prop_text,
    _row,
    copy_value,
    parse_depends,
    prop_value,
    text_blocks,
)


def chunk_texts(rich_text):
    return [item["text"]["content"] for item in rich_text]


class ParseTest(unittest.TestCase):
    def test_parse_depends(self):
        self.assertEqual(parse_depends("ORC-2, ORC-3;VEN-4\n Access X "), ["ORC-2", "ORC-3", "VEN-4", "Access X"])
        self.assertEqual(parse_depends(""), [])


class PropValueTest(unittest.TestCase):
    def test_text_kinds(self):
        self.assertEqual(prop_value({"type": "title"}, "T"), {"title": [{"type": "text", "text": {"content": "T"}}]})
        self.assertEqual(prop_value({"type": "rich_text"}, "VEN-1, VEN-2"),
                         {"rich_text": [{"type": "text", "text": {"content": "VEN-1, VEN-2"}}]})

    def test_long_text_is_cut_into_2000_character_items(self):
        value = prop_value({"type": "rich_text"}, "x" * 2500)
        self.assertEqual([len(part) for part in chunk_texts(value["rich_text"])], [2000, 500])

    def test_select_and_status(self):
        self.assertEqual(prop_value({"type": "select"}, "P1"), {"select": {"name": "P1"}})
        self.assertEqual(prop_value({"type": "status"}, "Ready"), {"status": {"name": "Ready"}})

    def test_multi_select_takes_one_name_or_a_list(self):
        self.assertEqual(prop_value({"type": "multi_select"}, "a"), {"multi_select": [{"name": "a"}]})
        self.assertEqual(prop_value({"type": "multi_select"}, ["a", "b"]),
                         {"multi_select": [{"name": "a"}, {"name": "b"}]})

    def test_relation_takes_one_page_or_a_list(self):
        self.assertEqual(prop_value({"type": "relation"}, "pg-1"), {"relation": [{"id": "pg-1"}]})
        self.assertEqual(prop_value({"type": "relation"}, ["pg-1", "pg-2"]),
                         {"relation": [{"id": "pg-1"}, {"id": "pg-2"}]})

    def test_unsupported_type_is_an_error_naming_it(self):
        for kind in ("url", "date", "number", "checkbox", "unique_id"):
            with self.subTest(kind), self.assertRaises(SchemaError) as ctx:
                prop_value({"type": kind, "name": "Field"}, "x")
            self.assertIn(kind, str(ctx.exception))
            self.assertIn("Field", str(ctx.exception))


class CopyValueTest(unittest.TestCase):
    def test_select(self):
        self.assertEqual(copy_value({"type": "select", "select": {"id": "i", "name": "Phase 1", "color": "red"}}),
                         {"select": {"name": "Phase 1"}})

    def test_empty_select_stays_empty(self):
        self.assertEqual(copy_value({"type": "select", "select": None}), {"select": None})

    def test_multi_select_drops_ids_and_colours(self):
        prop = {"type": "multi_select", "multi_select": [{"id": "1", "name": "a", "color": "x"}, {"id": "2", "name": "b"}]}
        self.assertEqual(copy_value(prop), {"multi_select": [{"name": "a"}, {"name": "b"}]})
        self.assertEqual(copy_value({"type": "multi_select", "multi_select": []}), {"multi_select": []})

    def test_rich_text_keeps_plain_text_only(self):
        prop = {"type": "rich_text", "rich_text": [{"plain_text": "ab", "annotations": {"bold": True}},
                                                   {"plain_text": "cd", "href": "http://x"}]}
        self.assertEqual(copy_value(prop), {"rich_text": [{"type": "text", "text": {"content": "ab"}},
                                                          {"type": "text", "text": {"content": "cd"}}]})
        self.assertEqual(copy_value({"type": "rich_text", "rich_text": []}), {"rich_text": []})

    def test_relation(self):
        self.assertEqual(copy_value({"type": "relation", "relation": [{"id": "p1"}, {"id": "p2"}], "has_more": False}),
                         {"relation": [{"id": "p1"}, {"id": "p2"}]})

    def test_unsupported_type_is_an_error(self):
        for kind in ("title", "url", "unique_id", "status"):
            with self.subTest(kind), self.assertRaises(SchemaError) as ctx:
                copy_value({"type": kind, kind: None})
            self.assertIn(kind, str(ctx.exception))


class TextBlocksTest(unittest.TestCase):
    def test_headings_bullets_and_paragraphs(self):
        blocks = text_blocks("## What to do\nSpec\n\n- one\n- two\n   \n## Done when\ncheck")
        self.assertEqual([block["type"] for block in blocks],
                         ["heading_2", "paragraph", "bulleted_list_item", "bulleted_list_item", "heading_2", "paragraph"])
        self.assertEqual([chunk_texts(block[block["type"]]["rich_text"]) for block in blocks],
                         [["What to do"], ["Spec"], ["one"], ["two"], ["Done when"], ["check"]])
        self.assertTrue(all(block["object"] == "block" for block in blocks))

    def test_empty_text_has_no_blocks(self):
        self.assertEqual(text_blocks(""), [])
        self.assertEqual(text_blocks("\n  \n"), [])

    def test_a_marker_without_its_space_is_a_paragraph(self):
        blocks = text_blocks("##x\n-y")
        self.assertEqual([block["type"] for block in blocks], ["paragraph", "paragraph"])

    def test_paragraph_is_stripped_and_long_line_is_chunked(self):
        blocks = text_blocks("   padded   \n" + "y" * 2100)
        self.assertEqual(chunk_texts(blocks[0]["paragraph"]["rich_text"]), ["padded"])
        self.assertEqual([len(part) for part in chunk_texts(blocks[1]["paragraph"]["rich_text"])], [2000, 100])


def full_page(pid="p1", **props):
    return {"object": "page", "id": pid, "url": f"https://example.com/{pid}", "properties": props}


class PropTextTest(unittest.TestCase):
    def test_multi_select_is_joined(self):
        prop = {"type": "multi_select", "multi_select": [{"name": "a"}, {"name": "b"}]}
        self.assertEqual(_prop_text(prop), "a, b")
        self.assertEqual(_prop_text({"type": "multi_select", "multi_select": []}), "")

    def test_relation_is_the_page_ids(self):
        prop = {"type": "relation", "relation": [{"id": "pg-1"}, {"id": "pg-2"}]}
        self.assertEqual(_prop_text(prop), "pg-1, pg-2")
        self.assertEqual(_prop_text({"type": "relation", "relation": []}), "")

    def test_row_reads_zone_and_goal(self):
        row = _row(full_page(**{"Zone": {"type": "multi_select", "multi_select": [{"name": "orchestrator"}]},
                                "Goal": {"type": "relation", "relation": [{"id": "goal-1"}]}}))
        self.assertEqual((row.zone, row.goal), ("orchestrator", "goal-1"))

    def test_row_zone_as_select_and_goal_as_text(self):
        row = _row(full_page(**{"Zone": {"type": "select", "select": {"name": "skills"}},
                                "Goal": {"type": "rich_text", "rich_text": [{"plain_text": "VEN-4"}]}}))
        self.assertEqual((row.zone, row.goal), ("skills", "VEN-4"))

    def test_row_without_the_properties_has_empty_zone_and_goal(self):
        row = _row(full_page())
        self.assertEqual((row.zone, row.goal), ("", ""))

    def test_row_reads_the_id_of_the_user_who_created_the_page(self):
        page = full_page()
        self.assertEqual(_row(page).created_by_id, "")  # no author in the answer
        page["created_by"] = {"object": "user", "id": "u1"}  # a page answer names only the user id
        self.assertEqual(_row(page).created_by_id, "u1")
        page["created_by"] = None
        self.assertEqual(_row(page).created_by_id, "")


if __name__ == "__main__":
    unittest.main()
