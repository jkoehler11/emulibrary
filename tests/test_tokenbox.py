"""The AES-128-CBC and machine-salted token DuckStation reads back.

The vectors are FIPS-197 (one block) and NIST SP 800-38A (four blocks), so the
cipher is checked against published values rather than against itself.  The
DuckStation token expectation was produced by its own ``src/common/thirdparty/
aes.cpp`` with the same key and IV.
"""
from __future__ import annotations

import base64
import unittest
from unittest import mock

from emulibrary.core import tokenbox


class CipherTests(unittest.TestCase):
    def test_fips_197_vector(self):
        key = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
        block = bytes.fromhex("00112233445566778899aabbccddeeff")
        self.assertEqual(tokenbox.encrypt_block(block, tokenbox._expand_key(key)).hex(),
                         "69c4e0d86a7b0430d8cdb78070b4c55a")

    def test_nist_sp_800_38a_cbc_vector(self):
        key = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
        iv = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
        plaintext = bytes.fromhex(
            "6bc1bee22e409f96e93d7e117393172a"
            "ae2d8a571e03ac9c9eb76fac45af8e51"
            "30c81c46a35ce411e5fbc1191a0a52ef"
            "f69f2445df4f9b17ad2b417be66c3710"
        )
        self.assertEqual(
            tokenbox.encrypt_cbc(key, iv, plaintext).hex(),
            "7649abac8119b246cee98e9b12e9197d"
            "5086cb9b507219ee95db113a917678b2"
            "73bed6b8e3c1743b7116e69e22229516"
            "3ff1caa1681fac09120eca307586e1a7",
        )

    def test_the_padding_must_cover_whole_blocks(self):
        with self.assertRaises(ValueError):
            tokenbox.encrypt_cbc(b"0" * 16, b"1" * 16, b"five")


class DuckStationTokenTests(unittest.TestCase):
    def test_a_token_is_encrypted_with_the_machine_key(self):
        with mock.patch.object(tokenbox, "machine_key", return_value="machine-id\n"):
            value = tokenbox.duckstation_token("tyugw6YLdh8A7H2h", "james")
        self.assertEqual(value, "znXdW8o7P3rveWeFRVtXRw==")
        self.assertEqual(len(base64.b64decode(value)), 16)

    def test_the_username_salts_the_key(self):
        with mock.patch.object(tokenbox, "machine_key", return_value="machine-id\n"):
            first = tokenbox.duckstation_token("tyugw6YLdh8A7H2h", "james")
            second = tokenbox.duckstation_token("tyugw6YLdh8A7H2h", "amy")
        self.assertNotEqual(first, second)

    def test_a_short_token_is_zero_padded_to_one_block(self):
        with mock.patch.object(tokenbox, "machine_key", return_value="machine-id\n"):
            value = tokenbox.duckstation_token("short", "james")
        self.assertEqual(value, "gLFu009pQDe34fTY6282Sw==")
        self.assertEqual(len(base64.b64decode(value)), 16)

    def test_a_machine_without_an_identifier_cannot_be_written(self):
        with mock.patch.object(tokenbox, "machine_key", return_value=""):
            with self.assertRaises(ValueError):
                tokenbox.duckstation_token("tyugw6YLdh8A7H2h", "james")


if __name__ == "__main__":
    unittest.main()
