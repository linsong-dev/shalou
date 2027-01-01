#!/usr/bin/env python3
"""CLI for reversible migration of legacy state/raw_file rows."""
from __future__ import annotations

import argparse
import json
import pathlib
import sys


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine"))

from shalou.space_migration import migrate_legacy_spaces


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--storage", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--round", type=int)
    args = parser.parse_args()
    result = migrate_legacy_spaces(
        args.storage,
        apply=args.apply,
        round_no=args.round,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
