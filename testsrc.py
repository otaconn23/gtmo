import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import gtmo


class ExistingMediaFolderTests(unittest.TestCase):
    def test_folder_without_takeout_metadata_is_inventoried_and_dates_resolved(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            photo = root / "IMG_20240514_143217.jpg"
            video = root / "VID_20240515_100000.mp4"
            photo.write_bytes(b"photo")
            video.write_bytes(b"video")

            config = gtmo.Config(target_dir=root)
            context = gtmo.PipelineContext(config, "FOLDER DATE PREVIEW")
            gtmo._block_load_repair_inventory(context)

            self.assertEqual(context.state["metadata_records"], [])
            self.assertEqual(len(context.state["items"]), 2)

            gtmo.resolve_dates(
                context.state["items"],
                context.state["csv_map"],
                context.state["json_index"],
                {},
            )

            items = {item.name: item for item in context.state["items"]}
            self.assertEqual(items[photo.name].media_type, gtmo.MediaType.PHOTO)
            self.assertEqual(items[video.name].media_type, gtmo.MediaType.VIDEO)
            self.assertEqual(items[photo.name].capture_dt, datetime(2024, 5, 14, 14, 32, 17))
            self.assertEqual(items[video.name].capture_dt, datetime(2024, 5, 15, 10, 0, 0))
            self.assertEqual(items[photo.name].date_source, gtmo.DateSource.FILENAME)
            self.assertEqual(items[video.name].date_source, gtmo.DateSource.FILENAME)

            gtmo.write_metadata_accounting(
                config, [], context.state["items"], gtmo.RunStats(), "DATE REPAIR PREVIEW"
            )
            report = (root / "summary.txt").read_text(encoding="utf-8")
            self.assertIn("MEDIA FOLDER INVENTORY", report)
            self.assertIn("Reference metadata.csv rows read: 0", report)
            self.assertNotIn("GOOGLE PHOTOS INVENTORY", report)
            self.assertNotIn("TAKEOUT MEDIA INVENTORY", report)


if __name__ == "__main__":
    unittest.main()
