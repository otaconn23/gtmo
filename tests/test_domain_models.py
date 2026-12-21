import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import gtmo.domain.models as models
from gtmo.infrastructure.storage import StateStore as PackageStateStore

SPEC = importlib.util.spec_from_file_location("gtmo_domain_extraction_test", ROOT / "gtmo.py")
GTMO = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = GTMO
SPEC.loader.exec_module(GTMO)


class DomainModelExtractionTests(unittest.TestCase):
    def test_legacy_cli_imports_the_canonical_package_models(self):
        self.assertIs(GTMO.Config, models.Config)
        self.assertIs(GTMO.MediaItem, models.MediaItem)
        self.assertIs(GTMO.MetadataRecord, models.MetadataRecord)
        self.assertIs(GTMO.RunStats, models.RunStats)
        self.assertIs(GTMO.StateStore, PackageStateStore)

    def test_media_sets_and_config_paths_remain_unchanged(self):
        self.assertIn(".jpg", models.PHOTO_EXTS)
        self.assertIn(".mp4", models.VIDEO_EXTS)
        self.assertIn(".jpg", models.MEDIA_EXTS)
        config = models.Config(target_dir=Path("/tmp/gtmo"))
        self.assertEqual(config.state_db.name, "state.db")
        self.assertEqual(config.manifest_json.name, "manifest_export.json")


if __name__ == "__main__":
    unittest.main()
