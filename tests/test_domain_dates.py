import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from gtmo.domain.dates import extract_filename_date, parse_taken_dt


class CaptureDateParsingTests(unittest.TestCase):
    def test_takeout_iso_timestamp_and_millisecond_offset(self):
        self.assertEqual(
            parse_taken_dt("2024-05-14T14:32:17", "3600000"),
            __import__("datetime").datetime(2024, 5, 14, 15, 32, 17),
        )

    def test_takeout_legacy_timestamp_format(self):
        self.assertEqual(
            parse_taken_dt("2024:05:14 14:32:17"),
            __import__("datetime").datetime(2024, 5, 14, 14, 32, 17),
        )

    def test_invalid_dates_are_rejected(self):
        self.assertIsNone(parse_taken_dt("not a date"))
        self.assertIsNone(parse_taken_dt("2024-13-50T99:99:99"))

    def test_filename_date_patterns_preserve_time_when_available(self):
        self.assertEqual(
            extract_filename_date("IMG_20240514_143217.jpg"),
            __import__("datetime").datetime(2024, 5, 14, 14, 32, 17),
        )
        self.assertEqual(
            extract_filename_date("PXL_20240514.jpg"),
            __import__("datetime").datetime(2024, 5, 14, 12, 0, 0),
        )

    def test_impossible_filename_dates_are_rejected(self):
        self.assertIsNone(extract_filename_date("IMG_20241350_143217.jpg"))


if __name__ == "__main__":
    unittest.main()
