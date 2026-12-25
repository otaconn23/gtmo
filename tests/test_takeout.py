import hashlib
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from gtmo import android, takeout


class TakeoutArchiveGroupingTests(unittest.TestCase):
    def test_numbered_parts_are_sorted_and_missing_parts_are_reported(self):
        root = Path("exports")
        archives = [
            root / "Takeout-20240514T120000Z-003.zip",
            root / "Takeout-20240514T120000Z-001.zip",
            root / "OtherExport.zip",
        ]

        groups = takeout.group_takeout_archives(archives)

        self.assertEqual(len(groups), 2)
        numbered = next(group for group in groups if group["group"] == "Takeout-20240514T120000Z")
        standalone = next(group for group in groups if group["group"] == "OtherExport")
        self.assertEqual(numbered["parts"], [1, 3])
        self.assertEqual(numbered["missing_parts_between_found"], [2])
        self.assertEqual(
            [path.name for path in numbered["archives"]],
            ["Takeout-20240514T120000Z-001.zip", "Takeout-20240514T120000Z-003.zip"],
        )
        self.assertEqual(standalone["archives"], [root / "OtherExport.zip"])
        self.assertEqual(standalone["missing_parts_between_found"], [])

    def test_duplicate_numbered_parts_are_identified(self):
        archives = [
            Path("Takeout-20240514T120000Z-001.zip"),
            Path("takeout-20240514t120000z-001.zip"),
        ]

        groups = takeout.group_takeout_archives(archives)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["duplicate_parts"], [1])


class AtomicExtractionTests(unittest.TestCase):
    def test_member_is_published_only_after_size_crc_and_hash_validation(self):
        payload = b"GTMO atomic extraction verification"
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            archive_path = root / "takeout.zip"
            destination = root / "Album" / "photo.jpg"
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("Takeout/Google Photos/Album/photo.jpg", payload)

            with zipfile.ZipFile(archive_path, "r") as archive:
                member = archive.infolist()[0]
                size, crc, digest = takeout._extract_zip_member_atomic(archive, member, destination)

            self.assertEqual(destination.read_bytes(), payload)
            self.assertEqual(size, len(payload))
            self.assertEqual(crc, member.CRC)
            self.assertEqual(digest, hashlib.sha256(payload).hexdigest())
            self.assertFalse(destination.with_name(destination.name + ".partial").exists())

    def test_bad_crc_does_not_replace_existing_output_or_leave_partial_file(self):
        payload = b"new archive contents"
        original = b"previous verified output"
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            archive_path = root / "takeout.zip"
            destination = root / "Album" / "photo.jpg"
            destination.parent.mkdir(parents=True)
            destination.write_bytes(original)
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("Takeout/Google Photos/Album/photo.jpg", payload)

            with zipfile.ZipFile(archive_path, "r") as archive:
                member = archive.infolist()[0]
                member.CRC ^= 1
                with self.assertRaises(zipfile.BadZipFile):
                    takeout._extract_zip_member_atomic(archive, member, destination)

            self.assertEqual(destination.read_bytes(), original)
            self.assertFalse(destination.with_name(destination.name + ".partial").exists())


class TakeoutExtractionIntegrationTests(unittest.TestCase):
    def test_missing_archive_entries_extract_directly_to_album_and_json_roots(self):
        media = b"GTMO direct album extraction"
        sidecar = b'{"photoTakenTime":{"timestamp":"1715697137"}}'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            archive_path = root / "Takeout-20240514T120000Z-001.zip"
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("Takeout/Google Photos/Summer Trip/IMG_20240514.jpg", media)
                archive.writestr(
                    "Takeout/Google Photos/Summer Trip/IMG_20240514.jpg.supplemental-metadata.json",
                    sidecar,
                )

            config = takeout.Config(target_dir=root)
            stage_roots = takeout.extract_archives(config, None, [archive_path])

            self.assertEqual(
                (root / "Summer Trip" / "IMG_20240514.jpg").read_bytes(),
                media,
            )
            self.assertEqual(
                (root / "json" / "IMG_20240514.jpg.supplemental-metadata.json").read_bytes(),
                sidecar,
            )
            self.assertTrue(stage_roots)
            self.assertTrue(all(not stage_root.exists() for stage_root in stage_roots))
            self.assertFalse(any(path.name.startswith("_stage_") for path in root.iterdir()))


