"""P1.7 test isolation for the live Shalou authority database."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import warnings
from pathlib import Path

import pytest


def _engine_state_fingerprint(db_path: Path) -> dict | None:
    if not db_path.is_file():
        return None
    con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT text FROM memory_units "
            "WHERE space='engine_state' AND uid='engine_state_doc'"
        ).fetchone()
    finally:
        con.close()
    if not row or not row[0]:
        return None
    document = json.loads(row[0])
    replay = (
        document.get("persistence", {}).get("replay_dedup", {})
        if isinstance(document.get("persistence"), dict)
        else {}
    )
    return {
        "document_sha256": hashlib.sha256(row[0].encode("utf-8")).hexdigest(),
        "replay_sha256": hashlib.sha256(
            json.dumps(
                replay, ensure_ascii=False, sort_keys=True
            ).encode("utf-8")
        ).hexdigest(),
    }


def _db_metadata(db_path: Path) -> dict | None:
    if not db_path.is_file():
        return None
    stat = db_path.stat()
    digest = hashlib.sha256()
    with db_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return {
        "sha256": digest.hexdigest(),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
    }


@pytest.fixture(autouse=True)
def guard_live_shalou_db(tmp_path, monkeypatch):
    codex_home = Path(
        os.environ.get("CODEX_HOME") or (Path.home() / ".codex")
    ).resolve()
    live_db = codex_home / "shalou" / "memory.db"
    content_before = _engine_state_fingerprint(live_db)
    metadata_before = _db_metadata(live_db)

    isolated_home = tmp_path / "isolated_codex"
    monkeypatch.setenv("CODEX_HOME", str(isolated_home))
    monkeypatch.setenv("DGEN_HOME", str(isolated_home / "diegin"))
    monkeypatch.setenv(
        "SHALOU_DB", str(isolated_home / "shalou" / "memory.db")
    )

    yield

    content_after = _engine_state_fingerprint(live_db)
    metadata_after = _db_metadata(live_db)
    replay_before = (
        content_before or {}
    ).get("replay_sha256")
    replay_after = (
        content_after or {}
    ).get("replay_sha256")
    assert replay_after == replay_before, (
        "Shalou test isolation failed: live replay_dedup changed"
    )
    if content_after != content_before:
        warnings.warn(
            "Live engine_state changed during the test; "
            "the replay_dedup fingerprint remained equal.",
            RuntimeWarning,
            stacklevel=2,
        )
    if metadata_after != metadata_before:
        warnings.warn(
            "Live Shalou DB metadata changed during the test; "
            "engine_state content remained equal.",
            RuntimeWarning,
            stacklevel=2,
        )
