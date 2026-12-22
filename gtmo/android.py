"""ADB transport, device checks and batched Android file verification.

Workflow sequencing and recovery-state ownership stay in engine.py. This
module owns the Android-specific commands and file-transfer primitives.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import subprocess
import time
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Optional
from urllib.parse import quote

from . import engine as _engine
from .tools import resolve_tool_path


def _adb_connection_lost(result: subprocess.CompletedProcess) -> bool:
    detail = f"{result.stdout or ''}\n{result.stderr or ''}".casefold()
    markers = (
        "cannot connect to daemon", "cannot connect to server", "daemon still not running",
        "failed to start daemon", "connection refused", "connection attempt failed",
        "cannot connect to 127.0.0.1:5037", "server is out of date", "device offline",
        "no devices/emulators found", "transport error", "device not found",
    )
    return result.returncode != 0 and any(marker in detail for marker in markers)

def _adb_server_listener_pids() -> list[int]:
    """Find Windows processes listening on ADB's default server port (5037)."""
    if os.name != "nt":
        return []
    flags = subprocess.CREATE_NO_WINDOW
    try:
        proc = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=8, creationflags=flags,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    pids = set()
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper().startswith("TCP"):
            local, state, pid_text = parts[1], parts[3].upper(), parts[4]
            if local.rsplit(":", 1)[-1] == "5037" and state == "LISTENING" and pid_text.isdigit():
                pids.add(int(pid_text))
    return sorted(pids)

def _clear_stuck_adb_server() -> str:
    """Stop only processes holding ADB's server port when a normal restart fails."""
    if os.name != "nt":
        return ""
    pids = _adb_server_listener_pids()
    if not pids:
        return "No process was identified listening on TCP port 5037."
    messages = []
    for pid in pids:
        try:
            stopped = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            messages.append(f"Stopped port-5037 process {pid}." if stopped.returncode == 0
                            else f"Could not stop port-5037 process {pid}: {(stopped.stderr or stopped.stdout).strip()}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            messages.append(f"Could not stop port-5037 process {pid}: {exc}")
    return " ".join(messages)

def _restart_adb_server(adb_path: Path, serial: str) -> tuple[bool, str]:
    """Recover a wedged ADB server, then wait for the same authorized device."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    base = [str(adb_path)]
    last_state = "ADB server did not become ready"
    cleanup_detail = ""

    # First use ADB's own shutdown. If its daemon is wedged or port 5037 is
    # occupied, clear the listener and make one clean second startup attempt.
    for startup_attempt in range(2):
        try:
            try:
                subprocess.run(
                    base + ["kill-server"], capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=8, creationflags=flags,
                )
            except subprocess.TimeoutExpired:
                last_state = "adb kill-server timed out"

            if startup_attempt:
                cleanup_detail = _clear_stuck_adb_server()
                time.sleep(1)

            try:
                start = subprocess.run(
                    base + ["start-server"], capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=20, creationflags=flags,
                )
                if start.returncode != 0:
                    last_state = (start.stderr or start.stdout or "ADB start-server failed").strip()
                else:
                    last_state = "waiting for the selected device"
            except subprocess.TimeoutExpired:
                last_state = "adb start-server timed out"

            # ADB may report a startup error while a previously running server
            # is still usable, so test the device before deciding to fail.
            for delay in (0, 1, 2, 3, 5, 8):
                if delay:
                    time.sleep(delay)
                try:
                    devices = subprocess.run(
                        base + ["devices", "-l"], capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=6, creationflags=flags,
                    )
                except subprocess.TimeoutExpired:
                    last_state = "adb devices -l timed out while checking server readiness"
                    continue
                if devices.returncode != 0:
                    last_state = (devices.stderr or devices.stdout or "device enumeration failed").strip()
                    continue
                for line in devices.stdout.splitlines():
                    parts = line.strip().split()
                    if len(parts) >= 2 and parts[0] == serial:
                        if parts[1] == "device":
                            return True, ""
                        last_state = f"device state is {parts[1]}"
                        break
        except OSError as exc:
            last_state = str(exc)

    extra = f" {cleanup_detail}" if cleanup_detail else ""
    return False, f"ADB recovery failed: {last_state}.{extra} The phone must remain connected and authorized."

def adb_run(adb_path: Path, serial: str, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    """Run an ADB command, recovering only recognized host/device connection failures."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    command = [str(adb_path), "-s", serial, *map(str, args)]
    last = None
    for attempt in range(_engine.ADB_RECOVERY_ATTEMPTS):
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, creationflags=flags,
            )
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return subprocess.CompletedProcess(command, 124, stdout, (stderr + "\nADB command timed out.").strip())
        last = result
        if result.returncode == 0 or not _engine._adb_connection_lost(result):
            return result
        if attempt + 1 >= _engine.ADB_RECOVERY_ATTEMPTS:
            break
        _engine.msg(f"ADB connection lost; restarting server ({attempt + 1}/{_engine.ADB_RECOVERY_ATTEMPTS - 1})", "warning")
        recovered, detail = _engine._restart_adb_server(adb_path, serial)
        if not recovered:
            return subprocess.CompletedProcess(
                command, 1, result.stdout or "",
                f"{(result.stderr or result.stdout or 'ADB connection lost').strip()}\n{detail}",
            )
        time.sleep(_engine.ADB_RECOVERY_WAIT_SECONDS[min(attempt, len(_engine.ADB_RECOVERY_WAIT_SECONDS) - 1)])
    return last

