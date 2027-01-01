"""Prevent tests from deleting the live Shalou runtime root."""
from __future__ import annotations

import ast
from pathlib import Path


def test_tests_never_remove_runtime_shalou_root():
    tests_root = Path(__file__).resolve().parents[1]
    violations = []
    for path in tests_root.rglob("*.py"):
        source = path.read_text(encoding="utf-8-sig")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (
                isinstance(func, ast.Attribute)
                and func.attr == "rmtree"
            ):
                continue
            segment = ast.get_source_segment(source, node) or ""
            if "CODEX_HOME" in segment and "shalou" in segment:
                violations.append(
                    "%s:%d" % (path.relative_to(tests_root), node.lineno)
                )
    assert violations == [], (
        "tests must only remove their own temporary roots: %s"
        % ", ".join(violations)
    )
