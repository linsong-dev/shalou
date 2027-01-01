# -*- coding: utf-8 -*-
"""Pattern space is reserved for the W02 attack-7 Schema."""
from __future__ import annotations

import pathlib
import sys

import pytest

sys.path.insert(
    0,
    str(pathlib.Path(__file__).resolve().parents[2] / "engine"),
)

from shalou.core import Shalou
from shalou import diegin_integration
from shalou.diegin_integration import memory_write_pattern, pattern_unit_uid


def test_pattern_uid_never_doubles_pat_prefix():
    assert pattern_unit_uid({"id": "pat_existing"}) == "pat_existing"
    assert pattern_unit_uid({"id": "gongqi_new"}) == "pat_gongqi_new"


def test_w02_writes_canonical_schema_without_double_prefix(tmp_path, monkeypatch):
    memory = Shalou(storage_path=str(tmp_path / "shalou"), spaces=[])
    adapter = type(
        "Adapter",
        (),
        {"_ensure_core": lambda self: memory},
    )()
    monkeypatch.setattr(diegin_integration, "_get_adapter", lambda: adapter)
    try:
        result = memory_write_pattern(
            {
                "id": "pat_existing",
                "canonical_id": "pattern_1_test",
                "source": "攻七",
                "success_context": "verified operation",
                "confidence": 4.8,
                "status": "active",
                "layer": "active",
            }
        )
        unit = memory.get_unit("pat_existing")
        assert result["ok"] is True
        assert unit is not None
        assert unit.uid == "pat_existing"
        assert unit.source == "攻七"
        assert unit.metadata["schema"] == "shalou.pattern.v1"
        assert unit.metadata["writer"] == "W02"
        assert unit.metadata["canonical_id"] == "pattern_1_test"
        assert memory.get_unit("pat_pat_existing") is None
    finally:
        memory.close()


def test_pattern_boundary_rejects_generic_unit(tmp_path):
    memory = Shalou(storage_path=str(tmp_path / "shalou"), spaces=[])
    try:
        with pytest.raises(ValueError, match="pattern_write_boundary"):
            memory.add_unit(
                "general chat consolidation",
                source="raw_chat_consolidated",
                uid="generic-pattern",
                space="pattern",
            )
    finally:
        memory.close()


def test_generic_consolidation_stays_in_source_space(tmp_path):
    memory = Shalou(storage_path=str(tmp_path / "shalou"), spaces=[])
    try:
        for index in range(5):
            memory.add_unit(
                "codex note %d about cache policy" % index,
                source="chat",
                uid="consolidate-%d" % index,
                space="codex",
                metadata={"topic": "cache-policy", "importance": 0.1},
            )
        memory.save()

        result = memory.consolidate(space="codex", dry_run=False)

        assert result["promoted"] == 1
        assert result["target_space"] == "same_as_source"
        assert result["target_spaces"] == ["codex"]
        unit = memory.get_unit(result["detail"][0]["uid"])
        assert unit is not None
        assert unit.space == "codex"
        assert unit.source == "codex_consolidated"
        assert all(
            item.space != "pattern"
            for space in memory._spaces.values()
            for item in space.memory_units
        )
        with pytest.raises(ValueError, match="pattern_write_boundary"):
            memory.consolidate(
                space="codex",
                target_space="pattern",
                dry_run=True,
            )
    finally:
        memory.close()
