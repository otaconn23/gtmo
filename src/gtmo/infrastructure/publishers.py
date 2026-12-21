"""Official-publisher component discovery and managed installation."""

from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import tarfile
import urllib.request
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath
from typing import Optional

from .components import (
    _ApprovedRedirectHandler,
    ComponentArtifact,
    ComponentInstallError,
    ComponentInstallation,
    ComponentManager,
)
from .platform import application_data_dir, detect_platform


EXIFTOOL_HOSTS = ("exiftool.sourceforge.net", "sourceforge.net", "downloads.sourceforge.net", ".dl.sourceforge.net")
ANDROID_HOSTS = ("dl.google.com",)
EXIFTOOL_VERSION_URL = "https://exiftool.sourceforge.net/ver.txt"
EXIFTOOL_CHECKSUM_URL = "https://sourceforge.net/projects/exiftool/files/checksums-{version}.txt/download"
ANDROID_REPOSITORY_URL = "https://dl.google.com/android/repository/repository2-1.xml"
ANDROID_LICENSE_NAME = "Android SDK Platform-Tools licence"
ANDROID_LICENSE_URL = "https://developer.android.com/studio/terms"


def _fetch_bytes(url: str, hosts: tuple[str, ...], limit: int = 32 * 1024 * 1024) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "GTMO component manager"})
    opener = urllib.request.build_opener(_ApprovedRedirectHandler(hosts))
    try:
        with opener.open(request, timeout=60) as response:
            payload = bytearray()
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                payload.extend(chunk)
                if len(payload) > limit:
                    raise ComponentInstallError("Official component metadata or archive exceeds its size limit")
            return bytes(payload)
    except ComponentInstallError:
        raise
    except Exception as exc:
        raise ComponentInstallError(f"Could not retrieve official publisher data: {exc}") from exc


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _find_exiftool_sha256(checksum_text: str, filename: str) -> str:
    for line in checksum_text.splitlines():
        if filename.casefold() in line.casefold():
            matches = re.findall(r"(?i)\b[a-f0-9]{64}\b", line)
            if matches:
                return matches[-1].lower()
    raise ComponentInstallError(f"The official ExifTool checksum file did not contain SHA-256 for {filename}")


def _version_parts(version: str) -> tuple[int, ...]:
    if not re.fullmatch(r"\d+(?:\.\d+){1,2}", version):
        raise ComponentInstallError(f"Invalid upstream version string: {version!r}")
    return tuple(int(part) for part in version.split("."))


def _child(element, name: str):
    for child in list(element):
        if child.tag.rsplit("}", 1)[-1] == name:
            return child
    return None


def _children(element, name: str):
    return [
        child for child in list(element)
        if child.tag.rsplit("}", 1)[-1] == name
    ]


def _select_sdk_platform_tools(xml_bytes: bytes, host_os: str) -> tuple[str, str, str]:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ComponentInstallError(f"Google SDK repository metadata is invalid: {exc}") from exc

    packages = []
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] != "remotePackage" or element.attrib.get("path") != "platform-tools":
            continue
        revision = _child(element, "revision")
        if revision is None:
            continue
        try:
            parts = []
            for key in ("major", "minor", "micro"):
                node = _child(revision, key)
                parts.append(int(node.text) if node is not None and node.text else 0)
            version = ".".join(str(value) for value in parts)
        except (TypeError, ValueError):
            continue
        channel = _child(element, "channelRef")
        channel_name = channel.attrib.get("ref", "") if channel is not None else "channel-0"
        if channel_name not in ("", "channel-0"):
            continue
        archives_node = _child(element, "archives")
        if archives_node is None:
            continue
        for archive in _children(archives_node, "archive"):
            os_node = _child(archive, "host-os")
            if os_node is None or os_node.text != host_os:
                continue
            complete = _child(archive, "complete")
            if complete is None:
                continue
            checksum = _child(complete, "checksum")
            url_node = _child(complete, "url")
            if checksum is None or url_node is None or not url_node.text:
                continue
            checksum_type = (checksum.attrib.get("type") or "").casefold().replace("-", "")
            digest = (checksum.text or "").strip().lower()
            if checksum_type not in {"sha1", "sha"} or not re.fullmatch(r"[0-9a-f]{40}", digest):
                continue
            packages.append((tuple(int(x) for x in version.split(".")), version, digest, url_node.text.strip()))
    if not packages:
        raise ComponentInstallError(f"Google's SDK index has no stable Platform-Tools archive for {host_os}.")
    _, version, digest, url_path = max(packages, key=lambda item: item[0])
    if url_path.startswith(("http://", "https://")):
        url = url_path
        if not url.startswith("https://dl.google.com/"):
            raise ComponentInstallError("Google SDK metadata returned a download outside dl.google.com")
    else:
        url = "https://dl.google.com/android/repository/" + url_path.lstrip("/")
    return version, digest, url


