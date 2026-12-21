import hashlib
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT / "src"))

from gtmo.infrastructure.components import (
    ComponentArtifact,
    ComponentInstallError,
    ComponentManager,
)
from gtmo.infrastructure.platform import (
    PlatformTarget,
    application_data_dir,
    detect_platform,
    executable_name,
)
from gtmo.infrastructure.process import (
    ProcessFailure,
    ProcessLaunchError,
    ProcessResult,
    SubprocessRunner,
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
        with patch("gtmo.infrastructure.process.subprocess.run", return_value=completed) as run:
            result = SubprocessRunner(PlatformTarget("linux", "x86_64")).run(["tool", "a b"], check=True)
        self.assertEqual(result, ProcessResult(("tool", "a b"), 0, "ok", ""))
        self.assertFalse(run.call_args.kwargs["shell"])
        self.assertEqual(run.call_args.args[0], ["tool", "a b"])

    def test_nonzero_exit_can_be_raised_as_structured_failure(self):
        completed = type("Completed", (), {"returncode": 7, "stdout": "", "stderr": "failed"})()
        with patch("gtmo.infrastructure.process.subprocess.run", return_value=completed):
            with self.assertRaises(ProcessFailure) as caught:
                SubprocessRunner().run(["tool"], check=True)
        self.assertEqual(caught.exception.result.returncode, 7)

    def test_launch_failure_is_normalized(self):
        with patch("gtmo.infrastructure.process.subprocess.run", side_effect=FileNotFoundError("missing")):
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
            from gtmo.infrastructure.components import _sha1_file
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


if __name__ == "__main__":
    unittest.main()