class FlattenedAlbumIndexTests(unittest.TestCase):
    def test_index_finds_flattened_media_json_and_legacy_recovery_folders(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            album = root / "Summer Trip"
            album.mkdir()
            photo = album / "IMG_20240514.jpg"
            photo.write_bytes(b"photo")

            json_root = root / "json" / "Summer Trip"
            json_root.mkdir(parents=True)
            sidecar = json_root / "IMG_20240514.jpg.json"
            sidecar.write_text('{"photoTakenTime":{"timestamp":"1715697137"}}', encoding="utf-8")

            (root / "_stage_legacy").mkdir()
            (root / "Takeout-legacy").mkdir()
            (root / "metadata.csv").write_text("filename,size", encoding="utf-8")

            index = takeout.FlattenedAlbumIndex(root)

            found_media = index.find_media("Summer Trip", photo.name)
            self.assertEqual(len(found_media), 1)
            self.assertTrue(found_media[0].samefile(photo))
            found_sidecars = index.find_json(sidecar.name)
            self.assertEqual(len(found_sidecars), 1)
            self.assertTrue(found_sidecars[0].samefile(sidecar))
            self.assertTrue(index.album_dirs["summer trip"].samefile(album))
            self.assertEqual([path.name for path in index.stage_dirs], ["_stage_legacy"])
            self.assertEqual([path.name for path in index.takeout_dirs], ["Takeout-legacy"])
            self.assertEqual(len(index.metadata_files), 1)
            self.assertTrue(index.metadata_files[0].samefile(root / "metadata.csv"))


class RecoveryCheckpointTests(unittest.TestCase):
    def test_run_stage_and_archive_state_survive_checkpoint_reopen(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            root.mkdir(exist_ok=True)
            archive = root / "takeout.zip"
            with zipfile.ZipFile(archive, "w") as zipped:
                zipped.writestr("Takeout/Google Photos/Album/photo.jpg", b"photo")

            checkpoint = takeout.RecoveryCheckpoint(root)
            checkpoint.begin_run("organize")
            checkpoint.stage_started("extract")
            checkpoint.stage_completed("extract")
            checkpoint.archive_progress(archive, group="Takeout", status="verified", extracted_entries=1)
            checkpoint.finish_run()

            restored = takeout.RecoveryCheckpoint(root)
            last_run = restored.data["last_run"]
            self.assertEqual(last_run["status"], "completed")
            self.assertEqual(last_run["stages"]["extract"]["status"], "completed")
            self.assertEqual(last_run["archives"][archive.name]["status"], "verified")
            self.assertTrue(last_run["run_id"])


class AndroidReconnectTests(unittest.TestCase):
    def test_restart_accepts_only_the_requested_authorized_device(self):
        stopped = android.subprocess.CompletedProcess(["adb", "kill-server"], 0, "", "")
        started = android.subprocess.CompletedProcess(["adb", "start-server"], 0, "daemon started", "")
        devices = android.subprocess.CompletedProcess(
            ["adb", "devices", "-l"],
            0,
            "List of devices attached\ndevice-serial device product:dm1q model:SM_S911W\n",
            "",
        )

        with (
            patch.object(android.subprocess, "run", side_effect=[stopped, started, devices]) as run,
            patch.object(android.time, "sleep"),
        ):
            ready, detail = android._restart_adb_server(Path("adb"), "device-serial")

        self.assertTrue(ready)
        self.assertEqual(detail, "")
        self.assertEqual(run.call_count, 3)
        self.assertEqual(run.call_args_list[2].args[0], ["adb", "devices", "-l"])

    def test_adb_command_retries_after_server_reconnect(self):
        disconnected = android.subprocess.CompletedProcess(
            ["adb"], 1, "", "cannot connect to 127.0.0.1:5037"
        )
        recovered = android.subprocess.CompletedProcess(["adb"], 0, "pushed", "")

        with (
            patch.object(android.subprocess, "run", side_effect=[disconnected, recovered]) as run,
            patch.object(android._engine, "ADB_RECOVERY_ATTEMPTS", 2),
            patch.object(android._engine, "ADB_RECOVERY_WAIT_SECONDS", (0,)),
            patch.object(android._engine, "_restart_adb_server", return_value=(True, "")) as restart,
            patch.object(android._engine, "msg"),
            patch.object(android.time, "sleep"),
        ):
            result = android.adb_run(Path("adb"), "device-serial", "push", "photo.jpg", "/sdcard/DCIM/photo.jpg")

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "pushed")
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].args[0], run.call_args_list[1].args[0])
        restart.assert_called_once_with(Path("adb"), "device-serial")

    def test_unrecoverable_adb_disconnect_returns_failure_without_retrying_push(self):
        disconnected = android.subprocess.CompletedProcess(
            ["adb"], 1, "", "daemon still not running"
        )

        with (
            patch.object(android.subprocess, "run", return_value=disconnected) as run,
            patch.object(android._engine, "ADB_RECOVERY_ATTEMPTS", 2),
            patch.object(android._engine, "_restart_adb_server", return_value=(False, "phone not authorized")),
            patch.object(android._engine, "msg"),
        ):
            result = android.adb_run(Path("adb"), "device-serial", "push", "photo.jpg", "/sdcard/DCIM/photo.jpg")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("phone not authorized", result.stderr)
        run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
