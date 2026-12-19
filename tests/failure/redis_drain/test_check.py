"""The result parser must never equate every 201 with a confirmed token debit."""

import copy
import json
import unittest
from pathlib import Path

from check import assess, summary


class EvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = Path(__file__).resolve().parents[3] / "docs/evidence/redis-drain"
        cls.record = json.loads((folder / "results.json").read_text())
        cls.expected = json.loads((folder / "summary.json").read_text())

    def setUp(self):
        self.data = copy.deepcopy(self.record)
        self.rows = self.data["runs"]["candidate"][0]["rows"]

    def test_complete(self):
        self.assertEqual(summary(self.data), self.expected)

    def test_header_distinguishes_zero_from_fallback(self):
        self.rows[0][-1] = 0
        self.assertEqual(assess(self.rows)["unconfirmed"], 0)
        self.rows[0][-1] = -1
        self.assertEqual(assess(self.rows)["unconfirmed"], 1)
        self.rows[0][-1] = None
        self.assertEqual(assess(self.rows)["unconfirmed"], 1)

    def test_reject_loss(self):
        with self.assertRaises(ValueError):
            assess(self.rows[:-1])

    def test_reject_unconfirmed_even_with_updated_summary(self):
        self.rows[0][-1] = -1
        self.data["runs"]["candidate"][0]["summary"] = assess(self.rows)
        with self.assertRaisesRegex(ValueError, "unconfirmed"):
            summary(self.data)

    def test_reject_delayed_arrival(self):
        self.rows[18][1] += 2
        with self.assertRaises(ValueError):
            assess(self.rows)

    def test_reject_failed_offline_probe(self):
        self.data["faults"]["offline"] = {"201": 1, "503": 29}
        with self.assertRaisesRegex(ValueError, "disconnected"):
            summary(self.data)
