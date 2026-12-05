import unittest

from page_codec_validator.codec import (
    decode_tuple,
    encode_tuple,
    compress_value_map,
)
from page_codec_validator.model import (
    CodecError,
    DictionaryVersion,
    Segment,
)


class CodecRoundTripTest(unittest.TestCase):
    def setUp(self):
        self.dictionary = DictionaryVersion(
            version="v1",
            terms=("order", "alice", "active"),
        )

    def test_token_and_literal_segments_round_trip(self):
        record = encode_tuple(
            7,
            ("order-42", "alice@example.com", "active"),
            self.dictionary,
        )
        decoded = decode_tuple(record, self.dictionary)
        self.assertEqual(
            decoded.values,
            ("order-42", "alice@example.com", "active"),
        )
        self.assertEqual(decoded.offset, 7)
        self.assertEqual(decoded.digest, record.plaintext_digest)
        self.assertIn(1, record.token_ids)
        self.assertIn(2, record.token_ids)
        self.assertIn(3, record.token_ids)

    def test_longest_dictionary_term_wins(self):
        dictionary = DictionaryVersion(
            version="v-long",
            terms=("active", "active-status"),
        )
        record = encode_tuple(1, ("active-status",), dictionary)
        self.assertEqual(record.token_ids, (2,))
        self.assertEqual(decode_tuple(record, dictionary).values, ("active-status",))

    def test_unknown_token_raises_codec_error(self):
        record = encode_tuple(1, ("alpha",), self.dictionary)
        broken = type(record)(
            offset=record.offset,
            fields=((Segment.token(99),),),
            dictionary_version=record.dictionary_version,
            plaintext_digest=record.plaintext_digest,
            compressed_digest=record.compressed_digest,
            wire=record.wire,
        )
        with self.assertRaises(CodecError):
            decode_tuple(broken, self.dictionary)

    def test_block_map_rejects_duplicate_offsets(self):
        block = compress_value_map(
            "block-dup",
            "page-dup",
            self.dictionary,
            [(1, ("order",)), (2, ("alice",))],
        )
        first_chunk = block.chunks[0]
        duplicate_chunk = type(first_chunk)(
            chunk_id="duplicate",
            offsets=(1,),
            records=(first_chunk.records[0],),
            write_complete=True,
            bytes_written=first_chunk.bytes_written,
            bytes_expected=first_chunk.bytes_expected,
            checksum=first_chunk.checksum,
        )
        block.chunks = (first_chunk, duplicate_chunk)
        with self.assertRaises(CodecError):
            block.record_map()


class DictionaryVersionCodecTest(unittest.TestCase):
    def test_same_token_id_can_mean_different_text(self):
        old = DictionaryVersion(version="old", terms=("alpha", "beta"))
        new = DictionaryVersion(version="new", terms=("gamma", "delta"))
        record = encode_tuple(1, ("alpha", "beta"), old)

        correct = decode_tuple(record, old)
        wrong = decode_tuple(record, new)

        self.assertEqual(correct.values, ("alpha", "beta"))
        self.assertEqual(wrong.values, ("gamma", "delta"))
        self.assertEqual(record.token_ids, (1, 2))
        self.assertNotEqual(correct.digest, wrong.digest)
        self.assertTrue(wrong.digest.startswith("sha256:"))

    def test_dictionary_digest_changes_with_terms(self):
        old = DictionaryVersion(version="v", terms=("alpha", "beta"))
        changed = DictionaryVersion(version="v", terms=("alpha", "gamma"))
        self.assertNotEqual(old.digest, changed.digest)
        self.assertEqual(
            DictionaryVersion(version="v", terms=("alpha", "beta")).digest,
            old.digest,
        )


if __name__ == "__main__":
    unittest.main()
