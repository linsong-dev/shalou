# -*- coding: utf-8 -*-
"""P1.7 replay deduplication storage contracts."""
from __future__ import annotations

import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "engine"))

from shalou.core import (
    Shalou,
    migrate_replay_dedup,
    replay_dedup_get,
    replay_dedup_key,
    replay_dedup_put,
)


def _storage(tmp_path):
    storage = tmp_path / "shalou"
    instance = Shalou(storage_path=str(storage), spaces=[])
    instance.close()
    return storage


def _state(storage):
    con = sqlite3.connect(storage / "memory.db")
    try:
        row = con.execute(
            "SELECT text FROM memory_units "
            "WHERE space='engine_state' AND uid='engine_state_doc'"
        ).fetchone()
    finally:
        con.close()
    return json.loads(row[0]) if row else {}


def test_replay_dedup_persists_entry_and_returns_original_ack(tmp_path):
    storage = _storage(tmp_path)
    key = replay_dedup_key(client_request_id="req-20261105-1")

    first = replay_dedup_put(
        str(storage),
        key,
        workflow_id="W13",
        client_request_id="req-20261105-1",
        audit_id="audit_91",
        event_seq=91,
        round_id="1829",
        ack={"ok": True, "audit_id": "audit_91"},
    )
    second = replay_dedup_put(
        str(storage),
        key,
        workflow_id="W13",
        client_request_id="req-20261105-1",
        audit_id="audit_999",
        event_seq=999,
        round_id="1830",
        ack={"ok": False, "audit_id": "audit_999"},
    )

    entries = _state(storage)["persistence"]["replay_dedup"]
    assert first["status"] == "inserted"
    assert second["status"] == "duplicate"
    assert isinstance(entries, dict)
    assert len(entries) == 1
    assert entries[key]["audit_id"] == "audit_91"
    assert entries[key]["event_seq"] == 91
    assert entries[key]["space"] == ""
    assert replay_dedup_get(str(storage), key)["ack"] == {
        "ok": True,
        "audit_id": "audit_91",
    }


def test_w01_to_w13_have_stable_keys(tmp_path):
    storage = _storage(tmp_path)
    workflows = ["W%02d" % index for index in range(1, 14)]

    for workflow_id in workflows:
        client_request_id = (
            "req-%s" % workflow_id if workflow_id == "W13" else ""
        )
        kwargs = {
            "workflow_id": workflow_id,
            "client_request_id": client_request_id,
            "object_id": "object-%s" % workflow_id,
            "round_id": "1829",
            "payload_hash": "sha256:%s" % workflow_id,
        }
        key1 = replay_dedup_key(
            client_request_id=client_request_id,
            object_id=kwargs["object_id"],
            round_id=kwargs["round_id"],
            payload_hash=kwargs["payload_hash"],
        )
        key2 = replay_dedup_key(
            payload_hash=kwargs["payload_hash"],
            round_id=kwargs["round_id"],
            object_id=kwargs["object_id"],
            client_request_id=client_request_id,
        )
        assert key1 == key2
        replay_dedup_put(
            str(storage),
            key1,
            audit_id="audit_%s" % workflow_id[1:],
            event_seq=int(workflow_id[1:]),
            ack={"ok": True, "workflow_id": workflow_id},
            **kwargs,
        )

    entries = _state(storage)["persistence"]["replay_dedup"]
    assert isinstance(entries, dict)
    assert len(entries) == 13
    assert {entry["workflow_id"] for entry in entries.values()} == set(workflows)


def test_replay_dedup_retains_latest_500_entries(tmp_path):
    storage = _storage(tmp_path)

    for index in range(505):
        key = replay_dedup_key(
            object_id="object-%d" % index,
            round_id="1829",
            payload_hash="hash-%d" % index,
        )
        replay_dedup_put(
            str(storage),
            key,
            workflow_id="W01",
            object_id="object-%d" % index,
            round_id="1829",
            payload_hash="hash-%d" % index,
            audit_id="audit_%d" % index,
            event_seq=index,
            ack={"ok": True, "event_seq": index},
        )

    entries = _state(storage)["persistence"]["replay_dedup"]
    assert isinstance(entries, dict)
    assert len(entries) == 500
    values = list(entries.values())
    assert values[0]["event_seq"] == 5
    assert values[-1]["event_seq"] == 504


def test_replay_dedup_list_migrates_to_keyed_object(tmp_path):
    storage = _storage(tmp_path)
    replay_dedup_put(str(storage), "seed", ack={"ok": True})
    legacy = [
        {
            "key": "business_key:legacy",
            "audit_id": "audit_7",
            "event_seq": 7,
            "ack": {"ok": True},
        }
    ]
    con = sqlite3.connect(storage / "memory.db")
    try:
        con.execute(
            "UPDATE memory_units SET text=? "
            "WHERE space='engine_state' AND uid='engine_state_doc'",
            (
                json.dumps(
                    {"persistence": {"replay_dedup": legacy}},
                    ensure_ascii=False,
                ),
            ),
        )
        con.commit()
    finally:
        con.close()

    preview = migrate_replay_dedup(str(storage), dry_run=True)
    assert preview["status"] == "would_migrate"
    assert isinstance(
        _state(storage)["persistence"]["replay_dedup"], list
    )

    applied = migrate_replay_dedup(str(storage))
    migrated = _state(storage)["persistence"]["replay_dedup"]
    assert applied["status"] == "migrated"
    assert isinstance(migrated, dict)
    assert migrated["business_key:legacy"]["audit_id"] == "audit_7"
    assert "key" not in migrated["business_key:legacy"]
