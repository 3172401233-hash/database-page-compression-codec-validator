import unittest

from page_codec_validator.analyzer import evaluate_case, random_read
from page_codec_validator.model import (
    CompressionCase,
    Page,
    TupleDirectoryEntry,
    dictionary_replaced_event,
)
from page_codec_validator.scenarios import (
    DICT_V1,
    DICT_V2,
    build_simple_version_case,
)
from page_codec_validator.codec import compress_value_map


class DictionaryVersionPinTest(unittest.TestCase):
    def setUp(self):
        self.case = build_simple_version_case()
        self.report = evaluate_case(self.case)
        self.page = self.case.pages[0]
        self.block = self.case.blocks[0]
        self.expected_digest = self.case.directory["page-simple"][0].digest

    def test_report_detects_active_version_replacement(self):
        self.assertEqual(self.report.summary["corrupt_pages"], 1)
        corrupt = self.report.corrupt_pages[0]
        self.assertEqual(corrupt.page_id, "page-simple")
        self.assertEqual(corrupt.status, "dictionary_stale")
        self.assertEqual(corrupt.dictionary_version, "v-old")
        self.assertEqual(corrupt.active_dictionary_version, "v-new")
        self.assertEqual(corrupt.wrong_tuple_offsets, [1])

        wrong = self.report.wrong_tuples[0]
        self.assertEqual(wrong.page_id, "page-simple")
        self.assertEqual(wrong.offset, 1)
        self.assertEqual(wrong.used_dictionary_version, "v-new")
        self.assertEqual(wrong.pinned_dictionary_version, "v-old")
        self.assertEqual(wrong.decoded_values, ("gamma", "delta"))
        self.assertEqual(wrong.correct_values, ("alpha", "beta"))
        self.assertEqual(wrong.token_ids, (1, 2))

    def test_random_read_with_pinned_version_is_correct(self):
        result = random_read(
            page=self.page,
            dictionary_version="v-old",
            block=self.block,
            tuple_offset=1,
            digest=self.expected_digest,
            dictionaries=self.case.dictionaries,
        )
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.status, "OK")
        self.assertEqual(result.values, ("alpha", "beta"))
        self.assertEqual(result.actual_digest, self.expected_digest)

    def test_random_read_with_replacement_version_returns_wrong_tuple(self):
        result = random_read(
            page=self.page,
            dictionary_version="v-new",
            block=self.block,
            tuple_offset=1,
            digest=self.expected_digest,
            dictionaries=self.case.dictionaries,
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "WRONG_TUPLE_DIGEST_MISMATCH")
        self.assertIsNotNone(result.wrong_tuple)
        self.assertEqual(result.values, ("gamma", "delta"))
        self.assertEqual(result.wrong_tuple.correct_values, ("alpha", "beta"))

    def test_missing_requested_dictionary_is_explicit_failure(self):
        result = random_read(
            page=self.page,
            dictionary_version="v-does-not-exist",
            block=self.block,
            tuple_offset=1,
            digest=self.expected_digest,
            dictionaries=self.case.dictionaries,
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "DICTIONARY_VERSION_MISSING")
        self.assertIn("v-does-not-exist", result.errors[0])

    def test_missing_active_dictionary_marks_page_corrupt(self):
        old_dictionary = DICT_V1
        values = [(1, ("order", "alice"))]
        block = compress_value_map(
            "block-missing-active", "page-missing-active", old_dictionary, values
        )
        page = Page(
            page_id="page-missing-active",
            dictionary_version=DICT_V1.version,
            dictionary_id="shared-dict",
            block_id=block.block_id,
            tuple_offsets=[1],
        )
        case = CompressionCase(
            name="missing-active-dictionary",
            dictionaries=[DICT_V1],
            pages=[page],
            blocks=[block],
            directory={
                "page-missing-active": [TupleDirectoryEntry.from_values(1, values[0][1])]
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
        analysis = report.page_analyses[0]
        self.assertEqual(analysis.status, "corrupt")
        self.assertTrue(
            any("活动字典" in error and "dict-v2-missing" in error for error in analysis.errors)
        )
        self.assertEqual(len(report.corrupt_pages), 1)
        self.assertEqual(analysis.visible_tuples[0].values, ("order", "alice"))


class DictionaryDigestTest(unittest.TestCase):
    def test_version_digests_identify_coverage(self):
        self.assertNotEqual(DICT_V1.digest, DICT_V2.digest)
        self.assertEqual(DICT_V1.version, "dict-v1")
        self.assertEqual(DICT_V2.version, "dict-v2")
        self.assertEqual(len(DICT_V1.terms), len(DICT_V2.terms))
        self.assertNotEqual(DICT_V1.terms[1], DICT_V2.terms[1])


if __name__ == "__main__":
    unittest.main()
