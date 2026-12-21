import sys
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from gtmo.domain.matching import _album_key, _filename_aliases, lookup_csv_match
from gtmo.domain.sidecars import _candidate_sidecar_names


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


if __name__ == "__main__":
    unittest.main()
