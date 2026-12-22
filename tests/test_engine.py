import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import hashlib
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import sys

from gtmo.tools import (
    ComponentArtifact, ComponentInstallError, ComponentManager,
    PlatformTarget, application_data_dir, detect_platform, executable_name,
    ProcessFailure, ProcessLaunchError, ProcessResult, SubprocessRunner,
)


class PlatformDetectionTests(unittest.TestCase):
    def test_platform_and_architecture_aliases(self):
        self.assertEqual(detect_platform("win32", "AMD64"), PlatformTarget("windows", "x86_64"))
        self.assertEqual(detect_platform("darwin", "aarch64"), PlatformTarget("macos", "arm64"))
        self.assertEqual(detect_platform("linux", "armv7l"), PlatformTarget("linux", "armv7"))

    def test_application_data_paths_follow_platform_conventions(self):
        home = Path("/home/tester")
        normalize = lambda path: str(path).replace("\\", "/")
        self.assertEqual(
            normalize(application_data_dir(target=PlatformTarget("macos", "arm64"), home=home)),
            "/home/tester/Library/Application Support/GTMO",
        )
        self.assertEqual(
            normalize(application_data_dir(
                target=PlatformTarget("linux", "x86_64"),
                env={"XDG_DATA_HOME": "/data"}, home=home,
            )),
            "/data/GTMO",
        )
        self.assertEqual(
            normalize(application_data_dir(
                target=PlatformTarget("windows", "x86_64"),
                env={"LOCALAPPDATA": "C:/Users/test/AppData/Local"}, home=home,
            )),
            "C:/Users/test/AppData/Local/GTMO",
        )

    def test_executable_name_only_adds_windows_suffix(self):
        self.assertEqual(executable_name("adb", PlatformTarget("windows", "x86_64")), "adb.exe")
        self.assertEqual(executable_name("adb", PlatformTarget("linux", "x86_64")), "adb")


class ProcessRunnerTests(unittest.TestCase):
    def test_process_uses_argument_vector_without_shell(self):
        completed = type("Completed", (), {"returncode": 0, "stdout": "ok", "stderr": ""})()
        with patch("gtmo.tools.subprocess.run", return_value=completed) as run:
            result = SubprocessRunner(PlatformTarget("linux", "x86_64")).run(["tool", "a b"], check=True)
        self.assertEqual(result, ProcessResult(("tool", "a b"), 0, "ok", ""))
        self.assertFalse(run.call_args.kwargs["shell"])
        self.assertEqual(run.call_args.args[0], ["tool", "a b"])

    def test_nonzero_exit_can_be_raised_as_structured_failure(self):
        completed = type("Completed", (), {"returncode": 7, "stdout": "", "stderr": "failed"})()
        with patch("gtmo.tools.subprocess.run", return_value=completed):
            with self.assertRaises(ProcessFailure) as caught:
                SubprocessRunner().run(["tool"], check=True)
        self.assertEqual(caught.exception.result.returncode, 7)

    def test_launch_failure_is_normalized(self):
        with patch("gtmo.tools.subprocess.run", side_effect=FileNotFoundError("missing")):
            with self.assertRaises(ProcessLaunchError):
                SubprocessRunner().run(["missing-tool"])


