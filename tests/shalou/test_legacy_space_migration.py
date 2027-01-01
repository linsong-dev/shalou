"""Reversible migration for legacy state/raw_file rows."""
from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from pathlib import Path
import sys

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[2] / "engine"),
)

from shalou.core import Shalou
from shalou.space_migration import migrate_legacy_spaces


def _insert_legacy(storage: Path, table: sqlite3.Connection):
    rows = [
        (
            "legacy-state",
            "state",
            "legacy tool echo",
            "post_tool",
            "",
            json.dumps({"round": 10}),
            10.0,
            b"\x01\x02\x03",
            0.5,
            "dormant",
            11.0,
            2,
        ),
        (
            "legacy-file",
            "raw_file",
            "old file import",
            "raw_file",
            "old.txt",
            "{}",
            20.0,
            b"\x04\x05",
            0.8,
            "active",
            21.0,
            1,
        ),
    ]
    table.executemany(
        "INSERT INTO memory_units("
        "uid,space,text,source,path,metadata,timestamp,embedding,strength,"
        "status,last_accessed,access_count"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    table.commit()


def test_legacy_space_migration_is_backed_up_reversible_and_idempotent(tmp_path):
    storage = tmp_path / "shalou"
    memory = Shalou(storage_path=str(storage), persist=True, spaces=[])
    memory.close()

    db_path = storage / "memory.db"
    connection = sqlite3.connect(str(db_path))
    try:
        _insert_legacy(storage, connection)
    finally:
        connection.close()

    dry = migrate_legacy_spaces(storage, apply=False, round_no=600)
    assert dry["ok"] is True
    assert dry["eligible"] == 2
    assert dry["by_space"] == {"raw_file": 1, "state": 1}
    assert dry["applied"] == 0
    assert dry["backup"] is None
    assert not (storage / "cold_store").exists()

    applied = migrate_legacy_spaces(storage, apply=True, round_no=600)
    assert applied["ok"] is True
    assert applied["applied"] == 2
    assert applied["physical_deletions"] == 0
    assert Path(applied["backup"]).is_file()

    connection = sqlite3.connect(str(db_path))
    connection.row_factory = sqlite3.Row
    try:
        rows = {
            row["uid"]: row
            for row in connection.execute(
                "SELECT * FROM memory_units ORDER BY uid"
            )
        }
    finally:
        connection.close()

    for uid, original_space in (
        ("legacy-state", "state"),
        ("legacy-file", "raw_file"),
    ):
        row = rows[uid]
        assert row["space"] == "codex"
        assert row["status"] == "archived"
        assert row["embedding"] is None
        metadata = json.loads(row["metadata"])
        assert metadata["original_space"] == original_space
        assert metadata["storage_tier"] == "cold"
        cold_path = Path(applied["cold_files"][original_space]["path"])
        cold_lines = [
            json.loads(line)
            for line in cold_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        payload = next(item for item in cold_lines if item["uid"] == uid)
        assert base64.b64decode(payload["embedding_base64"])
        raw = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
        assert metadata["cold_sha256"] == hashlib.sha256(raw).hexdigest()

    second = migrate_legacy_spaces(storage, apply=True, round_no=601)
    assert second["ok"] is True
    assert second["eligible"] == 0
    assert second["applied"] == 0