class OfficialComponentProvider:
    """Retrieve publisher metadata, verify it, and keep immutable versions offline."""

    def __init__(self, root: Optional[Path] = None):
        self.root = Path(root) if root else application_data_dir() / "components"
        self.target = detect_platform()
        self.manager = ComponentManager(
            self.root,
            allowed_hosts=EXIFTOOL_HOSTS + ANDROID_HOSTS,
            max_download_bytes=256 * 1024 * 1024,
            max_extracted_bytes=768 * 1024 * 1024,
        )

    def _remember_latest(self, component_id: str, version: str) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / f"{component_id}.latest").write_text(version + "\n", encoding="utf-8")

    def _cached_latest(self, component_id: str) -> Optional[ComponentInstallation]:
        pointer = self.root / f"{component_id}.latest"
        try:
            version = pointer.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        installation = self.manager.find_installed(component_id, version)
        if installation and installation.target == self.target.key:
            return installation
        return None

    def ensure_exiftool(self) -> Path:
        existing = shutil.which("exiftool.exe") or shutil.which("exiftool")
        if existing:
            return Path(existing).resolve()

        version_text = None
        try:
            version_text = _fetch_bytes(EXIFTOOL_VERSION_URL, EXIFTOOL_HOSTS, 4096).decode("ascii", "replace").strip()
        except ComponentInstallError:
            cached = self._cached_latest("exiftool")
            if cached:
                return cached.executable_path
            raise
        match = re.search(r"\d+(?:\.\d+){1,2}", version_text)
        if not match:
            cached = self._cached_latest("exiftool")
            if cached:
                return cached.executable_path
            raise ComponentInstallError("The ExifTool publisher did not return a recognizable version.")
        version = match.group(0)
        installed = self.manager.find_installed("exiftool", version)
        if installed and installed.target == self.target.key:
            return installed.executable_path

        if self.target.system == "windows":
            filename = f"exiftool-{version}_64.zip"
            archive_format = "zip"
            url = f"https://sourceforge.net/projects/exiftool/files/{filename}/download"
            checksum_name = filename
        else:
            filename = f"Image-ExifTool-{version}.tar.gz"
            archive_format = "tar.gz"
            url = f"https://sourceforge.net/projects/exiftool/files/{filename}/download"
            checksum_name = filename

        checksums = _fetch_bytes(
            EXIFTOOL_CHECKSUM_URL.format(version=version), EXIFTOOL_HOSTS, 256 * 1024
        ).decode("utf-8", "replace")
        trusted_sha256 = _find_exiftool_sha256(checksums, checksum_name)
        archive_bytes = _fetch_bytes(url, EXIFTOOL_HOSTS, 256 * 1024 * 1024)
        if _sha256(archive_bytes) != trusted_sha256:
            raise ComponentInstallError("The downloaded ExifTool archive does not match the official SHA-256 checksum.")

        renames = ()
        if self.target.system == "windows":
            with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
                names = [info.filename.rstrip("/") for info in archive.infolist() if not info.is_dir()]
            executables = [name for name in names if PurePosixPath(name).name.casefold() == "exiftool(-k).exe"]
            if len(executables) != 1:
                raise ComponentInstallError("The Windows ExifTool archive did not contain one unambiguous command-line executable.")
            source_executable = executables[0]
            parent = str(PurePosixPath(source_executable).parent)
            companion = str(PurePosixPath(parent, "exiftool_files")) if parent != "." else "exiftool_files"
            companion_prefix = companion.rstrip("/") + "/"
            companion_files = [name for name in names if name.startswith(companion_prefix)]
            if not companion_files:
                raise ComponentInstallError("The ExifTool release is missing its required exiftool_files companion directory.")
            include_paths = (source_executable, companion + "/")
            exe_name = str(PurePosixPath(parent, "exiftool.exe")) if parent != "." else "exiftool.exe"
            required_files = (exe_name, *companion_files)
            renames = ((source_executable, exe_name),)
            executable = exe_name
        else:
            if not shutil.which("perl"):
                raise ComponentInstallError(
                    "ExifTool's official Unix package requires Perl. GTMO could not find a compatible Perl runtime."
                )
            with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
                names = [member.name.rstrip("/") for member in archive.getmembers() if member.isfile()]
            executables = [name for name in names if PurePosixPath(name).name == "exiftool"]
            if len(executables) != 1:
                raise ComponentInstallError("The ExifTool source archive did not contain one unambiguous command-line script.")
            executable = executables[0]
            prefix = str(PurePosixPath(executable).parent)
            library_prefix = prefix.rstrip("/") + "/lib/"
            library_files = [name for name in names if name.startswith(library_prefix)]
            if not library_files:
                raise ComponentInstallError("The ExifTool source archive is missing its Perl library directory.")
            include_paths = (executable, library_prefix)
            required_files = (executable, *library_files)

        artifact = ComponentArtifact(
            component_id="exiftool",
            version=version,
            target=self.target.key,
            source_url=url,
            sha256=trusted_sha256,
            archive_format=archive_format,
            executable=executable,
            include_paths=include_paths,
            required_files=required_files,
            renames=renames,
        )

        def cached_downloader(_url, destination, _limit, _hosts):
            destination.write_bytes(archive_bytes)

        install_manager = ComponentManager(
            self.root,
            allowed_hosts=EXIFTOOL_HOSTS,
            max_download_bytes=256 * 1024 * 1024,
            max_extracted_bytes=768 * 1024 * 1024,
            downloader=cached_downloader,
        )
        installation = install_manager.install(artifact)
        self._remember_latest("exiftool", version)
        return installation.executable_path

    def find_cached_adb(self) -> Optional[Path]:
        cached = self._cached_latest("android-platform-tools")
        return cached.executable_path if cached else None

    def ensure_adb(self, *, license_accepted: bool = False) -> Path:
        existing = shutil.which("adb.exe") or shutil.which("adb")
        if existing:
            return Path(existing).resolve()

        try:
            xml_bytes = _fetch_bytes(ANDROID_REPOSITORY_URL, ANDROID_HOSTS, 32 * 1024 * 1024)
            host_os = {"windows": "windows", "macos": "macosx", "linux": "linux"}.get(self.target.system)
            if not host_os:
                raise ComponentInstallError(f"ADB is not supported on {self.target.system}.")
            version, trusted_sha1, url = _select_sdk_platform_tools(xml_bytes, host_os)
        except ComponentInstallError:
            cached = self._cached_latest("android-platform-tools")
            if cached:
                return cached.executable_path
            raise

        installed = self.manager.find_installed("android-platform-tools", version)
        if installed and installed.target == self.target.key:
            self._remember_latest("android-platform-tools", version)
            return installed.executable_path
        if not license_accepted:
            raise ComponentInstallError(
                f"The {ANDROID_LICENSE_NAME} must be accepted before GTMO downloads Platform-Tools. "
                f"Review: {ANDROID_LICENSE_URL}"
            )

        archive_bytes = _fetch_bytes(url, ANDROID_HOSTS, 256 * 1024 * 1024)
        if _sha1(archive_bytes) != trusted_sha1:
            raise ComponentInstallError("The downloaded Google Platform-Tools archive does not match Google's SHA-1 repository checksum.")

        executable = "platform-tools/adb.exe" if self.target.system == "windows" else "platform-tools/adb"
        required = [executable]
        if self.target.system == "windows":
            required.extend(("platform-tools/AdbWinApi.dll", "platform-tools/AdbWinUsbApi.dll"))
        artifact = ComponentArtifact(
            component_id="android-platform-tools",
            version=version,
            target=self.target.key,
            source_url=url,
            sha256=None,
            source_sha1=trusted_sha1,
            archive_format="zip",
            executable=executable,
            include_paths=tuple(required),
            required_files=tuple(required),
            license_name=ANDROID_LICENSE_NAME,
            license_url=ANDROID_LICENSE_URL,
            requires_license_acceptance=True,
        )

        def cached_downloader(_url, destination, _limit, _hosts):
            destination.write_bytes(archive_bytes)

        install_manager = ComponentManager(
            self.root,
            allowed_hosts=ANDROID_HOSTS,
            max_download_bytes=256 * 1024 * 1024,
            max_extracted_bytes=768 * 1024 * 1024,
            downloader=cached_downloader,
        )
        installation = install_manager.install(artifact, license_accepted=license_accepted)
        self._remember_latest("android-platform-tools", version)
        return installation.executable_path
