"""Canonical 11-space contract and Diegin read-scope isolation."""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[2] / "engine"),
)

from shalou import diegin_integration as di
from shalou import flip
from shalou.codex_adapter import CodexMemoryAdapter
from shalou.core import Shalou
from shalou.space_contract import (
    CANONICAL_SPACES,
    COGNITIVE_SPACES,
    LEGACY_SPACES,
    READ_PROFILES,
    resolve_read_spaces,
)


def test_canonical_eleven_space_and_chamber_contract():
    assert len(CANONICAL_SPACES) == 11
    assert set(CANONICAL_SPACES) == {
        "raw_chat",
        "codex",
        "case_prototype",
        "anomaly_vault",
        "rule",
        "pattern",
        "abstract",
        "trade",
        "goal",
        "verification",
        "engine_state",
    }
    assert set(LEGACY_SPACES) == {"state", "raw_file"}
    assert "engine_state" not in COGNITIVE_SPACES
    assert flip.cavity_of("engine_state") == "third"
    assert flip.cavity_of("state") == "ghost"
    assert flip.cavity_of("raw_file") == "ghost"


def test_read_profiles_never_include_legacy_or_engine_state():
    for name, spaces in READ_PROFILES.items():
        assert spaces, name
        assert "state" not in spaces
        assert "raw_file" not in spaces
        assert "engine_state" not in spaces
    with pytest.raises(ValueError, match="shalou_read_scope_forbidden"):
        resolve_read_spaces(["state"])
    with pytest.raises(ValueError, match="shalou_read_purpose_unknown"):
        resolve_read_spaces(purpose="does_not_exist")


def test_read_scope_and_cache_are_isolated_by_diegin_purpose(tmp_path, monkeypatch):
    adapter = CodexMemoryAdapter(storage_path=str(tmp_path / "shalou"))
    core = adapter._ensure_core()
    core.add_unit(
        "scope probe rule evidence",
        source="rule",
        uid="scope-rule",
        space="rule",
    )
    core.add_unit(
        "scope probe codex evidence",
        source="codex",
        uid="scope-codex",
        space="codex",
    )
    core.add_unit(
        "scope probe raw evidence",
        source="user",
        uid="scope-raw",
        space="raw_chat",
    )
    core.save()

    monkeypatch.setattr(di, "_MEMORY_ADAPTER", adapter)
    di._SEARCH_CACHE.clear()
    try:
        pre = di.memory_search("scope probe", max_results=10)
        constancy = di.memory_search(
            "scope probe",
            max_results=10,
            purpose="constancy",
        )
        verification = di.memory_search(
            "scope probe",
            max_results=10,
            purpose="verification",
        )

        assert pre and {item["space"] for item in pre} == {"rule"}
        assert constancy and {item["space"] for item in constancy} == {"codex"}
        assert {item["space"] for item in verification} >= {
            "rule",
            "codex",
            "raw_chat",
        }
        assert di.memory_search(
            "scope probe",
            max_results=10,
            spaces=["rule"],
        )[0]["space"] == "rule"
        with pytest.raises(ValueError, match="shalou_read_scope_forbidden"):
            di.memory_search(
                "scope probe",
                max_results=10,
                spaces=["state"],
            )
        assert di.memory_search(
            "scope probe",
            max_results=10,
            spaces=[],
        ) == []
    finally:
        di._SEARCH_CACHE.clear()
        di._MEMORY_ADAPTER = None
        adapter.close()


def test_legacy_space_writes_and_self_echo_are_forbidden(tmp_path, monkeypatch):
    adapter = CodexMemoryAdapter(storage_path=str(tmp_path / "shalou"))
    core = adapter._ensure_core()
    for legacy in ("state", "raw_file"):
        with pytest.raises(ValueError, match="legacy_space_write_forbidden"):
            core.add_unit(
                "must not enter legacy space",
                source="post_tool",
                uid="legacy-" + legacy,
                space=legacy,
            )

    monkeypatch.setattr(di, "_MEMORY_ADAPTER", adapter)
    di._SEARCH_CACHE.clear()
    try:
        before = core.space_stats()["raw_chat"]
        assert di.save_chat(
            "post_tool: tool=Bash exit=1",
            source="post_tool",
        ) is True
        assert core.space_stats()["raw_chat"] == before

        assert di.save_chat(
            "user provided durable knowledge",
            source="user",
        ) is True
        assert core.space_stats()["raw_chat"] == before + 1
        hits = di.memory_search(
            "durable knowledge",
            max_results=5,
            purpose="verification",
        )
        assert hits
        assert hits[0]["space"] == "raw_chat"
    finally:
        di._SEARCH_CACHE.clear()
        di._MEMORY_ADAPTER = None
        adapter.close()
