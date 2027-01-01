"""Reversible migration for legacy state/raw_file semantic rows.

The migration is dry-run by default.  With ``apply=True`` it:

1. creates and verifies an online SQLite backup;
2. appends full legacy rows to a cold-store JSONL file and fsyncs it;
3. replaces the in-core rows with canonical archived ``codex`` cold pointers.

No row is physically deleted.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple

from .space_contract import LEGACY_SPACES


SCHEMA = "shalou.legacy_space_migration.v1"


def _db_path(storage_path: str | os.PathLike[str]) -> Path:
    return Path(storage_path).expanduser().resolve() / "memory.db"


def _read_rows(connection: sqlite3.Connection) -> List[sqlite3.Row]:
    placeholders = ",".join("?" for _ in LEGACY_SPACES)
    return list(
        connection.execute(
            "SELECT uid,space,text,source,path,metadata,timestamp,embedding,"
            "strength,status,last_accessed,access_count "
            "FROM memory_units WHERE space IN (%s) "
            "ORDER BY space,rowid" % placeholders,
            tuple(LEGACY_SPACES),
        ).fetchall()
    )


def _row_payload(row: sqlite3.Row) -> Dict[str, Any]:
    embedding = row["embedding"]
    return {
        "uid": row["uid"],
        "space": row["space"],
        "text": row["text"],
        "source": row["source"],
        "path": row["path"],
        "metadata": row["metadata"],
        "timestamp": row["timestamp"],
        "embedding_base64": (
            base64.b64encode(bytes(embedding)).decode("ascii")
            if embedding is not None
            else None
        ),
        "strength": row["strength"],
        "status": row["status"],
        "last_accessed": row["last_accessed"],
        "access_count": row["access_count"],
    }


def _backup(connection: sqlite3.Connection, storage: Path) -> Path:
    backup_dir = storage / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    target = backup_dir / ("memory.pre_legacy_space_migration_%s.db" % stamp)
    suffix = 1
    while target.exists():
        target = backup_dir / (
            "memory.pre_legacy_space_migration_%s_%02d.db" % (stamp, suffix)
        )
        suffix += 1
    destination = sqlite3.connect(str(target), timeout=30.0)
    try:
        connection.backup(destination)
        destination.commit()
    finally:
        destination.close()
    check = sqlite3.connect("file:%s?mode=ro" % target.as_posix(), uri=True)
    try:
        integrity = str(check.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        check.close()
    if integrity.lower() != "ok":
        raise RuntimeError("legacy migration backup integrity=%s" % integrity)
    return target


def _existing_cold_uids(path: Path) -> set[str]:
    found: set[str] = set()
    if not path.is_file():
        return found
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            try:
                item = json.loads(line)
            except Exception:
                continue
            uid = str(item.get("uid") or "")
            if uid:
                found.add(uid)
    return found


def _append_cold_rows(path: Path, rows: Iterable[sqlite3.Row]) -> Tuple[int, int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    known = _existing_cold_uids(path)
    appended = 0
    appended_bytes = 0
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            uid = str(row["uid"])
            if uid in known:
                continue
            line = json.dumps(_row_payload(row), ensure_ascii=False, sort_keys=True)
            handle.write(line + "\n")
            known.add(uid)
            appended += 1
            appended_bytes += len(line.encode("utf-8")) + 1
        handle.flush()
        os.fsync(handle.fileno())
    return appended, appended_bytes


def _pointer_update(
    row: sqlite3.Row,
    *,
    cold_path: Path,
    raw_bytes: bytes,
    round_no: int | None,
) -> Tuple[str, str, str]:
    digest = hashlib.sha256(raw_bytes).hexdigest()
    filename = cold_path.name
    pointer = "%s#%s" % (filename, row["uid"])
    summary = json.dumps(
        {
            "type": "legacy_space_cold_pointer",
            "uid": row["uid"],
            "original_space": row["space"],
            "original_status": row["status"],
            "intent_summary": str(row["text"] or "")[:300],
            "cold_pointer": pointer,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    metadata = {
        "storage_tier": "cold",
        "cold_pointer": pointer,
        "cold_sha256": digest,
        "original_space": row["space"],
        "original_status": row["status"],
        "original_source": row["source"],
        "cold_saved_round": round_no,
        "migration_schema": SCHEMA,
    }
    return summary, json.dumps(metadata, ensure_ascii=False, sort_keys=True), digest


def migrate_legacy_spaces(
    storage_path: str | os.PathLike[str],
    *,
    apply: bool = False,
    round_no: int | None = None,
) -> Dict[str, Any]:
    """Migrate legacy rows and return a machine-readable receipt."""
    storage = Path(storage_path).expanduser().resolve()
    db_path = _db_path(storage)
    result: Dict[str, Any] = {
        "schema": SCHEMA,
        "mode": "apply" if apply else "dry-run",
        "storage_path": str(storage),
        "db_path": str(db_path),
        "round": round_no,
        "eligible": 0,
        "by_space": {},
        "applied": 0,
        "physical_deletions": 0,
        "cold_files": {},
        "backup": None,
        "ok": False,
    }
    if not db_path.is_file():
        result["error"] = "memory_db_not_found"
        return result

    connection = sqlite3.connect(str(db_path), timeout=30.0)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA busy_timeout=30000")
        rows = _read_rows(connection)
        for row in rows:
            space = str(row["space"])
            result["by_space"][space] = result["by_space"].get(space, 0) + 1
        result["eligible"] = len(rows)
        if not apply or not rows:
            result["ok"] = True
            return result

        result["backup"] = str(_backup(connection, storage))
        grouped: Dict[str, List[sqlite3.Row]] = {}
        for row in rows:
            grouped.setdefault(str(row["space"]), []).append(row)

        prepared: List[Tuple[sqlite3.Row, Path, str, str]] = []
        for space, group in grouped.items():
            cold_path = storage / "cold_store" / ("legacy_%s.jsonl" % space)
            appended, appended_bytes = _append_cold_rows(cold_path, group)
            result["cold_files"][space] = {
                "path": str(cold_path),
                "appended": appended,
                "appended_bytes": appended_bytes,
            }
            for row in group:
                raw = json.dumps(
                    _row_payload(row),
                    ensure_ascii=False,
                    sort_keys=True,
                ).encode("utf-8")
                summary, metadata, _digest = _pointer_update(
                    row,
                    cold_path=cold_path,
                    raw_bytes=raw,
                    round_no=round_no,
                )
                prepared.append((row, cold_path, summary, metadata))

        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.executemany(
                "UPDATE memory_units SET space=?, text=?, metadata=?, "
                "embedding=NULL, status='archived' WHERE uid=?",
                [
                    (
                        "codex",
                        summary,
                        metadata,
                        row["uid"],
                    )
                    for row, _cold_path, summary, metadata in prepared
                ],
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise

        integrity = str(
            connection.execute("PRAGMA integrity_check").fetchone()[0]
        )
        if integrity.lower() != "ok":
            raise RuntimeError("post-migration integrity=%s" % integrity)
        result["applied"] = len(prepared)
        result["integrity"] = integrity
        result["ok"] = True
        return result
    except Exception as exc:
        result["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:240])
        return result
    finally:
        connection.close()
