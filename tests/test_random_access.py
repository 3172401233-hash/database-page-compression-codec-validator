import unittest

from page_codec_validator.analyzer import PageCompressionValidator, evaluate_case
from page_codec_validator.scenarios import build_incident_case


class RandomAccessScenarioTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = build_incident_case()
        cls.report = evaluate_case(cls.case)
        cls.results = {
            result.request_id: result for result in cls.report.random_read_results
        }
        cls.blocks = {block.block_id: block for block in cls.case.blocks}
        cls.pages = {page.page_id: page for page in cls.case.pages}

    def test_pinned_v1_random_read_returns_exact_tuple(self):
        result = self.results["read-orders-1-pinned-v1"]
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.values, ("order", "alice", "active", "billing", "USD", "100"))
        self.assertEqual(result.used_dictionary_version, "dict-v1")
        self.assertEqual(result.pinned_dictionary_version, "dict-v1")

    def test_wrong_active_v2_random_read_is_caught_by_digest(self):
        result = self.results["read-orders-1-current-v2"]
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "WRONG_TUPLE_DIGEST_MISMATCH")
        self.assertEqual(
            result.values,
            ("order", "bob", "inactive", "billing", "EUR", "200"),
        )
        self.assertIsNotNone(result.wrong_tuple)
        self.assertEqual(result.wrong_tuple.pinned_dictionary_version, "dict-v1")
        self.assertEqual(result.wrong_tuple.correct_values,
                         ("order", "alice", "active", "billing", "USD", "100"))

    def test_index_random_read_detects_dictionary_token_reuse(self):
        result = self.results["read-index-10-current-v2"]
        self.assertFalse(result.ok)
        self.assertEqual(result.values, ("bob", "inactive"))
        self.assertEqual(result.wrong_tuple.decoded_values, ("bob", "inactive"))

    def test_partial_chunk_available_prefix_is_randomly_readable(self):
        result = self.results["read-current-partial-3-v2"]
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.values, ("EUR", "200"))
        self.assertIsNotNone(result.range_info)
        self.assertFalse(result.range_info.complete_chunk)
        self.assertEqual(result.range_info.start_offset, 3)
        self.assertEqual(result.range_info.end_offset, 3)

        stale_prefix = self.results["read-stale-partial-3-v1"]
        self.assertTrue(stale_prefix.ok, stale_prefix.errors)
        self.assertEqual(stale_prefix.values, ("USD", "100"))

    def test_missing_partial_offset_returns_structured_failure(self):
        current_missing = self.results["read-current-partial-4-missing"]
        self.assertFalse(current_missing.ok)
        self.assertEqual(current_missing.status, "OFFSET_PARTIALLY_WRITTEN")

        stale_missing = self.results["read-stale-partial-4-missing"]
        self.assertFalse(stale_missing.ok)
        self.assertEqual(stale_missing.status, "OFFSET_PARTIALLY_WRITTEN")

    def test_rebuilt_page_random_read_uses_new_dictionary(self):
        result = self.results["read-rebuilt-1-v2"]
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(
            result.values,
            ("order", "bob", "inactive", "billing", "EUR", "200"),
        )
        analysis = next(
            item for item in self.report.page_analyses if item.page_id == "table-rebuilt"
        )
        self.assertEqual(analysis.status, "rebuilt")
        self.assertEqual(len(analysis.rebuild_events), 1)

    def test_every_visible_tuple_can_be_random_accessed_with_pin(self):
        validator = PageCompressionValidator(
            dictionaries=self.case.dictionaries,
            events=self.case.events,
            active_dictionary=self.case.active_dictionary,
        )
        checked = 0
        for analysis in self.report.page_analyses:
            page = self.pages[analysis.page_id]
            block = self.blocks[analysis.block_id]
            for visible in analysis.visible_tuples:
                result = validator.read(
                    page=page,
                    dictionary_version=analysis.pinned_dictionary_version,
                    block=block,
                    tuple_offset=visible.offset,
                    digest=visible.digest,
                    request_id="pin-check-%s-%d" % (analysis.page_id, visible.offset),
                )
                self.assertTrue(
                    result.ok,
                    "%s#%d failed: %s" % (analysis.page_id, visible.offset, result.errors),
                )
                checked += 1
        self.assertEqual(checked, self.report.summary["visible_tuples"])
        self.assertEqual(checked, 13)

    def test_unknown_offset_is_not_found(self):
        validator = PageCompressionValidator(
            dictionaries=self.case.dictionaries,
            events=self.case.events,
            active_dictionary=self.case.active_dictionary,
        )
        page = self.pages["table-orders"]
        block = self.blocks["block-orders-v1"]
        result = validator.read(page, "dict-v1", block, 999)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "OFFSET_NOT_IN_BLOCK")


if __name__ == "__main__":
    unittest.main()
