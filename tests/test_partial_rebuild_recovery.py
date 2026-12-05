import unittest

from page_codec_validator.analyzer import evaluate_case
from page_codec_validator.codec import compress_value_map
from page_codec_validator.model import (
    CompressionCase,
    Page,
    TupleDirectoryEntry,
    dictionary_replaced_event,
)
from page_codec_validator.recovery import recover_case
from page_codec_validator.scenarios import (
    DICT_V1,
    build_incident_case,
)


class PartialCompressionRangeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = build_incident_case()
        cls.report = evaluate_case(cls.case)
        cls.analyses = {
            item.page_id: item for item in cls.report.page_analyses
        }

    def test_partial_chunks_expose_only_available_ranges(self):
        partial_only = self.analyses["table-partial-only"]
        ranges = [
            (item.start_offset, item.end_offset, item.complete_chunk, item.verified)
            for item in partial_only.ranges
        ]
        self.assertEqual(
            ranges,
            [
                (1, 2, True, True),
                (3, 3, False, False),
            ],
        )
        self.assertEqual(partial_only.missing_offsets, [4])
        self.assertEqual([item.offset for item in partial_only.visible_tuples], [1, 2, 3])
        self.assertTrue(partial_only.visible_tuples[-1].best_effort_partial)

        stale_partial = self.analyses["table-partial-stale"]
        self.assertEqual(stale_partial.missing_offsets, [4])
        self.assertEqual(
            [(item.start_offset, item.end_offset) for item in stale_partial.ranges],
            [(1, 2), (3, 3)],
        )

    def test_complete_pages_have_single_verified_range(self):
        orders = self.analyses["table-orders"]
        self.assertEqual(len(orders.ranges), 1)
        range_info = orders.ranges[0]
        self.assertEqual((range_info.start_offset, range_info.end_offset), (1, 3))
        self.assertTrue(range_info.verified)
        self.assertTrue(range_info.complete_chunk)


class CorruptPageAndWrongTupleReportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = build_incident_case()
        cls.report = evaluate_case(cls.case)

    def test_corrupt_pages_include_all_affected_but_not_rebuilt_page(self):
        self.assertEqual(
            {page.page_id for page in self.report.corrupt_pages},
            {
                "index-users",
                "table-orders",
                "table-partial-only",
                "table-partial-stale",
            },
        )
        rebuilt = next(
            page for page in self.report.page_analyses if page.page_id == "table-rebuilt"
        )
        self.assertEqual(rebuilt.status, "rebuilt")
        self.assertEqual(self.report.summary["healthy_pages"], 1)

    def test_wrong_tuples_cover_dictionary_versions_and_index(self):
        keys = {item.key() for item in self.report.wrong_tuples}
        self.assertIn(("table-orders", 1, "dict-v2"), keys)
        self.assertIn(("table-orders", 2, "dict-v2"), keys)
        self.assertIn(("index-users", 10, "dict-v2"), keys)
        self.assertIn(("index-users", 11, "dict-v2"), keys)
        self.assertIn(("table-partial-stale", 1, "dict-v2"), keys)
        self.assertIn(("table-partial-stale", 2, "dict-v2"), keys)
        self.assertIn(("table-partial-stale", 3, "dict-v2"), keys)
        self.assertEqual(len(self.report.wrong_tuples), 7)

        orders_one = next(
            item for item in self.report.wrong_tuples
            if item.page_id == "table-orders" and item.offset == 1
        )
        self.assertEqual(
            orders_one.decoded_values,
            ("order", "bob", "inactive", "billing", "EUR", "200"),
        )
        self.assertEqual(
            orders_one.correct_values,
            ("order", "alice", "active", "billing", "USD", "100"),
        )

    def test_report_is_json_serializable(self):
        import json

        payload = self.report.to_dict()
        encoded = json.dumps(payload, ensure_ascii=False)
        self.assertIn("table-orders", encoded)
        self.assertIn("recovery_order", payload)
        self.assertEqual(len(payload["recovery_order"]), 19)


class RecoveryOrderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = build_incident_case()
        cls.report = evaluate_case(cls.case)
        cls.actions = cls.report.recovery_order
        cls.by_type_target = {
            (action.action_type, action.target): action for action in cls.actions
        }

    def test_order_starts_with_dictionary_preservation(self):
        self.assertEqual(self.actions[0].action_type, "preserve_dictionary")
        self.assertEqual(self.actions[0].target, "shared-dict/dict-v1")
        self.assertEqual(self.actions[1].action_type, "preserve_dictionary")
        self.assertEqual(self.actions[1].target, "shared-dict/dict-v2")

    def test_restore_precedes_page_rebuild_and_verification(self):
        restore_v1 = self.by_type_target[
            ("restore_dictionary_version", "shared-dict/dict-v1")
        ]
        rebuild_orders = next(
            action for action in self.actions
            if action.action_type == "rebuild_page" and action.target == "table-orders"
        )
        verify_orders = next(
            action for action in self.actions
            if action.action_type == "verify_random_access"
            and action.target == "table-orders"
        )
        publish_orders = next(
            action for action in self.actions
            if action.action_type == "publish_rebuilt_page"
            and action.target == "table-orders"
        )
        self.assertLess(restore_v1.order, rebuild_orders.order)
        self.assertLess(rebuild_orders.order, verify_orders.order)
        self.assertLess(verify_orders.order, publish_orders.order)
        self.assertIn(rebuild_orders.order, verify_orders.depends_on)
        self.assertIn(verify_orders.order, publish_orders.depends_on)

    def test_partial_only_page_uses_rewrite_action(self):
        rewrite = self.by_type_target[
            ("rewrite_partial_compressed_block", "block-partial-current-v2")
        ]
        self.assertEqual(rewrite.params["page_id"], "table-partial-only")
        self.assertEqual(rewrite.params["missing_offsets"], [4])
        verify = next(
            action for action in self.actions
            if action.action_type == "verify_random_access"
            and action.target == "table-partial-only"
        )
        self.assertEqual(verify.depends_on, [rewrite.order])

    def test_all_dependencies_point_to_earlier_actions(self):
        orders = {action.order for action in self.actions}
        for action in self.actions:
            for dependency in action.depends_on:
                self.assertIn(dependency, orders)
                self.assertLess(dependency, action.order)

    def test_corrupt_pages_reference_relevant_action_ids(self):
        for page in self.report.corrupt_pages:
            self.assertTrue(page.recovery_action_ids)
            self.assertIn(
                next(
                    action.order
                    for action in self.actions
                    if action.action_type == "verify_random_access"
                    and action.target == page.page_id
                ),
                page.recovery_action_ids,
            )


class RecoveryExecutionTest(unittest.TestCase):
    def test_recover_case_repairs_all_pages_and_verifies_random_reads(self):
        case = build_incident_case()
        report_before = evaluate_case(case)
        original_block_count = len(case.blocks)

        execution = recover_case(case, report_before)

        self.assertEqual(
            set(execution.repaired_pages),
            {
                "index-users",
                "table-orders",
                "table-partial-only",
                "table-partial-stale",
            },
        )
        self.assertEqual(len(execution.rewritten_blocks), 4)
        self.assertIn("shared-dict/dict-v1", execution.restored_dictionaries)
        self.assertEqual(execution.blocked_pages, [])
        self.assertTrue(execution.success)
        self.assertEqual(execution.report_after.corrupt_pages, [])
        self.assertEqual(execution.report_after.wrong_tuples, [])
        self.assertEqual(execution.report_after.summary["visible_tuples"], 15)
        self.assertEqual(execution.report_after.summary["random_read_failures"], 0)
        self.assertEqual(len(execution.verified_reads), 15)
        self.assertTrue(all(result.ok for result in execution.verified_reads))

        # Recovery works on a deep copy and does not mutate the input scenario.
        self.assertEqual(len(case.blocks), original_block_count)
        self.assertEqual(len(evaluate_case(case).corrupt_pages), 4)

    def test_missing_target_dictionary_blocks_recovery(self):
        values = [(1, ("order", "alice"))]
        block = compress_value_map(
            "block-blocked", "page-blocked", DICT_V1, values
        )
        page = Page(
            page_id="page-blocked",
            dictionary_version=DICT_V1.version,
            dictionary_id="shared-dict",
            block_id=block.block_id,
            tuple_offsets=[1],
        )
        case = CompressionCase(
            name="blocked-recovery",
            dictionaries=[DICT_V1],
            pages=[page],
            blocks=[block],
            directory={
                "page-blocked": [TupleDirectoryEntry.from_values(1, values[0][1])]
            },
            events=[
                dictionary_replaced_event(
                    seq=1,
                    version="dict-v2-missing",
                    previous_version=DICT_V1.version,
                    dictionary_id="shared-dict",
                )
            ],
            active_dictionary={"shared-dict": DICT_V1.version},
        )
        report = evaluate_case(case)
        execution = recover_case(case, report)
        self.assertIn("page-blocked", execution.blocked_pages)
        self.assertFalse(execution.success)
        self.assertEqual(len(execution.report_after.corrupt_pages), 1)


if __name__ == "__main__":
    unittest.main()