def adb_shell(adb_path: Path, serial: str, command: str, timeout: int = 60) -> subprocess.CompletedProcess:
    """Run one safely quoted command in the selected Android shell."""
    return _engine.adb_run(adb_path, serial, "shell", command, timeout=timeout)

def find_adb() -> Optional[Path]:
    """Find Android Debug Bridge from PATH, SDK environment variables, or common locations."""
    candidates = ["adb.exe", "adb"]
    env_roots = [os.environ.get("ANDROID_SDK_ROOT"), os.environ.get("ANDROID_HOME")]
    if os.environ.get("LOCALAPPDATA"):
        env_roots.append(str(Path(os.environ["LOCALAPPDATA"]) / "Android" / "Sdk"))
    env_roots.extend([
        str(Path.home() / "AppData" / "Local" / "Android" / "Sdk"),
        str(Path.home() / "Android" / "Sdk"),
    ])
    for root in env_roots:
        if root:
            base = Path(root).expanduser()
            for filename in candidates:
                path = base / "platform-tools" / filename
                if path.is_file():
                    return path.resolve()
    return resolve_tool_path(candidates, "ANDROID_ADB_PATH", None)

def adb_devices(adb_path: Path) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Return authorized devices and other listed devices (offline/unauthorized)."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.run(
        [str(adb_path), "devices", "-l"], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=20, creationflags=flags,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "ADB device enumeration failed.").strip())
    ready, unavailable = [], []
    for line in proc.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) < 2 or parts[0].lower() == "list":
            continue
        details = " ".join(parts[2:])
        if parts[1] == "device":
            ready.append((parts[0], details))
        else:
            unavailable.append((parts[0], parts[1] + (f" ({details})" if details else "")))
    return ready, unavailable

def verify_adb_device(adb_path: Path, serial: str) -> None:
    """Require the shell tools used for content and timestamp verification."""
    command = (
        "command -v sha256sum >/dev/null 2>&1 && "
        "command -v touch >/dev/null 2>&1 && "
        "command -v stat >/dev/null 2>&1 && echo GTMO_ADB_READY"
    )
    proc = adb_shell(adb_path, serial, command, timeout=20)
    if proc.returncode != 0 or "GTMO_ADB_READY" not in proc.stdout:
        raise RuntimeError(
            "The selected Android device does not expose the required shell tools "
            "(sha256sum, touch and stat). No files were transferred."
        )

