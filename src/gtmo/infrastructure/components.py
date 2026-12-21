"""Verified, selective installation of official third-party tool components.

The manager deliberately does not choose release versions or endpoints. A
reviewed publisher resolver supplies a ComponentArtifact for the current OS
and architecture; this layer validates and installs that exact artifact.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tarfile
import tempfile
import urllib.request
from urllib.error import HTTPError
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Optional
from urllib.parse import urlparse


_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")



class _ApprovedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject unapproved redirect hops before urllib sends the next request."""

    def __init__(self, allowed_hosts: tuple[str, ...]):
        super().__init__()
        self.allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlparse(newurl)
        try:
            custom_port = parsed.port
        except ValueError as exc:
            raise ComponentInstallError("Component redirect contains an invalid port") from exc
        host = (parsed.hostname or "").lower().rstrip(".")
        if (
            parsed.scheme.lower() != "https"
            or host not in self.allowed_hosts
            or parsed.username
            or parsed.password
            or custom_port is not None
        ):
            raise ComponentInstallError(
                "Official download attempted to redirect outside the approved HTTPS hosts"
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class ComponentInstallError(RuntimeError):
    """A component could not be safely downloaded, verified, or installed."""


@dataclass(frozen=True, slots=True)
class ComponentArtifact:
    component_id: str
    version: str
    target: str
    source_url: str
    sha256: str
    archive_format: str
    executable: str
    include_paths: tuple[str, ...]
    required_files: tuple[str, ...]
    license_name: Optional[str] = None
    license_url: Optional[str] = None
    requires_license_acceptance: bool = False

    def validate(self) -> None:
        if not _COMPONENT_RE.fullmatch(self.component_id):
            raise ComponentInstallError("Invalid component identifier")
        if not _COMPONENT_RE.fullmatch(self.version):
            raise ComponentInstallError("Invalid component version")
        if not self.target or not _COMPONENT_RE.fullmatch(self.target):
            raise ComponentInstallError("Invalid component platform target")
        if not _SHA256_RE.fullmatch(self.sha256):
            raise ComponentInstallError("A valid SHA-256 digest is required")
        if self.archive_format not in {"zip", "tar.gz"}:
            raise ComponentInstallError(f"Unsupported archive format: {self.archive_format}")
        parsed = urlparse(self.source_url)
        try:
            custom_port = parsed.port
        except ValueError as exc:
            raise ComponentInstallError("Component URL contains an invalid port") from exc
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise ComponentInstallError("Component downloads must use an HTTPS URL")
        if parsed.username or parsed.password or custom_port is not None:
            raise ComponentInstallError("Credentials and custom ports are not allowed in component URLs")
        if not self.include_paths:
            raise ComponentInstallError("At least one selective include path is required")
        if not self.required_files:
            raise ComponentInstallError("At least one required file must be declared")
        for value in (*self.include_paths, *self.required_files, self.executable):
            _safe_relative_path(value.rstrip("/"))
        if self.executable not in self.required_files:
            raise ComponentInstallError("The executable must also be listed as a required file")
        if self.requires_license_acceptance and (not self.license_name or not self.license_url):
            raise ComponentInstallError("A licence name and URL are required for gated components")


@dataclass(frozen=True, slots=True)
class ComponentInstallation:
    component_id: str
    version: str
    directory: Path
    executable_path: Path
    artifact_sha256: str
    target: str


Downloader = Callable[[str, Path, int, tuple[str, ...]], None]


class ComponentManager:
    """Install only selected archive members after strict source/hash checks.

    Installations are versioned and immutable. A new release is installed beside
    the old one, so a failed update cannot destroy the last working version.
    """

    def __init__(
        self,
        root: Path,
        *,
        allowed_hosts: tuple[str, ...],
        max_download_bytes: int = 512 * 1024 * 1024,
        max_extracted_bytes: int = 1024 * 1024 * 1024,
        timeout_seconds: float = 60.0,
        downloader: Optional[Downloader] = None,
    ):
        if max_download_bytes <= 0 or max_extracted_bytes <= 0 or timeout_seconds <= 0:
            raise ValueError("Component limits and timeout must be positive")
        normalized_hosts = tuple(host.lower().rstrip(".") for host in allowed_hosts)
        if not normalized_hosts or any(not host or "/" in host for host in normalized_hosts):
            raise ValueError("At least one valid official source host is required")
        self.root = Path(root)
        self.allowed_hosts = normalized_hosts
        self.max_download_bytes = max_download_bytes
        self.max_extracted_bytes = max_extracted_bytes
        self.timeout_seconds = timeout_seconds
        self.downloader = downloader or self._download

    def install(self, artifact: ComponentArtifact, *, license_accepted: bool = False) -> ComponentInstallation:
        artifact.validate()
        self._validate_source(artifact.source_url)
        if artifact.requires_license_acceptance and not license_accepted:
            raise ComponentInstallError(
                f"The {artifact.license_name} licence must be accepted before this component is downloaded."
            )

        existing = self.find_installed(artifact.component_id, artifact.version)
        if existing is not None:
            if existing.artifact_sha256.lower() != artifact.sha256.lower() or existing.target != artifact.target:
                raise ComponentInstallError("An installation with this version exists but does not match the requested artifact")
            missing = [name for name in artifact.required_files if not (existing.directory / Path(*PurePosixPath(name).parts)).is_file()]
            if missing:
                raise ComponentInstallError(f"Existing component installation is incomplete: {', '.join(missing)}")
            if not existing.executable_path.is_file():
                raise ComponentInstallError("Existing component executable is missing")
            return existing

        component_root = self.root / artifact.component_id
        install_dir = component_root / artifact.version
        component_root.mkdir(parents=True, exist_ok=True)
        if install_dir.exists():
            raise ComponentInstallError("The target version directory exists but has no valid GTMO installation manifest")

        try:
            with tempfile.TemporaryDirectory(prefix=".install-", dir=component_root) as temporary:
                work = Path(temporary)
                archive_path = work / ("component.zip" if artifact.archive_format == "zip" else "component.tar.gz")
                self.downloader(artifact.source_url, archive_path, self.max_download_bytes, self.allowed_hosts)
                actual_digest = _sha256_file(archive_path)
                if actual_digest.lower() != artifact.sha256.lower():
                    raise ComponentInstallError("Downloaded component SHA-256 does not match the trusted release digest")

                payload = work / "payload"
                payload.mkdir()
                extracted = self._extract_selected(archive_path, payload, artifact)
                missing = sorted(set(artifact.required_files) - extracted)
                if missing:
                    raise ComponentInstallError(f"Release is missing required files: {', '.join(missing)}")

                executable_path = payload / Path(*PurePosixPath(artifact.executable).parts)
                if not executable_path.is_file():
                    raise ComponentInstallError("The declared component executable was not installed")
                if os.name != "nt":
                    executable_path.chmod(executable_path.stat().st_mode | stat.S_IXUSR)

                manifest = {
                    "schema_version": 1,
                    "component_id": artifact.component_id,
                    "version": artifact.version,
                    "target": artifact.target,
                    "source_url": artifact.source_url,
                    "artifact_sha256": actual_digest.lower(),
                    "executable": artifact.executable,
                    "required_files": list(artifact.required_files),
                    "license_name": artifact.license_name,
                    "license_url": artifact.license_url,
                }
                (payload / ".gtmo-component.json").write_text(
                    json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
                )
                os.replace(payload, install_dir)
        except ComponentInstallError:
            raise
        except (OSError, tarfile.TarError, zipfile.BadZipFile, EOFError) as exc:
            raise ComponentInstallError(f"Component installation failed safely: {exc}") from exc

        return ComponentInstallation(
            artifact.component_id,
            artifact.version,
            install_dir,
            install_dir / Path(*PurePosixPath(artifact.executable).parts),
            artifact.sha256.lower(),
            artifact.target,
        )

    def find_installed(self, component_id: str, version: str) -> Optional[ComponentInstallation]:
        if not _COMPONENT_RE.fullmatch(component_id) or not _COMPONENT_RE.fullmatch(version):
            raise ValueError("Invalid component identifier or version")
        directory = self.root / component_id / version
        manifest_path = directory / ".gtmo-component.json"
        if not manifest_path.is_file():
            return None
        try:
            metadata = json.loads(manifest_path.read_text(encoding="utf-8"))
            if metadata.get("schema_version") != 1:
                return None
            if metadata.get("component_id") != component_id or metadata.get("version") != version:
                return None
            executable = _safe_relative_path(metadata["executable"])
            digest = metadata["artifact_sha256"]
            target = metadata["target"]
            if not _SHA256_RE.fullmatch(digest):
                return None
            executable_path = directory.joinpath(*executable.parts)
            if not executable_path.is_file():
                return None
            return ComponentInstallation(component_id, version, directory, executable_path, digest, target)
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            return None

    def _validate_source(self, url: str) -> None:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme.lower() != "https" or host not in self.allowed_hosts:
            raise ComponentInstallError(f"Component source is not on the approved HTTPS host list: {host or 'unknown'}")

    def _extract_selected(self, archive_path: Path, destination: Path, artifact: ComponentArtifact) -> set[str]:
        selected: set[str] = set()
        total_size = 0
        seen: set[str] = set()
        if artifact.archive_format == "zip":
            with zipfile.ZipFile(archive_path) as archive:
                for member in archive.infolist():
                    name = member.filename.rstrip("/")
                    if not name:
                        continue
                    mode = member.external_attr >> 16
                    if stat.S_ISLNK(mode):
                        raise ComponentInstallError(f"Symbolic links are not permitted in component archives: {name}")
                    if member.is_dir() or not _is_selected(name, artifact):
                        continue
                    if name in seen:
                        raise ComponentInstallError(f"Archive contains duplicate selected file path: {name}")
                    seen.add(name)
                    relative = _safe_relative_path(name)
                    if member.flag_bits & 0x1:
                        raise ComponentInstallError(f"Encrypted archive members are not supported: {name}")
                    total_size += member.file_size
                    if total_size > self.max_extracted_bytes:
                        raise ComponentInstallError("Selected component files exceed the extraction size limit")
                    _copy_member(archive.open(member), destination.joinpath(*relative.parts))
                    selected.add(name)
        else:
            with tarfile.open(archive_path, mode="r:gz") as archive:
                for member in archive.getmembers():
                    name = member.name.rstrip("/")
                    if not name:
                        continue
                    if member.issym() or member.islnk() or member.isdev():
                        raise ComponentInstallError(f"Links and special files are not permitted in component archives: {name}")
                    if not member.isfile() or not _is_selected(name, artifact):
                        continue
                    if name in seen:
                        raise ComponentInstallError(f"Archive contains duplicate selected file path: {name}")
                    seen.add(name)
                    relative = _safe_relative_path(name)
                    total_size += member.size
                    if total_size > self.max_extracted_bytes:
                        raise ComponentInstallError("Selected component files exceed the extraction size limit")
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise ComponentInstallError(f"Could not read selected archive member: {name}")
                    _copy_member(stream, destination.joinpath(*relative.parts))
                    selected.add(name)
        return selected

    def _download(self, url: str, destination: Path, limit: int, allowed_hosts: tuple[str, ...]) -> None:
        request = urllib.request.Request(url, headers={"User-Agent": "GTMO component manager"})
        total = 0
        try:
            opener = urllib.request.build_opener(_ApprovedRedirectHandler(allowed_hosts))
            with opener.open(request, timeout=self.timeout_seconds) as response:
                final = urlparse(response.geturl())
                if final.scheme.lower() != "https" or (final.hostname or "").lower().rstrip(".") not in allowed_hosts:
                    raise ComponentInstallError("Official download redirected outside the approved HTTPS hosts")
                declared = response.headers.get("Content-Length")
                if declared and int(declared) > limit:
                    raise ComponentInstallError("Component download exceeds the configured size limit")
                with destination.open("wb") as output:
                    while True:
                        chunk = response.read(1024 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > limit:
                            raise ComponentInstallError("Component download exceeds the configured size limit")
                        output.write(chunk)
        except ComponentInstallError:
            raise
        except Exception as exc:
            destination.unlink(missing_ok=True)
            raise ComponentInstallError(f"Could not download component: {exc}") from exc


def _safe_relative_path(value: str) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value or value.startswith("/"):
        raise ComponentInstallError(f"Unsafe component archive path: {value!r}")
    path = PurePosixPath(value)
    if any(part in {"", ".", ".."} for part in path.parts) or (path.parts and path.parts[0].endswith(":")):
        raise ComponentInstallError(f"Unsafe component archive path: {value!r}")
    return path


def _is_selected(name: str, artifact: ComponentArtifact) -> bool:
    path = _safe_relative_path(name)
    if name in artifact.required_files:
        return True
    for item in artifact.include_paths:
        if item.endswith("/"):
            prefix = item.rstrip("/")
            _safe_relative_path(prefix)
            if name == prefix or name.startswith(prefix + "/"):
                return True
        elif name == item:
            return True
    return False


def _copy_member(source, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise ComponentInstallError(f"Duplicate archive destination: {destination.name}")
    with source, destination.open("xb") as output:
        shutil.copyfileobj(source, output, length=1024 * 1024)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
