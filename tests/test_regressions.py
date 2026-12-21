import hashlib
import importlib.util
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("gtmo_under_test", ROOT / "gtmo.py")
GTMO = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = GTMO
SPEC.loader.exec_module(GTMO)


class MetadataCacheTests(unittest.TestCase):
    def test_cache_round_trip_preserves_stable_media_keys(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = GTMO.StateStore(root)
            csv_path = root / "metadata.csv"
            record = GTMO.MetadataRecord(
                source_file="metadata.csv", row_number=1, name="photo.jpg", size=12,
                album="Album", taken_dt=datetime(2024, 1, 2),
                media_key="media-1", dedup_key="dedup-1",
            )
            store.save_metadata_cache(csv_path, "source-hash", [record])
            loaded = store.load_metadata_cache(csv_path, "source-hash")
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].media_key, "media-1")
            self.assertEqual(loaded[0].dedup_key, "dedup-1")


class AndroidBatchVerificationTests(unittest.TestCase):
    def _run(self, remote_hash):
        temp = tempfile.TemporaryDirectory()
        source = Path(temp.name) / "photo.jpg"
        source.write_bytes(b"GTMO verification test")
        before = source.stat()
        item = SimpleNamespace(
            path=source,
            capture_dt=datetime.fromtimestamp(before.st_mtime).astimezone(),
        )
        record = GTMO.AndroidTransferRecord(
            item=item, remote_path="/sdcard/DCIM/photo.jpg", transfer_status="pushed"
        )
        expected_epoch = int(GTMO._expected_remote_datetime(item).timestamp())
        output = f"GTMO_RESULT_0={before.st_size},{expected_epoch},{remote_hash}\n"
        fake = SimpleNamespace(returncode=0, stdout=output, stderr="")
        with patch.object(GTMO, "adb_shell", return_value=fake) as adb:
            failure = GTMO._verify_android_transfer_batch(
                SimpleNamespace(adb_path=Path("adb"), device_serial="test"), [record]
            )
            command = adb.call_args.args[2]
        return temp, source, record, failure, command

    def test_matching_hash_verifies_and_then_deletes_source(self):
        digest = hashlib.sha256(b"GTMO verification test").hexdigest()
        temp, source, record, failure, command = self._run(digest)
        try:
            self.assertIsNone(failure)
            self.assertEqual(record.integrity_status, "verified")
            self.assertEqual(record.remote_sha256, digest)
            self.assertEqual(record.source_delete_status, "deleted_after_verification")
            self.assertFalse(source.exists())
            self.assertIn("sha256sum", command)
        finally:
            temp.cleanup()

    def test_mismatched_hash_retains_source(self):
        temp, source, record, failure, _ = self._run("0" * 64)
        try:
            self.assertIs(failure, record)
            self.assertEqual(record.integrity_status, "failed")
            self.assertEqual(record.source_delete_status, "retained")
            self.assertTrue(source.exists())
        finally:
            temp.cleanup()



class EngineCancellationTests(unittest.TestCase):
    def test_cancellation_is_observed_before_the_next_operation_block(self):
        class Config:
            target_dir = Path("unused")

        called = []
        recipe = GTMO.WorkflowRecipe("cancel-test", ("cancel-test-block",))
        GTMO.OPERATION_BLOCKS["cancel-test-block"] = GTMO.OperationBlock(
            "cancel-test-block", lambda context: called.append(True)
        )
        GTMO.reset_cancel_request()
        GTMO.request_cancel()
        try:
            with self.assertRaises(GTMO.WorkflowCancelled):
                GTMO.execute_workflow(GTMO.PipelineContext(Config(), "PREVIEW"), recipe)
            self.assertEqual(called, [])
        finally:
            GTMO.reset_cancel_request()
            GTMO.OPERATION_BLOCKS.pop("cancel-test-block", None)


class ProgressCancellationTests(unittest.TestCase):
    def test_progress_stops_at_safe_item_boundary(self):
        GTMO.reset_cancel_request()
        progress = GTMO.Progress("test", 4)
        GTMO.request_cancel()
        try:
            with self.assertRaises(GTMO.WorkflowCancelled):
                progress.step()
            self.assertTrue(progress.finished)
            self.assertTrue(progress._timer_stop.is_set())
        finally:
            GTMO.reset_cancel_request()

    def test_android_batch_progress_defers_cancel_until_verification(self):
        GTMO.reset_cancel_request()
        progress = GTMO.Progress("ADB batch", 2, cancellable=False)
        GTMO.request_cancel()
        try:
            progress.step()
            self.assertEqual(progress.current, 1)
            self.assertFalse(progress.finished)
        finally:
            progress.done()
            GTMO.reset_cancel_request()


if __name__ == "__main__":
    unittest.main()