def sha256_file(path: Path) -> str:
    """Calculate a streaming SHA-256 digest without loading the file into memory."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()

def android_destination_path(source_dir: Path, source_file: Path, destination: str) -> str:
    """Map a local file to DCIM while preserving its useful subfolder structure."""
    try:
        relative = source_file.relative_to(source_dir)
    except ValueError as exc:
        raise ValueError(f"Source file is outside the selected source folder: {source_file}") from exc
    parts = list(relative.parts)
    while parts and (parts[0].casefold() == "takeout" or parts[0].casefold().startswith("takeout-")):
        parts.pop(0)
    if parts and parts[0].casefold() == "google photos":
        parts.pop(0)
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Unsafe Android destination path derived from: {source_file}")
    return str(PurePosixPath(destination, *parts))

def normalize_android_destination(raw: str) -> str:
    """Validate an absolute Android path and normalize redundant separators."""
    text = raw.strip().replace("\\", "/")
    if not text.startswith("/"):
        raise ValueError("Android destination must be an absolute path, such as /sdcard/DCIM.")
    path = PurePosixPath(text)
    if any(part == ".." for part in path.parts):
        raise ValueError("Android destination cannot contain '..' path segments.")
    normalized = str(path)
    if normalized == "/":
        raise ValueError("Android destination cannot be the device root.")
    return normalized.rstrip("/")


ZE='; wc -c < {quoted}; "
        f"printf 'GTMO_SHA='; sha256sum {quoted}; else printf 'GTMO_MISSING\\n'; fi"
    )
    proc = adb_shell(plan.adb_path, plan.device_serial, command, timeout=180)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "Could not inspect Android destination.").strip())
    if "GTMO_MISSING" in proc.stdout:
        return None
    size_match = re.search(r"(?m)^GTMO_SIZE=(\d+)\s*$", proc.stdout)
    hash_match = re.search(r"(?m)^GTMO_SHA=.*?\b([0-9a-fA-F]{64})\b", proc.stdout)
    if "GTMO_EXISTS" not in proc.stdout or not size_match or not hash_match:
        raise RuntimeError(f"Android returned an incomplete destination inspection for {remote_path}.")
    return int(size_match.group(1)), hash_match.group(1).lower()


ZE='; wc -c < {quoted}; "
        f"printf 'GTMO_SHA='; sha256sum {quoted}; else printf 'GTMO_MISSING\\n'; fi"
    )
    proc = adb_shell(plan.adb_path, plan.device_serial, command, timeout=240)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "Android file verification failed.").strip())
    size_match = re.search(r"(?m)^GTMO_SIZE=(\d+)\s*$", proc.stdout)
    hash_match = re.search(r"(?m)^GTMO_SHA=.*?\b([0-9a-fA-F]{64})\b", proc.stdout)
    if not size_match or not hash_match:
        raise RuntimeError(f"Android returned incomplete verification for {remote_path}.")
    return int(size_match.group(1)), hash_match.group(1).lower()

def _inspect_remote_batch(plan: AndroidTransferPlan, records: list[AndroidTransferRecord]) -> dict[int, Optional[tuple[int, str]]]:
    """Check destination collisions in groups, avoiding one ADB round-trip per file."""
    from itertools import islice
    results: dict[int, Optional[tuple[int, str]]] = {}
    # Keep each shell command comfortably below Windows command-line limits.
    for base in range(0, len(records), 20):
        chunk = records[base:base + 20]
        commands = []
        for offset, record in enumerate(chunk):
            index = base + offset
            path = shlex.quote(record.remote_path)
            commands.append(
                f"if [ -f {path} ]; then printf 'GTMO_EXISTS_{index}\\n'; "
                f"printf 'GTMO_SIZE_{index}='; wc -c < {path}; "
                f"printf 'GTMO_SHA_{index}='; sha256sum {path}; "
                f"else printf 'GTMO_MISSING_{index}\\n'; fi"
            )
        proc = _engine.adb_shell(plan.adb_path, plan.device_serial, "; ".join(commands), timeout=240)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or "Could not inspect Android batch destinations.").strip())
        for offset, _record in enumerate(chunk):
            index = base + offset
            if f"GTMO_MISSING_{index}" in proc.stdout:
                results[index] = None
                continue
            size_match = re.search(rf"(?m)^GTMO_SIZE_{index}=(\d+)\s*$", proc.stdout)
            hash_match = re.search(rf"(?m)^GTMO_SHA_{index}=.*?\b([0-9a-fA-F]{{64}})\b", proc.stdout)
            if f"GTMO_EXISTS_{index}" not in proc.stdout or not size_match or not hash_match:
                raise RuntimeError(f"Incomplete Android destination check for {chunk[offset].remote_path}.")
            results[index] = (int(size_match.group(1)), hash_match.group(1).lower())
    return results

def _expected_remote_datetime(item: MediaItem) -> datetime:
    """Use GTMO's resolved capture date, falling back to the source file mtime."""
    if item.capture_dt:
        timestamp = item.capture_dt.timestamp()
    else:
        if not item.path:
            raise RuntimeError("Source path is unavailable for timestamp preservation.")
        timestamp = item.path.stat().st_mtime
    return datetime.fromtimestamp(timestamp).astimezone()

def _request_android_media_scans(plan: AndroidTransferPlan, records: list[AndroidTransferRecord]) -> None:
    """Request one directory scan per completed batch, as in the fast PowerShell flow."""
    pending = [r for r in records if r.media_scan_status == "queued"]
    if not pending:
        return
    from urllib.parse import quote
    scan_uri = "file://" + quote(plan.destination.rstrip("/"), safe="/")
    proc = _engine.adb_shell(
        plan.adb_path, plan.device_serial,
        "am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE "
        f"-d {shlex.quote(scan_uri)} >/dev/null 2>&1",
        timeout=120,
    )
    status = "request_sent" if proc.returncode == 0 else "request_failed"
    for record in pending:
        record.media_scan_status = status

