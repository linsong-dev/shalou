# -*- coding: utf-8 -*-
"""Stage 3 case_prototype schema and migration contracts."""
from __future__ import annotations

import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "engine"))

from shalou.codex_adapter import CodexMemoryAdapter
from shalou import diegin_integration as di
from shalou.core import Shalou


def _adapter(tmp_path):
    storage = tmp_path / "shalou"
    di.close_memory()
    di._MEMORY_ADAPTER = CodexMemoryAdapter(storage_path=str(storage))
    return storage


def _row(storage, uid):
    con = sqlite3.connect(storage / "memory.db")
    try:
        return con.execute(
            "SELECT text, metadata, status FROM memory_units WHERE uid=?",
            (uid,),
        ).fetchone()
    finally:
        con.close()


def test_writer_persists_case_prototype_json(tmp_path):
    storage = _adapter(tmp_path)

    uid = di.write_case_prototype(
        "同类场景出现两次后，先做只读验证再修改",
        uid_seed="scene-1",
        metadata={"round": 42},
    )

    text, metadata, outer_status = _row(storage, uid)
    document = json.loads(text)
    assert di.case_prototype_schema_issues(document) == []
    assert document["id"] == "case_42_" + uid
    assert document["source"] == "叙事类比通道"
    assert document["narrative_summary"].startswith("同类场景")
    assert document["status"] == "pending"
    assert document["ttl_rounds"] == 50
    assert document["created_round"] == "42"
    assert document["expire_round"] == "92"
    assert json.loads(metadata)["schema_version"] == "1.0"
    assert outer_status == "active"
    di.close_memory()


def test_outcome_updates_json_body_and_promotion_status(tmp_path):
    storage = _adapter(tmp_path)
    uid = di.write_case_prototype(
        "重复验证后复用的处理路径",
        uid_seed="scene-2",
        metadata={"round": 50},
    )

    for round_id in (51, 52, 53):
        result = di.record_case_outcome(uid, ok=True, note="verified", round_id=round_id)

    document = json.loads(_row(storage, uid)[0])
    assert result["promotable"] is True
    assert document["hit_count"] == 3
    assert document["success_count"] == 3
    assert document["failure_count"] == 0
    assert document["consecutive_success"] == 3
    assert document["last_hit_round"] == "53"
    assert document["status"] == "ready_to_convert"
    assert document["metadata"]["conversion_target"] == "abstract"
    assert di.case_prototype_schema_issues(document) == []

    failed = di.record_case_outcome(
        uid, ok=False, note="regressed", round_id=54)
    document = json.loads(_row(storage, uid)[0])
    assert failed["status"] == "pending"
    assert document["status"] == "pending"
    assert "conversion_target" not in document["metadata"]
    di.close_memory()


def test_legacy_migration_is_dry_run_first_and_idempotent(tmp_path):
    storage = tmp_path / "shalou"
    core = Shalou(storage_path=str(storage), spaces=[Shalou.SPACE_CASE_PROTOTYPE])
    try:
        uid = core.add_unit(
            text="旧版纯文本叙事",
            source="case_prototype",
            uid="legacycase000001",
            space=Shalou.SPACE_CASE_PROTOTYPE,
            metadata={
                "consecutive_success": 2,
                "total_success": 2,
                "total_fail": 1,
                "round": 10,
            },
        ).uid
        core.save()
    finally:
        core.close()

    dry = di.migrate_case_prototypes(storage_path=str(storage), apply=False)
    assert dry["changed"] == 1
    assert dry["applied"] is False
    assert "旧版纯文本叙事" in _row(storage, uid)[0]

    applied = di.migrate_case_prototypes(storage_path=str(storage), apply=True)
    assert applied["changed"] == 1
    document = json.loads(_row(storage, uid)[0])
    assert document["narrative_summary"] == "旧版纯文本叙事"
    assert document["status"] == "pending"
    assert document["hit_count"] == 3
    assert document["success_count"] == 2
    assert document["failure_count"] == 1
    assert document["metadata"]["legacy_outer_status"] == "active"
    assert di.case_prototype_schema_issues(document) == []

    again = di.migrate_case_prototypes(storage_path=str(storage), apply=True)
    assert again["changed"] == 0


def test_legacy_migration_preserves_outer_status_and_promotion_threshold(tmp_path):
    storage = tmp_path / "shalou"
    core = Shalou(storage_path=str(storage), spaces=[Shalou.SPACE_CASE_PROTOTYPE])
    try:
        dormant_uid = core.add_unit(
            text="休眠中的旧版案例",
            source="case_prototype",
            uid="legacydormant0001",
            space=Shalou.SPACE_CASE_PROTOTYPE,
            metadata={
                "consecutive_success": 2,
                "total_success": 2,
                "total_fail": 0,
                "round": 20,
            },
            status="dormant",
        ).uid
        ready_uid = core.add_unit(
            text="已经连续验证三次的旧版案例",
            source="case_prototype",
            uid="legacyready000001",
            space=Shalou.SPACE_CASE_PROTOTYPE,
            metadata={
                "consecutive_success": 3,
                "total_success": 3,
                "total_fail": 0,
                "round": 30,
            },
        ).uid
        core.save()
    finally:
        core.close()

    applied = di.migrate_case_prototypes(storage_path=str(storage), apply=True)
    assert applied["changed"] == 2

    dormant_text, _, dormant_outer = _row(storage, dormant_uid)
    ready_text, ready_metadata, ready_outer = _row(storage, ready_uid)
    dormant_doc = json.loads(dormant_text)
    ready_doc = json.loads(ready_text)
    assert dormant_outer == "dormant"
    assert ready_outer == "active"
    assert dormant_doc["status"] == "pending"
    assert dormant_doc["metadata"]["legacy_outer_status"] == "dormant"
    assert ready_doc["status"] == "ready_to_convert"
    assert ready_doc["metadata"]["conversion_target"] == "abstract"
    assert json.loads(ready_metadata)["legacy_outer_status"] == "active"
    assert di.case_prototype_schema_issues(dormant_doc) == []
    assert di.case_prototype_schema_issues(ready_doc) == []
