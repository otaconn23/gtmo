"""Platform integration, verified component management and subprocess tools."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Mapping, Optional


@dataclass(frozen=True, slots=True)
class PlatformTarget:
    system: str
    architecture: str

    @property
    def key(self) -> str:
        return f"{self.system}-{self.architecture}"


def detect_platform(system: Optional[str] = None, machine: Optional[str] = None) -> PlatformTarget:
    """Return a normalized OS/CPU target; arguments make detection testable."""
    raw_system = (system or sys.platform).strip().lower()
    if raw_system.startswith("win"):
        normalized_system = "windows"
    elif raw_system in {"darwin", "mac", "macos"}:
        normalized_system = "macos"
    elif raw_system.startswith("linux"):
        normalized_system = "linux"
    else:
        normalized_system = raw_system.replace(" ", "-") or "unknown"

    raw_arch = (machine or _machine_name()).strip().lower().replace("-", "_")
    aliases = {
        "amd64": "x86_64",
        "x64": "x86_64",
        "x86_64": "x86_64",
        "arm64": "arm64",
        "aarch64": "arm64",
        "i386": "x86",
        "i486": "x86",
        "i586": "x86",
        "i686": "x86",
        "x86": "x86",
        "armv7l": "armv7",
        "armv7": "armv7",
    }
    return PlatformTarget(normalized_system, aliases.get(raw_arch, raw_arch or "unknown"))


def _machine_name() -> str:
    try:
        import platform
        return platform.machine()
    except (ImportError, OSError):
        return "unknown"


def application_data_dir(
    app_name: str = "GTMO",
    *,
    target: Optional[PlatformTarget] = None,
    env: Optional[Mapping[str, str]] = None,
    home: Optional[Path] = None,
) -> Path:
    """Return the conventional per-user data directory without creating it."""
    if not app_name or app_name in {".", ".."} or any(char in app_name for char in "/\\"):
        raise ValueError("app_name must be a single directory name")
    target = target or detect_platform()
    variables = os.environ if env is None else env
    user_home = Path(home).expanduser() if home is not None else Path.home()

    if target.system == "windows":
        base = variables.get("LOCALAPPDATA") or variables.get("APPDATA")
        return (Path(base).expanduser() if base else user_home / "AppData" / "Local") / app_name
    if target.system == "macos":
        return user_home / "Library" / "Application Support" / app_name
    if target.system == "linux":
        xdg = variables.get("XDG_DATA_HOME")
        if xdg:
            candidate = Path(xdg).expanduser()
            if PurePosixPath(xdg).is_absolute():
                return candidate / app_name
        return user_home / ".local" / "share" / app_name
    raise ValueError(f"Unsupported operating system: {target.system}")


def executable_name(name: str, target: Optional[PlatformTarget] = None) -> str:
    """Apply the Windows executable suffix without altering other platforms."""
    target = target or detect_platform()
    if target.system == "windows" and not name.lower().endswith(".exe"):
        return f"{name}.exe"
    return name

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional, Sequence, Union

PathArg = Union[str, Path]


@dataclass(frozen=True, slots=True)
class ProcessResult:
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str


class ProcessExecutionError(RuntimeError):
    """Base error for a process that could not be run successfully."""


class ProcessLaunchError(ProcessExecutionError):
    pass


class ProcessTimeoutError(ProcessExecutionError):
    pass


class ProcessFailure(ProcessExecutionError):
    def __init__(self, result: ProcessResult):
        self.result = result
        summary = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
        super().__init__(f"Command failed ({result.returncode}): {summary}")


class SubprocessRunner:
    """Run argument-vector commands without a shell and normalize output/errors."""

    def __init__(self, target: Optional[PlatformTarget] = None):
        self.target = target or detect_platform()

    def run(
        self,
        argv: Sequence[PathArg],
        *,
        cwd: Optional[PathArg] = None,
        env: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
        input_text: Optional[str] = None,
        hide_window: bool = True,
        check: bool = False,
    ) -> ProcessResult:
        if isinstance(argv, (str, bytes)) or not argv:
            raise ValueError("argv must be a non-empty sequence of arguments")
        args = tuple(str(part) for part in argv)
        if any(not part for part in args):
            raise ValueError("command arguments cannot be empty")
        if timeout is not None and timeout <= 0:
            raise ValueError("timeout must be greater than zero")

        options = {
            "cwd": str(cwd) if cwd is not None else None,
            "env": dict(env) if env is not None else None,
            "input": input_text,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
            "shell": False,
            "check": False,
        }
        if self.target.system == "windows" and hide_window:
            options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        try:
            completed = subprocess.run(list(args), **options)
        except subprocess.TimeoutExpired as exc:
            raise ProcessTimeoutError(f"Command timed out after {timeout} seconds: {args[0]}") from exc
        except OSError as exc:
            raise ProcessLaunchError(f"Could not start {args[0]}: {exc}") from exc

        result = ProcessResult(
            argv=args,
            returncode=int(completed.returncode),
            stdout=completed.stdout or "",
            stderr=completed.stderr or "",
        )
        if check and result.returncode != 0:
            raise ProcessFailure(result)
        return result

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




def _host_allowed(host: str, allowed_hosts: tuple[str, ...]) -> bool:
    normalized = (host or "").lower().rstrip(".")
    for allowed in allowed_hosts:
        value = allowed.lower().rstrip(".")
        if value.startswith("."):
            if normalized.endswith(value) and normalized != value[1:]:
                return True
        elif normalized == value:
            return True
    return False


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
            or not _host_allowed(host, self.allowed_hosts)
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
    sha256: Optional[str]
    archive_format: str
    executable: str
    include_paths: tuple[str, ...]
    required_files: tuple[str, ...]
    license_name: Optional[str] = None
    license_url: Optional[str] = None
    requires_license_acceptance: bool = False
    source_sha1: Optional[str] = None
    renames: tuple[tuple[str, str], ...] = ()

    def validate(self) -> None:
        if not _COMPONENT_RE.fullmatch(self.component_id):
            raise ComponentInstallError("Invalid component identifier")
        if not _COMPONENT_RE.fullmatch(self.version):
            raise ComponentInstallError("Invalid component version")
        if not self.target or not _COMPONENT_RE.fullmatch(self.target):
            raise ComponentInstallError("Invalid component platform target")
        if self.sha256 is not None and not _SHA256_RE.fullmatch(self.sha256):
            raise ComponentInstallError("A valid SHA-256 digest is required")
        if self.source_sha1 is not None and not re.fullmatch(r"[0-9a-fA-F]{40}", self.source_sha1):
            raise ComponentInstallError("A valid upstream SHA-1 checksum is required")
        if self.sha256 is None and self.source_sha1 is None:
            raise ComponentInstallError("A trusted upstream SHA-256 or SHA-1 checksum is required")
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
        for source, destination in self.renames:
            _safe_relative_path(source)
            _safe_relative_path(destination)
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
    source_sha1: str = ""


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
            if (
                (artifact.sha256 is not None and existing.artifact_sha256.lower() != artifact.sha256.lower())
                or (artifact.source_sha1 is not None and existing.source_sha1.lower() != artifact.source_sha1.lower())
                or existing.target != artifact.target
            ):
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
                actual_sha1 = _sha1_file(archive_path) if artifact.source_sha1 is not None else None
                if artifact.sha256 is not None and actual_digest.lower() != artifact.sha256.lower():
                    raise ComponentInstallError("Downloaded component SHA-256 does not match the trusted release digest")
                if artifact.source_sha1 is not None and actual_sha1.lower() != artifact.source_sha1.lower():
                    raise ComponentInstallError("Downloaded component SHA-1 does not match the publisher's release metadata")

                payload = work / "payload"
                payload.mkdir()
                extracted = self._extract_selected(archive_path, payload, artifact)
                for source_name, destination_name in artifact.renames:
                    if source_name not in extracted:
                        raise ComponentInstallError(f"Release is missing the file to rename: {source_name}")
                    source_path = payload.joinpath(*_safe_relative_path(source_name).parts)
                    destination_path = payload.joinpath(*_safe_relative_path(destination_name).parts)
                    destination_path.parent.mkdir(parents=True, exist_ok=True)
                    if destination_path.exists():
                        raise ComponentInstallError(f"Rename target already exists: {destination_name}")
                    os.replace(source_path, destination_path)
                    extracted.remove(source_name)
                    extracted.add(destination_name)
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
                    "source_sha1": actual_sha1.lower() if actual_sha1 else None,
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
            actual_digest.lower(),
            artifact.target,
            actual_sha1.lower() if actual_sha1 else "",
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
            source_sha1 = metadata.get("source_sha1") or ""
            target = metadata["target"]
            if not _SHA256_RE.fullmatch(digest):
                return None
            if source_sha1 and not re.fullmatch(r"[0-9a-fA-F]{40}", source_sha1):
                return None
            executable_path = directory.joinpath(*executable.parts)
            if not executable_path.is_file():
                return None
            required_files = metadata.get("required_files")
            if not isinstance(required_files, list) or not required_files:
                return None
            for name in required_files:
                relative = _safe_relative_path(name)
                if not directory.joinpath(*relative.parts).is_file():
                    return None
            return ComponentInstallation(component_id, version, directory, executable_path, digest, target, source_sha1.lower())
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            return None

    def _validate_source(self, url: str) -> None:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme.lower() != "https" or not _host_allowed(host, self.allowed_hosts):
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
                    if member.is_dir() or not _is_selected(name, artifact):
                        continue
                    mode = member.external_attr >> 16
                    if stat.S_ISLNK(mode):
                        raise ComponentInstallError(f"Symbolic links are not permitted in component archives: {name}")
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
                    if not _is_selected(name, artifact):
                        continue
                    if member.issym() or member.islnk() or member.isdev() or not member.isfile():
                        raise ComponentInstallError(f"Links and special files are not permitted in selected component files: {name}")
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
                if final.scheme.lower() != "https" or not _host_allowed((final.hostname or "").lower().rstrip("."), allowed_hosts):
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


def _sha1_file(path: Path) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

import hashlib
import io
import json
import re
import shutil
import sys
import tarfile
import urllib.request
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath
from typing import Optional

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
            if (
                not re.fullmatch(r"[0-9a-f]{40}", digest)
                or checksum_type not in {"", "sha", "sha1"}
            ) and (
                not re.fullmatch(r"[0-9a-f]{64}", digest)
                or checksum_type not in {"", "sha256"}
            ):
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

    def __init__(self, root: Optional[Path] = None, *, allow_system: bool = True):
        self.root = Path(root) if root else application_data_dir() / "components"
        self.target = detect_platform()
        self.allow_system = allow_system
        self.manager = ComponentManager(
            self.root,
            allowed_hosts=EXIFTOOL_HOSTS + ANDROID_HOSTS,
            max_download_bytes=256 * 1024 * 1024,
            max_extracted_bytes=768 * 1024 * 1024,
        )

    @staticmethod
    def _bundled(*parts: str) -> Optional[Path]:
        base = getattr(sys, "_MEIPASS", None)
        if not base:
            return None
        candidate = Path(base).joinpath("tools", *parts)
        return candidate if candidate.is_file() else None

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
        bundled = self._bundled("exiftool.exe")
        if bundled and (bundled.parent / "exiftool_files").is_dir():
            return bundled
        existing = (shutil.which("exiftool.exe") or shutil.which("exiftool")) if self.allow_system else None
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
        bundled = self._bundled("platform-tools", "adb.exe" if self.target.system == "windows" else "adb")
        if bundled:
            return bundled
        cached = self._cached_latest("android-platform-tools")
        return cached.executable_path if cached else None

    def ensure_adb(self, *, license_accepted: bool = False) -> Path:
        bundled = self.find_cached_adb()
        if bundled:
            if self.target.system != "windows" or (
                (bundled.parent / "AdbWinApi.dll").is_file()
                and (bundled.parent / "AdbWinUsbApi.dll").is_file()
            ):
                return bundled
        existing = (shutil.which("adb.exe") or shutil.which("adb")) if self.allow_system else None
        if existing:
            return Path(existing).resolve()

        try:
            xml_bytes = _fetch_bytes(ANDROID_REPOSITORY_URL, ANDROID_HOSTS, 32 * 1024 * 1024)
            host_os = {"windows": "windows", "macos": "macosx", "linux": "linux"}.get(self.target.system)
            if not host_os:
                raise ComponentInstallError(f"ADB is not supported on {self.target.system}.")
            version, trusted_digest, url = _select_sdk_platform_tools(xml_bytes, host_os)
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
        if len(trusted_digest) == 64:
            if _sha256(archive_bytes) != trusted_digest:
                raise ComponentInstallError("The downloaded Google Platform-Tools archive does not match Google's SHA-256 repository checksum.")
            trusted_sha256, trusted_sha1 = trusted_digest, None
        else:
            if _sha1(archive_bytes) != trusted_digest:
                raise ComponentInstallError("The downloaded Google Platform-Tools archive does not match Google's SHA-1 repository checksum.")
            trusted_sha256, trusted_sha1 = None, trusted_digest

        executable = "platform-tools/adb.exe" if self.target.system == "windows" else "platform-tools/adb"
        required = [executable, "platform-tools/NOTICE.txt"]
        if self.target.system == "windows":
            required.extend(("platform-tools/AdbWinApi.dll", "platform-tools/AdbWinUsbApi.dll"))
        artifact = ComponentArtifact(
            component_id="android-platform-tools",
            version=version,
            target=self.target.key,
            source_url=url,
            sha256=trusted_sha256,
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

