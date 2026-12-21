import unittest
from urllib.request import Request

from gtmo.infrastructure.components import ComponentInstallError, _ApprovedRedirectHandler
from gtmo.infrastructure.publishers import _find_exiftool_sha256, _select_sdk_platform_tools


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
    <sdk:revision><sdk:major>99</sdk:major><sdk:minor>0</sdk:minor><sdk:micro>0</sdk:micro></sdk:revision>
    <sdk:channelRef ref="channel-1"/>
    <sdk:archives><sdk:archive><sdk:host-os>windows</sdk:host-os>
      <sdk:complete><sdk:checksum type="sha1">3333333333333333333333333333333333333333</sdk:checksum>
      <sdk:url>platform-tools-preview.zip</sdk:url></sdk:complete>
    </sdk:archive></sdk:archives>
  </sdk:remotePackage>
</sdk:sdk-repository>"""
        version, digest, url = _select_sdk_platform_tools(xml, "windows")
        self.assertEqual(version, "37.0.3")
        self.assertEqual(digest, "2" * 40)
        self.assertEqual(url, "https://dl.google.com/android/repository/platform-tools_r37.0.3-win.zip")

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


if __name__ == "__main__":
    unittest.main()