def _transfer_one_android_file(
    plan: AndroidTransferPlan, record: AndroidTransferRecord,
    existing: Optional[tuple[int, str]] = None,
) -> None:
    """Push one source file; remote size/date verification is deferred to a batch."""
    item = record.item
    if not item.path or not item.path.is_file():
        raise RuntimeError("Local source file no longer exists.")
    before = item.path.stat()
    signature_key = str(item.path.resolve()).casefold()
    expected_signature = plan.repair_plan.media_signatures.get(signature_key)
    if expected_signature and (before.st_size, before.st_mtime_ns) != expected_signature:
        raise RuntimeError("Local source changed after the preview; refusing to transfer it.")

    if existing is not None:
        # Existing destinations are uncommon on a first run. Retain full identity
        # checking here so a same-name file is never silently accepted/overwritten.
        local_hash = _engine.sha256_file(item.path)
        remote_size, remote_hash = existing
        if remote_size != before.st_size or remote_hash != local_hash:
            record.transfer_status = "destination_collision"
            raise RuntimeError(
                f"A different file already exists at {record.remote_path}; it was not overwritten."
            )
        record.local_sha256 = local_hash
        record.remote_sha256 = remote_hash
        record.transfer_status = "already_present"
        record.integrity_status = "verified"
        return

    push_proc = _engine.adb_run(
        plan.adb_path, plan.device_serial,
        "push", "-a", str(item.path), record.remote_path, timeout=900,
    )
    if push_proc.returncode != 0:
        record.transfer_status = "failed"
        detail = (push_proc.stderr or push_proc.stdout or "adb push failed.").strip()
        raise RuntimeError(detail[-1200:])
    record.transfer_status = "pushed"

