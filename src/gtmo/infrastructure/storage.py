"""SQLite-backed authoritative processing and recovery store."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Optional

from ..domain.models import ListRow, ManifestEntry, MetadataRecord, STATE_DB_NAME


class StateStore:
    """Single durable store for manifests, worklists, stage journal and migration.

    The database is deliberately placed beside the separately downloaded
    metadata.csv. SQLite transactions use FULL synchronous writes; the program
    never relies on a checkpoint alone when deciding that a file is complete.
    """

    SCHEMA_VERSION = 5

    def __init__(self, target_dir: Path):
        self.target_dir = target_dir.resolve()
        self.path = self.target_dir / STATE_DB_NAME
        self.target_dir.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connection(self, write: bool = False):
        conn = sqlite3.connect(str(self.path), timeout=60)
        try:
            conn.execute("PRAGMA busy_timeout=60000")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=FULL")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.commit()
        except Exception:
            if write:
                conn.rollback()
            raise
        finally:
            conn.close()

    def _initialize(self) -> None:
        with self._connection(write=True) as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS db_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS manifest_cache (
                    archive_key TEXT PRIMARY KEY,
                    archive_name TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS manifest_snapshot (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    fingerprint TEXT NOT NULL,
                    summary_json TEXT NOT NULL,
                    entries_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS manifest_entries (
                    archive_name TEXT NOT NULL,
                    src TEXT NOT NULL,
                    member_path TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (archive_name, src, member_path)
                );
                CREATE TABLE IF NOT EXISTS worklists (
                    fingerprint TEXT PRIMARY KEY,
                    row_count INTEGER NOT NULL,
                    rows_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS work_items (
                    item_key TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS worklist_builds (
                    fingerprint TEXT PRIMARY KEY,
                    expected_count INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    completed_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS worklist_items (
                    fingerprint TEXT NOT NULL,
                    item_index INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (fingerprint, item_index)
                );
                CREATE TABLE IF NOT EXISTS legacy_work_items (
                    item_key TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    workflow TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    last_stage TEXT
                );
                CREATE TABLE IF NOT EXISTS stage_events (
                    run_id TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    status TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, stage)
                );
                CREATE TABLE IF NOT EXISTS archive_progress (
                    archive_key TEXT PRIMARY KEY,
                    group_name TEXT,
                    status TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS extraction_entries (
                    archive_key TEXT NOT NULL,
                    member_name TEXT NOT NULL,
                    member_size INTEGER,
                    member_crc TEXT,
                    status TEXT NOT NULL,
                    output_path TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (archive_key, member_name)
                );
                CREATE TABLE IF NOT EXISTS extraction_fingerprints (
                    archive_key TEXT NOT NULL,
                    member_name TEXT NOT NULL,
                    output_path TEXT NOT NULL,
                    observed_size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    ctime_ns INTEGER NOT NULL,
                    st_dev INTEGER NOT NULL,
                    st_ino INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    actual_crc32 TEXT NOT NULL,
                    expected_size INTEGER NOT NULL,
                    expected_crc32 TEXT NOT NULL,
                    validation_status TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (archive_key, member_name)
                );
                CREATE INDEX IF NOT EXISTS idx_extraction_fingerprints_path
                    ON extraction_fingerprints(output_path);
                CREATE TABLE IF NOT EXISTS operation_status (
                    item_key TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    status TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (item_key, operation)
                );
                CREATE INDEX IF NOT EXISTS idx_operation_status_operation
                    ON operation_status(operation);
                CREATE TABLE IF NOT EXISTS metadata_cache (
                    source_path TEXT PRIMARY KEY,
                    sha256 TEXT NOT NULL,
                    records_json TEXT NOT NULL,
                    row_count INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS legacy_imports (
                    source_path TEXT PRIMARY KEY,
                    sha256 TEXT NOT NULL,
                    byte_count INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    contents BLOB NOT NULL,
                    imported_at TEXT NOT NULL
                );
            """)
            current_schema = conn.execute(
                "SELECT value FROM db_meta WHERE key='schema_version'"
            ).fetchone()
            if current_schema:
                try:
                    if int(current_schema[0]) > self.SCHEMA_VERSION:
                        raise RuntimeError(
                            f"state.db was created by a newer GTMO database schema ({current_schema[0]}). "
                            "Use the newer GTMO version; this older release will not downgrade it."
                        )
                except ValueError:
                    raise RuntimeError("state.db contains an invalid schema version; refusing to overwrite its state.")
            # v5 keeps the v4 table layout intact. The migration records the
            # new path/reconciliation semantics without rewriting or pruning data.
            if current_schema and str(current_schema[0]) == "4":
                conn.execute(
                    "INSERT INTO db_meta(key,value) VALUES('schema_migration_5',?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (datetime.now().isoformat(timespec="seconds"),),
                )
            conn.execute(
                "INSERT INTO db_meta(key,value) VALUES('schema_version',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(self.SCHEMA_VERSION),),
            )
            conn.execute(
                "INSERT INTO db_meta(key,value) VALUES('target_dir',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(self.target_dir),),
            )

    def get_json(self, key: str, default=None):
        with self._connection() as conn:
            row = conn.execute("SELECT value FROM db_meta WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row[0])
        except (ValueError, TypeError):
            return default

    def set_json(self, key: str, value) -> None:
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO db_meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, payload)
            )

    def put_manifest_cache(self, archive: Path, payload: dict) -> None:
        key = str(archive.resolve()).casefold()
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO manifest_cache(archive_key,archive_name,payload_json,updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(archive_key) DO UPDATE SET archive_name=excluded.archive_name, "
                "payload_json=excluded.payload_json, updated_at=excluded.updated_at",
                (key, archive.name, json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str),
                 datetime.now().isoformat(timespec="seconds")),
            )

    def get_manifest_cache(self, archive: Path) -> Optional[dict]:
        key = str(archive.resolve()).casefold()
        with self._connection() as conn:
            row = conn.execute("SELECT payload_json FROM manifest_cache WHERE archive_key=?", (key,)).fetchone()
        if not row:
            return None
        try:
            payload = json.loads(row[0])
            return payload if isinstance(payload, dict) else None
        except (ValueError, TypeError):
            return None

    def save_manifest_snapshot(self, summary, entries: list) -> None:
        serial_entries = [entry.__dict__ for entry in entries]
        fingerprint = hashlib.sha256(
            json.dumps(serial_entries, ensure_ascii=False, sort_keys=True, default=str,
                       separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        summary_payload = summary.__dict__ if hasattr(summary, "__dict__") else summary
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO manifest_snapshot(id,fingerprint,summary_json,entries_json,updated_at) "
                "VALUES(1,?,?,?,?) ON CONFLICT(id) DO UPDATE SET fingerprint=excluded.fingerprint, "
                "summary_json=excluded.summary_json, entries_json=excluded.entries_json, updated_at=excluded.updated_at",
                (fingerprint, json.dumps(summary_payload, ensure_ascii=False, default=str),
                 json.dumps(serial_entries, ensure_ascii=False, default=str),
                 datetime.now().isoformat(timespec="seconds")),
            )

    def get_migrated_manifest_entries(self, archive_name: str) -> list:
        """Return old manifest rows imported from manifest.json/manifest.csv."""
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM manifest_entries WHERE archive_name=? AND src='zip' ORDER BY member_path",
                (archive_name,),
            ).fetchall()
        result = []
        for row in rows:
            try:
                payload = json.loads(row[0])
                result.append(ManifestEntry(
                    src="zip", archive=archive_name, path=str(payload.get("path", "")),
                    name=str(payload.get("name", "")), ext=str(payload.get("ext", "")).casefold(),
                    size=(int(payload["size"]) if payload.get("size") not in (None, "") else None),
                    modified=str(payload.get("modified", "")) or None,
                    crc=str(payload.get("crc", "")).upper() or None,
                    album=str(payload.get("album", "")) or None,
                    is_json=bool(payload.get("is_json", False)),
                ))
            except (ValueError, TypeError, KeyError):
                return []
        return result

    @staticmethod
    def _serialize_list_row(row: ListRow) -> dict:
        data = dict(row.__dict__)
        for key in ("target_date", "current_date"):
            if data.get(key):
                data[key] = data[key].isoformat()
        return data

    @staticmethod
    def _deserialize_list_row(data: dict) -> ListRow:
        row_data = dict(data)
        for key in ("target_date", "current_date"):
            if row_data.get(key):
                row_data[key] = datetime.fromisoformat(row_data[key])
        return ListRow(**row_data)

    def begin_worklist_build(self, fingerprint: str, expected_count: int) -> int:
        """Begin or resume a partially built worklist; return reusable saved row count."""
        now = datetime.now().isoformat(timespec="seconds")
        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT expected_count,status FROM worklist_builds WHERE fingerprint=?",
                (fingerprint,),
            ).fetchone()
            if existing and int(existing[0]) != int(expected_count):
                conn.execute("DELETE FROM worklist_items WHERE fingerprint=?", (fingerprint,))
                conn.execute("DELETE FROM worklist_builds WHERE fingerprint=?", (fingerprint,))
                existing = None
            if not existing:
                conn.execute(
                    "INSERT INTO worklist_builds(fingerprint,expected_count,status,completed_count,updated_at) "
                    "VALUES(?,?,'building',0,?)",
                    (fingerprint, int(expected_count), now),
                )
            else:
                conn.execute(
                    "UPDATE worklist_builds SET status='building',updated_at=? WHERE fingerprint=?",
                    (now, fingerprint),
                )
            row = conn.execute(
                "SELECT COUNT(*) FROM worklist_items WHERE fingerprint=?",
                (fingerprint,),
            ).fetchone()
            count = int(row[0]) if row else 0
            conn.execute(
                "UPDATE worklist_builds SET completed_count=?,updated_at=? WHERE fingerprint=?",
                (count, now, fingerprint),
            )
            return count

    def load_partial_worklist(self, fingerprint: str, expected_count: int) -> dict[int, ListRow]:
        """Load valid individual rows saved before an interrupted worklist build."""
        with self._connection() as conn:
            build = conn.execute(
                "SELECT expected_count FROM worklist_builds WHERE fingerprint=?",
                (fingerprint,),
            ).fetchone()
            if not build or int(build[0]) != int(expected_count):
                return {}
            rows = conn.execute(
                "SELECT item_index,payload_json FROM worklist_items "
                "WHERE fingerprint=? ORDER BY item_index",
                (fingerprint,),
            ).fetchall()
        result: dict[int, ListRow] = {}
        invalid_indices = []
        for index, payload in rows:
            try:
                row = self._deserialize_list_row(json.loads(payload))
                if int(index) < 1 or int(index) > int(expected_count) or row.item_id != int(index):
                    invalid_indices.append(int(index))
                    continue
                result[int(index)] = row
            except (ValueError, TypeError, KeyError):
                invalid_indices.append(int(index))
        if invalid_indices:
            with self._connection(write=True) as conn:
                conn.executemany(
                    "DELETE FROM worklist_items WHERE fingerprint=? AND item_index=?",
                    [(fingerprint, index) for index in invalid_indices],
                )
        return result

    def save_partial_worklist_batch(self, fingerprint: str, rows: list[ListRow]) -> None:
        """Commit a small batch so a power loss repeats at most the current batch."""
        if not rows:
            return
        now = datetime.now().isoformat(timespec="seconds")
        serial = [
            (fingerprint, int(row.item_id),
             json.dumps(self._serialize_list_row(row), ensure_ascii=False, separators=(",", ":")), now)
            for row in rows
        ]
        with self._connection(write=True) as conn:
            conn.executemany(
                "INSERT INTO worklist_items(fingerprint,item_index,payload_json,updated_at) "
                "VALUES(?,?,?,?) ON CONFLICT(fingerprint,item_index) DO UPDATE SET "
                "payload_json=excluded.payload_json,updated_at=excluded.updated_at",
                serial,
            )
            count = conn.execute(
                "SELECT COUNT(*) FROM worklist_items WHERE fingerprint=?", (fingerprint,)
            ).fetchone()[0]
            conn.execute(
                "UPDATE worklist_builds SET completed_count=?,updated_at=? WHERE fingerprint=?",
                (int(count), now, fingerprint),
            )

    def save_worklist(self, fingerprint: str, rows: list) -> None:
        """Publish a completed worklist once; partial rows are removed atomically."""
        serial = [self._serialize_list_row(row) for row in rows]
        now = datetime.now().isoformat(timespec="seconds")
        payload = json.dumps(serial, ensure_ascii=False, separators=(",", ":"))
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO worklists(fingerprint,row_count,rows_json,updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(fingerprint) DO UPDATE SET row_count=excluded.row_count, "
                "rows_json=excluded.rows_json, updated_at=excluded.updated_at",
                (fingerprint, len(serial), payload, now),
            )
            conn.execute("DELETE FROM worklist_items WHERE fingerprint=?", (fingerprint,))
            conn.execute(
                "INSERT INTO worklist_builds(fingerprint,expected_count,status,completed_count,updated_at) "
                "VALUES(?,?,'complete',?,?) ON CONFLICT(fingerprint) DO UPDATE SET "
                "expected_count=excluded.expected_count,status='complete',completed_count=excluded.completed_count,updated_at=excluded.updated_at",
                (fingerprint, len(serial), len(serial), now),
            )

    def load_legacy_work_items(self) -> list[dict]:
        """Return prior-version list.csv rows imported during the one-time migration."""
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM legacy_work_items ORDER BY rowid"
            ).fetchall()
        result = []
        for (payload,) in rows:
            try:
                data = json.loads(payload)
                if isinstance(data, dict):
                    result.append(data)
            except (ValueError, TypeError):
                return []
        return result

    def clear_legacy_work_items(self) -> None:
        with self._connection(write=True) as conn:
            conn.execute("DELETE FROM legacy_work_items")

    def load_worklist(self, fingerprint: str) -> Optional[list]:
        with self._connection() as conn:
            row = conn.execute("SELECT row_count,rows_json FROM worklists WHERE fingerprint=?", (fingerprint,)).fetchone()
        if not row:
            return None
        try:
            raw = json.loads(row[1])
            if not isinstance(raw, list) or len(raw) != int(row[0]):
                return None
            return [self._deserialize_list_row(data) for data in raw]
        except (ValueError, TypeError, KeyError):
            return None

    def record_stage(self, run_id: str, workflow: str, stage: str, status: str,
                     details: Optional[dict] = None, started_at: Optional[str] = None) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        details_json = json.dumps(details or {}, ensure_ascii=False, separators=(",", ":"), default=str)
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO runs(run_id,workflow,status,started_at,last_stage) VALUES(?,?,?,?,?) "
                "ON CONFLICT(run_id) DO UPDATE SET status=excluded.status,last_stage=excluded.last_stage",
                (run_id, workflow, "in_progress", started_at or now, stage),
            )
            conn.execute(
                "INSERT INTO stage_events(run_id,stage,status,details_json,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(run_id,stage) DO UPDATE SET status=excluded.status,details_json=excluded.details_json,updated_at=excluded.updated_at",
                (run_id, stage, status, details_json, now),
            )

    def finish_run(self, run_id: str, status: str) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._connection(write=True) as conn:
            conn.execute("UPDATE runs SET status=?,finished_at=? WHERE run_id=?", (status, now, run_id))

    def record_archive_progress(self, archive: Path, **details) -> None:
        key = str(archive.resolve()).casefold()
        now = datetime.now().isoformat(timespec="seconds")
        payload = json.dumps(details, ensure_ascii=False, separators=(",", ":"), default=str)
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO archive_progress(archive_key,group_name,status,details_json,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(archive_key) DO UPDATE SET group_name=excluded.group_name,status=excluded.status,"
                "details_json=excluded.details_json,updated_at=excluded.updated_at",
                (key, details.get("group"), details.get("status", "in_progress"), payload, now),
            )

    def record_extraction_entry(self, archive: Path, member: str, size: int, crc: int,
                                status: str, output_path: Optional[Path]) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO extraction_entries(archive_key,member_name,member_size,member_crc,status,output_path,updated_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(archive_key,member_name) DO UPDATE SET "
                "member_size=excluded.member_size,member_crc=excluded.member_crc,status=excluded.status,"
                "output_path=excluded.output_path,updated_at=excluded.updated_at",
                (str(archive.resolve()).casefold(), member, size, f"{crc:08X}", status,
                 str(output_path) if output_path else None, now),
            )

    def record_extraction_entries(self, entries: list[tuple[Path, str, int, int, str, Optional[Path]]]) -> None:
        """Persist a small group of per-entry extraction results in one transaction."""
        if not entries:
            return
        now = datetime.now().isoformat(timespec="seconds")
        rows = [
            (str(archive.resolve()).casefold(), member, size, f"{crc:08X}", status,
             str(output_path) if output_path else None, now)
            for archive, member, size, crc, status, output_path in entries
        ]
        with self._connection(write=True) as conn:
            conn.executemany(
                "INSERT INTO extraction_entries(archive_key,member_name,member_size,member_crc,status,output_path,updated_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(archive_key,member_name) DO UPDATE SET "
                "member_size=excluded.member_size,member_crc=excluded.member_crc,status=excluded.status,"
                "output_path=excluded.output_path,updated_at=excluded.updated_at",
                rows,
            )

    def load_extraction_fingerprints(self) -> dict[tuple[str, str], dict]:
        """Load the compact per-member fingerprint cache once per extraction run."""
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT archive_key,member_name,output_path,observed_size,mtime_ns,ctime_ns,"
                "st_dev,st_ino,sha256,actual_crc32,expected_size,expected_crc32,validation_status "
                "FROM extraction_fingerprints"
            ).fetchall()
        result = {}
        for row in rows:
            result[(row[0], row[1])] = {
                "archive_key": row[0], "member_name": row[1], "output_path": row[2],
                "observed_size": int(row[3]), "mtime_ns": int(row[4]), "ctime_ns": int(row[5]),
                "st_dev": int(row[6]), "st_ino": int(row[7]), "sha256": row[8],
                "actual_crc32": row[9], "expected_size": int(row[10]),
                "expected_crc32": row[11], "validation_status": row[12],
            }
        return result

    def load_source_identity_by_output_path(self) -> dict[str, dict]:
        """Return unambiguous original ZIP identity for already extracted files."""
        identities: dict[str, set[tuple[str, Optional[int], str]]] = defaultdict(set)
        with self._connection() as conn:
            fingerprints = conn.execute(
                "SELECT output_path,member_name,expected_size,expected_crc32,validation_status "
                "FROM extraction_fingerprints WHERE output_path IS NOT NULL AND output_path<>''"
            ).fetchall()
            entries = conn.execute(
                "SELECT output_path,member_name,member_size,member_crc,status "
                "FROM extraction_entries WHERE output_path IS NOT NULL AND output_path<>''"
            ).fetchall()
        trusted_fingerprints = {
            "zip_crc_verified", "metadata_structurally_verified", "size_match_fast",
            "metadata_size_match_fast", "size_changed_present",
        }
        trusted_entries = {
            "extracted_and_crc_verified", "verified", "present", "present_size_changed",
            "present_in_existing_target_size_or_crc_verified",
            "existing_flattened_size_changed_pending_normal_metadata_check",
            "legacy_staging_migrated_and_crc_verified",
        }
        for output, member, size, crc, status in fingerprints:
            if str(status) not in trusted_fingerprints or size is None:
                continue
            try:
                key = os.path.normcase(os.path.abspath(str(output))).casefold()
            except (OSError, TypeError, ValueError):
                continue
            name = PurePosixPath(str(member).replace("\\", "/")).name
            identities[key].add((name, int(size), str(crc or "").upper()))
        for output, member, size, crc, status in entries:
            if str(status) not in trusted_entries or size is None:
                continue
            try:
                key = os.path.normcase(os.path.abspath(str(output))).casefold()
            except (OSError, TypeError, ValueError):
                continue
            name = PurePosixPath(str(member).replace("\\", "/")).name
            identities[key].add((name, int(size), str(crc or "").upper()))
        return {
            key: {"name": value[0], "size": value[1], "crc": value[2]}
            for key, values in identities.items() if len(values) == 1
            for value in values
        }

    def save_extraction_fingerprints(self, records: list[dict]) -> None:
        """Upsert fingerprint records in one durable transaction."""
        if not records:
            return
        now = datetime.now().isoformat(timespec="seconds")
        rows = [(
            r["archive_key"], r["member_name"], r["output_path"], int(r["observed_size"]),
            int(r["mtime_ns"]), int(r["ctime_ns"]), int(r["st_dev"]), int(r["st_ino"]),
            r["sha256"], r["actual_crc32"], int(r["expected_size"]), r["expected_crc32"],
            r["validation_status"], now,
        ) for r in records]
        with self._connection(write=True) as conn:
            conn.executemany(
                "INSERT INTO extraction_fingerprints(archive_key,member_name,output_path,observed_size,"
                "mtime_ns,ctime_ns,st_dev,st_ino,sha256,actual_crc32,expected_size,expected_crc32,"
                "validation_status,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(archive_key,member_name) DO UPDATE SET "
                "output_path=excluded.output_path,observed_size=excluded.observed_size,"
                "mtime_ns=excluded.mtime_ns,ctime_ns=excluded.ctime_ns,st_dev=excluded.st_dev,"
                "st_ino=excluded.st_ino,sha256=excluded.sha256,actual_crc32=excluded.actual_crc32,"
                "expected_size=excluded.expected_size,expected_crc32=excluded.expected_crc32,"
                "validation_status=excluded.validation_status,updated_at=excluded.updated_at",
                rows,
            )

    def record_operation(self, item_key: str, operation: str, status: str, details: Optional[dict] = None) -> None:
        self.record_operations([(item_key, operation, status, details or {})])

    def record_operations(self, operations: list[tuple[str, str, str, dict]]) -> None:
        """Persist per-file operation outcomes using one SQLite transaction."""
        if not operations:
            return
        now = datetime.now().isoformat(timespec="seconds")
        rows = [
            (item_key, operation, status,
             json.dumps(details or {}, ensure_ascii=False, separators=(",", ":"), default=str), now)
            for item_key, operation, status, details in operations
        ]
        with self._connection(write=True) as conn:
            conn.executemany(
                "INSERT INTO operation_status(item_key,operation,status,details_json,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(item_key,operation) DO UPDATE SET status=excluded.status,details_json=excluded.details_json,updated_at=excluded.updated_at",
                rows,
            )

    def load_operation_status_by_output_path(self, operations: tuple[str, ...]) -> dict[str, dict[str, dict]]:
        """Load saved operation outcomes indexed by final output path.

        Older releases keyed rows by the original staging path, but stored the
        final flattened path in details_json. Indexing by that output path lets
        later runs reuse verified work after the staging source has disappeared.
        """
        if not operations:
            return {}
        placeholders = ",".join("?" for _ in operations)
        with self._connection() as conn:
            rows = conn.execute(
                f"SELECT operation,status,details_json,updated_at FROM operation_status "
                f"WHERE operation IN ({placeholders}) ORDER BY updated_at DESC",
                tuple(operations),
            ).fetchall()
        result: dict[str, dict[str, dict]] = {}
        for operation, status, raw_details, updated_at in rows:
            try:
                details = json.loads(raw_details)
            except (ValueError, TypeError):
                continue
            path_text = str(details.get("path", "")).strip()
            if not path_text:
                continue
            try:
                path_key = os.path.normcase(os.path.abspath(path_text)).casefold()
            except (OSError, TypeError, ValueError):
                path_key = path_text.casefold()
            result.setdefault(path_key, {}).setdefault(operation, {
                "status": str(status), "details": details, "updated_at": updated_at,
            })
        return result

    def count_rows(self, table: str) -> int:
        allowed = {"manifest_cache", "work_items", "worklist_items", "extraction_entries", "operation_status"}
        if table not in allowed:
            return 0
        with self._connection() as conn:
            row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        return int(row[0]) if row else 0

    def load_metadata_cache(self, path: Path, sha256: str) -> Optional[list]:
        key = str(path.resolve()).casefold()
        with self._connection() as conn:
            row = conn.execute("SELECT sha256,records_json,row_count FROM metadata_cache WHERE source_path=?", (key,)).fetchone()
        if not row or row[0] != sha256:
            return None
        try:
            records = json.loads(row[1])
            if not isinstance(records, list) or len(records) != int(row[2]):
                return None
            if records and any("media_key" not in r or "dedup_key" not in r for r in records):
                return None
            return [MetadataRecord(
                source_file=str(r["source_file"]), row_number=int(r["row_number"]),
                name=str(r["name"]), size=(int(r["size"]) if r.get("size") is not None else None),
                album=(str(r["album"]) if r.get("album") else None),
                taken_dt=(datetime.fromisoformat(r["taken_dt"]) if r.get("taken_dt") else None),
                media_key=str(r.get("media_key", "")), dedup_key=str(r.get("dedup_key", "")),
            ) for r in records]
        except (ValueError, TypeError, KeyError):
            return None

    def save_metadata_cache(self, path: Path, sha256: str, records: list) -> None:
        key = str(path.resolve()).casefold()
        serial = [{
            "source_file": r.source_file, "row_number": r.row_number, "name": r.name,
            "size": r.size, "album": r.album, "taken_dt": r.taken_dt.isoformat() if r.taken_dt else None,
            "media_key": r.media_key, "dedup_key": r.dedup_key,
        } for r in records]
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO metadata_cache(source_path,sha256,records_json,row_count,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(source_path) DO UPDATE SET sha256=excluded.sha256,records_json=excluded.records_json,"
                "row_count=excluded.row_count,updated_at=excluded.updated_at",
                (key, sha256, json.dumps(serial, ensure_ascii=False, separators=(",", ":")), len(serial),
                 datetime.now().isoformat(timespec="seconds")),
            )
