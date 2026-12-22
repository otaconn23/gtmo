import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import sys
import unittest
from pathlib import Path


from gtmo.data import  extract_filename_date, parse_taken_dt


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



import sys
import unittest
from datetime import datetime
from pathlib import Path


from gtmo.data import  _album_key, _filename_aliases, lookup_csv_match, _candidate_sidecar_names


class MetadataMatchingTests(unittest.TestCase):
    def test_album_keys_ignore_google_collision_suffixes(self):
        self.assertEqual(_album_key("Summer Trip (2)"), "summer trip")

    def test_filename_aliases_cover_takeout_collision_and_apostrophe_forms(self):
        aliases = _filename_aliases("Bob_s photo (1).jpg")
        self.assertIn("bob_s photo.jpg", aliases)
        self.assertIn("bob's photo.jpg", aliases)

    def test_exact_filename_match_and_collision_alias_match(self):
        dt = datetime(2024, 5, 14, 14, 32, 17)
        exact = lookup_csv_match({"photo.jpg": [(dt, 100, "Trip")]}, "photo.jpg", 100, "Trip")
        self.assertEqual(exact, (dt, "unique_filename", ""))
        alias = lookup_csv_match({"bob's photo.jpg": [(dt, 100, "Trip")]}, "Bob_s photo (1).jpg", 100, "Trip")
        self.assertEqual(alias[0], dt)
        self.assertEqual(alias[1], "collision_alias+album+size")

    def test_ambiguous_exact_matches_do_not_guess(self):
        rows = [(datetime(2024, 1, 1), 100, "A"), (datetime(2024, 1, 2), 200, "B")]
        result = lookup_csv_match({"photo.jpg": rows}, "photo.jpg", None, None)
        self.assertEqual(result[1], "ambiguous")


class SidecarNameTests(unittest.TestCase):
    def test_candidate_names_include_full_filename_and_stem_variants(self):
        names = _candidate_sidecar_names("IMG_1234.jpg")
        self.assertIn("img_1234.jpg.supplemental-metadata.json", names)
        self.assertIn("img_1234.supplemental-metadata.json", names)
        self.assertEqual(len(names), len(set(names)))