def _verify_android_transfer_batch(
    plan: AndroidTransferPlan, records: list[AndroidTransferRecord], progress: Optional[_engine.Progress] = None,
) -> Optional[AndroidTransferRecord]:
    """Verify remote size and timestamp in grouped shell calls, then safely delete sources.

    adb push -a already carries the source mtime. The remote touch is therefore
    conditional and is only run when the resolved capture date differs. One shell
    process verifies up to 20 files, instead of one shell process per file.
    """
    candidates = [r for r in records if r.transfer_status in ("pushed", "already_present") and not r.error]
    if not candidates:
        return None
    first_failure = None
    for base in range(0, len(candidates), 20):
        chunk = candidates[base:base + 20]
        commands = []
        expected = {}
        for offset, record in enumerate(chunk):
            index = base + offset
            item = record.item
            if not item.path:
                record.error = "Local source path is unavailable after transfer."
                record.integrity_status = "not_verified"
                first_failure = first_failure or record
                continue
            try:
                local_stat = item.path.stat()
            except OSError as exc:
                record.error = f"Could not inspect local source for batch verification: {exc}"
                record.integrity_status = "not_verified"
                record.timestamp_status = "not_verified"
                record.source_delete_status = "retained"
                first_failure = first_failure or record
                continue
            expected_size = local_stat.st_size
            expected_dt = _engine._expected_remote_datetime(item)
            expected_epoch = int(expected_dt.timestamp())
            iso_value = expected_dt.isoformat(timespec="seconds")
            try:
                local_hash = record.local_sha256 or _engine.sha256_file(item.path)
                after_hash = item.path.stat()
            except OSError as exc:
                record.error = f"Could not hash or recheck local source for batch verification: {exc}"
                record.integrity_status = "not_verified"
                record.timestamp_status = "not_verified"
                record.source_delete_status = "retained"
                first_failure = first_failure or record
                continue
            if (after_hash.st_size, after_hash.st_mtime_ns) != (local_stat.st_size, local_stat.st_mtime_ns):
                record.error = "Local source changed while its integrity hash was calculated; source retained."
                record.integrity_status = "not_verified"
                record.source_delete_status = "retained"
                first_failure = first_failure or record
                continue
            record.local_sha256 = local_hash
            expected[index] = (expected_size, expected_epoch, iso_value, local_stat.st_mtime_ns, local_hash)
            path_q = shlex.quote(record.remote_path)
            date_q = shlex.quote(iso_value)
            commands.append(
                f"if [ -f {path_q} ]; then "
                f"s=$(stat -c %s {path_q} 2>/dev/null); "
                f"if [ \"$s\" = {expected_size} ]; then "
                f"t=$(stat -c %Y {path_q} 2>/dev/null); "
                f"if [ \"$t\" != {expected_epoch} ]; then "
                f"touch -m -d {date_q} {path_q} 2>/dev/null && t=$(stat -c %Y {path_q} 2>/dev/null) || t=''; "
                f"fi; h=$(sha256sum {path_q} 2>/dev/null); h=${{h%% *}}; "
                f"printf 'GTMO_RESULT_{index}=%s,%s,%s\\n' \"$s\" \"$t\" \"$h\"; "
                f"else printf 'GTMO_SIZE_ERROR_{index}=%s\\n' \"$s\"; fi; "
                f"else printf 'GTMO_MISSING_{index}\\n'; fi"
            )
        if commands:
            proc = _engine.adb_shell(plan.adb_path, plan.device_serial, "; ".join(commands), timeout=240)
            output = proc.stdout or ""
            for offset, record in enumerate(chunk):
                index = base + offset
                if index not in expected:
                    continue
                expected_size, expected_epoch, iso_value, before_mtime_ns, local_hash = expected[index]
                result = re.search(rf"(?m)^GTMO_RESULT_{index}=(\d+),(\d{{9,12}}),([0-9a-fA-F]{{64}})\s*$", output)
                size_error = re.search(rf"(?m)^GTMO_SIZE_ERROR_{index}=(\d*)\s*$", output)
                if proc.returncode != 0 or not result:
                    if size_error:
                        detail = f"Remote size mismatch: expected {expected_size:,} bytes, received {size_error.group(1) or 'unknown'}."
                        record.integrity_status = "failed"
                    elif f"GTMO_MISSING_{index}" in output:
                        detail = "Remote file is missing after adb push."
                        record.integrity_status = "failed"
                    else:
                        detail = (proc.stderr or "Remote batch verification did not return a valid result.").strip()[-800:]
                        record.integrity_status = "not_verified"
                    record.timestamp_status = "not_verified"
                    record.source_delete_status = "retained"
                    record.error = detail
                    first_failure = first_failure or record
                    continue
                remote_size, actual_epoch, remote_hash = int(result.group(1)), int(result.group(2)), result.group(3).lower()
                if remote_size != expected_size:
                    record.integrity_status = "failed"
                    record.timestamp_status = "not_verified"
                    record.error = f"Remote size mismatch: expected {expected_size:,} bytes, received {remote_size:,}."
                    record.source_delete_status = "retained"
                    first_failure = first_failure or record
                    continue
                if remote_hash != local_hash:
                    record.integrity_status = "failed"
                    record.timestamp_status = "not_verified"
                    record.remote_sha256 = remote_hash
                    record.error = "Remote SHA-256 does not match the local source; source retained."
                    record.source_delete_status = "retained"
                    first_failure = first_failure or record
                    continue
                record.remote_sha256 = remote_hash
                record.integrity_status = "verified"
                if abs(actual_epoch - expected_epoch) > 2:
                    record.timestamp_status = "not_verified"
                    record.error = f"Android timestamp differs from expected by {abs(actual_epoch - expected_epoch)} seconds."
                    record.source_delete_status = "retained"
                    first_failure = first_failure or record
                    continue
                record.integrity_status = "verified"
                record.timestamp_expected = iso_value
                record.timestamp_actual = str(actual_epoch)
                record.timestamp_status = "verified"
                # Confirm the local source remained unchanged while ADB was working.
                try:
                    after = record.item.path.stat()
                except OSError as exc:
                    record.error = f"Could not recheck local source after transfer: {exc}"
                    record.source_delete_status = "retained"
                    first_failure = first_failure or record
                    continue
                if (after.st_size, after.st_mtime_ns) != (expected_size, before_mtime_ns):
                    record.error = "Local source changed during transfer; source retained for safety."
                    record.source_delete_status = "retained"
                    first_failure = first_failure or record
                    continue
                try:
                    record.item.path.unlink()
                except OSError as exc:
                    record.error = f"Remote transfer verified, but local source could not be deleted: {exc}"
                    record.source_delete_status = "retained"
                    first_failure = first_failure or record
                    continue
                record.source_delete_status = "deleted_after_verification"
                record.media_scan_status = "queued"
        if progress:
            progress.step(len(chunk))
    return first_failure