class ComponentManagerTests(unittest.TestCase):
    def _archive(self, path):
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("platform-tools/adb", b"adb-binary-placeholder")
            archive.writestr("platform-tools/NOTICE.txt", b"license notice")
            archive.writestr("unneeded/readme.txt", b"not installed")
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _artifact(self, digest, **overrides):
        values = dict(
            component_id="android-platform-tools",
            version="37.0.1",
            target="windows-x86_64",
            source_url="https://dl.google.com/android/repository/platform-tools.zip",
            sha256=digest,
            archive_format="zip",
            executable="platform-tools/adb",
            include_paths=("platform-tools/adb", "platform-tools/NOTICE.txt"),
            required_files=("platform-tools/adb", "platform-tools/NOTICE.txt"),
        )
        values.update(overrides)
        return ComponentArtifact(**values)

    def test_installs_only_declared_files_and_reuses_verified_offline_install(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            archive_path = base / "release.zip"
            digest = self._archive(archive_path)
            calls = []

            def downloader(url, destination, limit, hosts):
                calls.append(url)
                destination.write_bytes(archive_path.read_bytes())

            manager = ComponentManager(
                base / "managed", allowed_hosts=("dl.google.com",), downloader=downloader
            )
            artifact = self._artifact(digest)
            installed = manager.install(artifact)
            self.assertTrue(installed.executable_path.is_file())
            self.assertTrue((installed.directory / "platform-tools" / "NOTICE.txt").is_file())
            self.assertFalse((installed.directory / "unneeded").exists())
            self.assertEqual(manager.install(artifact), installed)
            self.assertEqual(len(calls), 1)

    def test_rejects_unapproved_hosts_before_download(self):
        with tempfile.TemporaryDirectory() as temp:
            calls = []
            manager = ComponentManager(
                Path(temp), allowed_hosts=("dl.google.com",),
                downloader=lambda *args: calls.append(args),
            )
            artifact = self._artifact("a" * 64, source_url="https://example.invalid/tool.zip")
            with self.assertRaises(ComponentInstallError):
                manager.install(artifact)
            self.assertEqual(calls, [])

    def test_rejects_http_and_invalid_archive_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            manager = ComponentManager(Path(temp), allowed_hosts=("dl.google.com",))
            artifact = self._artifact("a" * 64, source_url="http://dl.google.com/tool.zip")
            with self.assertRaises(ComponentInstallError):
                manager.install(artifact)
            unsafe_artifact = self._artifact("a" * 64, include_paths=("../outside",))
            with self.assertRaises(ComponentInstallError):
                unsafe_artifact.validate()

    def test_rejects_digest_mismatch_without_installing(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            archive_path = base / "release.zip"
            self._archive(archive_path)
            manager = ComponentManager(
                base / "managed", allowed_hosts=("dl.google.com",),
                downloader=lambda url, destination, limit, hosts: destination.write_bytes(archive_path.read_bytes()),
            )
            with self.assertRaises(ComponentInstallError):
                manager.install(self._artifact("0" * 64))
            self.assertFalse((base / "managed" / "android-platform-tools" / "37.0.1").exists())

    def test_requires_explicit_acceptance_for_licensed_download(self):
        with tempfile.TemporaryDirectory() as temp:
            calls = []
            manager = ComponentManager(
                Path(temp), allowed_hosts=("dl.google.com",),
                downloader=lambda *args: calls.append(args),
            )
            artifact = self._artifact(
                "a" * 64, requires_license_acceptance=True,
                license_name="Android SDK licence", license_url="https://developer.android.com/studio/terms",
            )
            with self.assertRaises(ComponentInstallError):
                manager.install(artifact)
            self.assertEqual(calls, [])


    def test_accepts_publisher_sha1_and_records_local_sha256(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            archive_path = base / "release.zip"
            digest = self._archive(archive_path)
            from gtmo.tools import _sha1_file
            sha1 = _sha1_file(archive_path)

            def downloader(url, destination, limit, hosts):
                destination.write_bytes(archive_path.read_bytes())

            manager = ComponentManager(base / "managed", allowed_hosts=("dl.google.com",), downloader=downloader)
            artifact = self._artifact(None, source_sha1=sha1)
            installed = manager.install(artifact)
            self.assertEqual(installed.artifact_sha256, digest)
            self.assertEqual(installed.source_sha1, sha1)
            self.assertEqual(manager.install(artifact), installed)

    def test_rejects_mismatched_publisher_sha1(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            archive_path = base / "release.zip"
            self._archive(archive_path)
            manager = ComponentManager(
                base / "managed", allowed_hosts=("dl.google.com",),
                downloader=lambda url, destination, limit, hosts: destination.write_bytes(archive_path.read_bytes()),
            )
            artifact = self._artifact(None, source_sha1="0" * 40)
            with self.assertRaises(ComponentInstallError):
                manager.install(artifact)
            self.assertFalse((base / "managed" / "android-platform-tools" / "37.0.1").exists())



    def test_installs_companion_directory_and_renames_command_executable(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            archive_path = base / "exiftool.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("package/exiftool(-k).exe", b"exiftool")
                archive.writestr("package/exiftool_files/perl.dll", b"perl-runtime")
                archive.writestr("unused/readme.txt", b"unused")
            digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
            manager = ComponentManager(
                base / "managed", allowed_hosts=("sourceforge.net",),
                downloader=lambda url, destination, limit, hosts: destination.write_bytes(archive_path.read_bytes()),
            )
            artifact = ComponentArtifact(
                component_id="exiftool", version="13.69", target="windows-x86_64",
                source_url="https://sourceforge.net/projects/exiftool/files/exiftool-13.69_64.zip/download",
                sha256=digest, archive_format="zip", executable="exiftool.exe",
                include_paths=("package/exiftool(-k).exe", "package/exiftool_files/"),
                required_files=("exiftool.exe", "package/exiftool_files/perl.dll"),
                renames=(("package/exiftool(-k).exe", "exiftool.exe"),),
            )
            installed = manager.install(artifact)
            self.assertTrue(installed.executable_path.is_file())
            self.assertTrue((installed.directory / "package" / "exiftool_files" / "perl.dll").is_file())
            self.assertFalse((installed.directory / "unused").exists())



    def test_selective_install_ignores_unselected_archive_links(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            archive_path = base / "release.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("platform-tools/adb", b"adb-binary")
                info = zipfile.ZipInfo("unused/link")
                info.create_system = 3
                info.external_attr = (0o120777 << 16)
                archive.writestr(info, "target")
            digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
            manager = ComponentManager(
                base / "managed", allowed_hosts=("dl.google.com",),
                downloader=lambda url, destination, limit, hosts: destination.write_bytes(archive_path.read_bytes()),
            )
            artifact = self._artifact(
                digest,
                executable="platform-tools/adb",
                include_paths=("platform-tools/adb",),
                required_files=("platform-tools/adb",),
            )
            installed = manager.install(artifact)
            self.assertTrue(installed.executable_path.is_file())


    def test_installed_manifest_is_not_reused_when_required_companion_file_is_missing(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            archive_path = base / "release.zip"
            digest = self._archive(archive_path)

            def downloader(url, destination, limit, hosts):
                destination.write_bytes(archive_path.read_bytes())

            manager = ComponentManager(
                base / "managed", allowed_hosts=("dl.google.com",), downloader=downloader
            )
            artifact = self._artifact(digest)
            installed = manager.install(artifact)
            (installed.directory / "platform-tools" / "NOTICE.txt").unlink()
            self.assertIsNone(manager.find_installed(artifact.component_id, artifact.version))



import sys
import unittest
from pathlib import Path


from gtmo import data as models
from gtmo import engine as GTMO
from gtmo.store import StateStore as PackageStateStore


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



import hashlib
import io
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request


from gtmo.tools import (
    ComponentInstallError, _ApprovedRedirectHandler, PlatformTarget,
    OfficialComponentProvider, _find_exiftool_sha256, _select_sdk_platform_tools,
)


class PublisherMetadataTests(unittest.TestCase):
    def test_exiftool_checksum_is_selected_by_exact_filename(self):
        text = """
SHA256 (Image-ExifTool-13.69.tar.gz) = aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
SHA256 (exiftool-13.69_64.zip) = bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
"""
        self.assertEqual(
            _find_exiftool_sha256(text, "exiftool-13.69_64.zip"),
            "b" * 64,
        )

    def test_google_sdk_metadata_supports_default_xml_namespace_and_selects_stable(self):
        xml = b"""<?xml version="1.0"?>
<sdk:sdk-repository xmlns:sdk="urn:android">
  <sdk:remotePackage path="platform-tools">
    <sdk:revision><sdk:major>37</sdk:major><sdk:minor>0</sdk:minor><sdk:micro>2</sdk:micro></sdk:revision>
    <sdk:archives><sdk:archive><sdk:host-os>windows</sdk:host-os>
      <sdk:complete><sdk:checksum type="sha1">1111111111111111111111111111111111111111</sdk:checksum>
      <sdk:url>platform-tools_r37.0.2-win.zip</sdk:url></sdk:complete>
    </sdk:archive></sdk:archives>
  </sdk:remotePackage>
  <sdk:remotePackage path="platform-tools">
    <sdk:revision><sdk:major>37</sdk:major><sdk:minor>0</sdk:minor><sdk:micro>3</sdk:micro></sdk:revision>
    <sdk:archives><sdk:archive><sdk:host-os>windows</sdk:host-os>
      <sdk:complete><sdk:checksum type="sha-1">2222222222222222222222222222222222222222</sdk:checksum>
      <sdk:url>platform-tools_r37.0.3-win.zip</sdk:url></sdk:complete>
    </sdk:archive></sdk:archives>
  </sdk:remotePackage>
  <sdk:remotePackage path="platform-tools">
    <sdk:revision><sdk:major>37</sdk:major><sdk:minor>0</sdk:minor><sdk:micro>4</sdk:micro></sdk:revision>
    <sdk:archives><sdk:archive><sdk:host-os>windows</sdk:host-os>
      <sdk:complete><sdk:checksum>4444444444444444444444444444444444444444</sdk:checksum>
      <sdk:url>platform-tools_r37.0.4-win.zip</sdk:url></sdk:complete>
    </sdk:archive></sdk:archives>
  </sdk:remotePackage>
  <sdk:remotePackage path="platform-tools">
    <sdk:revision><sdk:major>99</sdk:major><sdk:minor>0</sdk:minor><sdk:micro>0</sdk:micro></sdk:revision>
    <sdk:channelRef ref="channel-2"/>
    <sdk:archives><sdk:archive><sdk:host-os>windows</sdk:host-os>
      <sdk:complete><sdk:checksum>5555555555555555555555555555555555555555</sdk:checksum>
      <sdk:url>platform-tools-preview.zip</sdk:url></sdk:complete>
    </sdk:archive></sdk:archives>
  </sdk:remotePackage>
</sdk:sdk-repository>"""
        version, digest, url = _select_sdk_platform_tools(xml, "windows")
        self.assertEqual(version, "37.0.4")
        self.assertEqual(digest, "4" * 40)
        self.assertEqual(url, "https://dl.google.com/android/repository/platform-tools_r37.0.4-win.zip")

    def test_unapproved_redirect_is_blocked_before_following(self):
        handler = _ApprovedRedirectHandler(("dl.google.com", ".dl.sourceforge.net"))
        request = Request("https://dl.google.com/tool.zip")
        with self.assertRaises(ComponentInstallError):
            handler.redirect_request(
                request, None, 302, "Found", {}, "https://malicious.invalid/redirect.zip"
            )
        accepted = handler.redirect_request(
            request, None, 302, "Found", {}, "https://mirror.dl.sourceforge.net/tool.zip"
        )
        self.assertEqual(accepted.full_url, "https://mirror.dl.sourceforge.net/tool.zip")


class OfficialComponentInstallTests(unittest.TestCase):
    def test_exiftool_windows_archive_is_verified_and_installed_with_companion_files(self):
        archive_bytes = io.BytesIO()
        with zipfile.ZipFile(archive_bytes, "w") as archive:
            archive.writestr("exiftool-13.69/exiftool(-k).exe", b"exiftool-executable")
            archive.writestr("exiftool-13.69/exiftool_files/perl532.dll", b"perl-runtime")
            archive.writestr("unneeded/readme.txt", b"not-needed")
        payload = archive_bytes.getvalue()
        digest = hashlib.sha256(payload).hexdigest()
        checksums = f"SHA256 (exiftool-13.69_64.zip) = {digest}\n".encode()

        with tempfile.TemporaryDirectory() as folder:
            provider = OfficialComponentProvider(Path(folder))
            provider.target = PlatformTarget("windows", "x86_64")
            with patch("gtmo.tools.shutil.which", return_value=None), patch(
                "gtmo.tools._fetch_bytes",
                side_effect=[b"13.69", checksums, payload],
            ):
                executable = provider.ensure_exiftool()

            self.assertEqual(
                executable,
                Path(folder) / "exiftool" / "13.69" / "exiftool-13.69" / "exiftool.exe",
            )
            self.assertTrue(executable.is_file())
            self.assertTrue(executable.with_name("exiftool_files").joinpath("perl532.dll").is_file())
            self.assertFalse((executable.parents[1] / "unneeded").exists())

            from gtmo.tools import ComponentInstallError
            with patch(
                "gtmo.tools._fetch_bytes",
                side_effect=ComponentInstallError("offline"),
            ), patch("gtmo.tools.shutil.which", return_value=None):
                offline_executable = provider.ensure_exiftool()
            self.assertEqual(offline_executable, executable)

    def test_android_platform_tools_requires_acceptance_then_installs_verified_files(self):
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w") as archive:
            archive.writestr("platform-tools/adb.exe", b"adb")
            archive.writestr("platform-tools/AdbWinApi.dll", b"api")
            archive.writestr("platform-tools/AdbWinUsbApi.dll", b"usb")
            archive.writestr("platform-tools/NOTICE.txt", b"Apache License 2.0 third-party notices")
            archive.writestr("platform-tools/source.properties", b"unused")
        archive_bytes = payload.getvalue()
        checksum = hashlib.sha1(archive_bytes).hexdigest()
        xml = f"""<sdk-repository>
          <remotePackage path="platform-tools">
            <revision><major>37</major><minor>0</minor><micro>3</micro></revision>
            <archives><archive><host-os>windows</host-os>
              <complete><checksum type="sha1">{checksum}</checksum>
              <url>platform-tools_r37.0.3-windows.zip</url></complete>
            </archive></archives>
          </remotePackage>
        </sdk-repository>""".encode()

        with tempfile.TemporaryDirectory() as folder:
            provider = OfficialComponentProvider(Path(folder))
            provider.target = PlatformTarget("windows", "x86_64")
            with patch("gtmo.tools.shutil.which", return_value=None), patch(
                "gtmo.tools._fetch_bytes", return_value=xml
            ) as fetch:
                with self.assertRaises(ComponentInstallError):
                    provider.ensure_adb(license_accepted=False)
                self.assertEqual(fetch.call_count, 1)

            with patch("gtmo.tools.shutil.which", return_value=None), patch(
                "gtmo.tools._fetch_bytes",
                side_effect=[xml, archive_bytes],
            ):
                adb = provider.ensure_adb(license_accepted=True)

            self.assertTrue(adb.is_file())
            self.assertTrue((adb.parent / "AdbWinApi.dll").is_file())
            self.assertTrue((adb.parent / "AdbWinUsbApi.dll").is_file())
            self.assertEqual(provider.find_cached_adb(), adb)



import hashlib
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from gtmo import engine as GTMO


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



import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from gtmo import engine as gtmo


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


