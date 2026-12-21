import hashlib
import io
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from tools import (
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
            with patch("tools.shutil.which", return_value=None), patch(
                "tools._fetch_bytes",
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

            from tools import ComponentInstallError
            with patch(
                "tools._fetch_bytes",
                side_effect=ComponentInstallError("offline"),
            ), patch("tools.shutil.which", return_value=None):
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
            with patch("tools.shutil.which", return_value=None), patch(
                "tools._fetch_bytes", return_value=xml
            ) as fetch:
                with self.assertRaises(ComponentInstallError):
                    provider.ensure_adb(license_accepted=False)
                self.assertEqual(fetch.call_count, 1)

            with patch("tools.shutil.which", return_value=None), patch(
                "tools._fetch_bytes",
                side_effect=[xml, archive_bytes],
            ):
                adb = provider.ensure_adb(license_accepted=True)

            self.assertTrue(adb.is_file())
            self.assertTrue((adb.parent / "AdbWinApi.dll").is_file())
            self.assertTrue((adb.parent / "AdbWinUsbApi.dll").is_file())
            self.assertEqual(provider.find_cached_adb(), adb)


if __name__ == "__main__":
    unittest.main()
