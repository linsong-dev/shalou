#!/usr/bin/env python3
# A1_DELIVER_PRE: migration references are explicit inputs; no user documents are embedded.
"""迁移旧版记忆文件到 Shalou · 流动的记忆

迁移源:
  1. palace_data/convos/ — 旧对话记忆
  2. MEMORY.md — 长期记忆文本
  3. memory_v2/ — 旧版 memory_v2 工作区

用法:
    python migrate_mempalace_to_v2.py --mempalace-dir PATH \
        --memory-md PATH --memory-v2-dir PATH [--dry-run]
"""
import os, sys, glob, json, argparse
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "engine")))
from shalou.codex_adapter import CodexMemoryAdapter


def build_data_sources(args):
    """Build explicit, user-supplied migration sources."""
    sources = []
    if args.mempalace_dir:
        sources.append({
            "name": "Palace convos",
            "path": os.path.join(args.mempalace_dir, "palace_data", "convos"),
            "glob": "*.md",
            "space": "codex",
            "source": "migrate_mempalace",
            "tag": ["archive", "mempalace"],
        })
    if args.memory_md:
        sources.append({
            "name": "MEMORY.md",
            "path": args.memory_md,
            "type": "single_file",
            "space": "codex",
            "source": "migrate_memory_md",
            "tag": ["archive", "long_term_memory"],
        })
    if args.memory_v2_dir:
        sources.append({
            "name": "memory_v2 source",
            "path": args.memory_v2_dir,
            "glob": "*.py",
            "space": "codex",
            "source": "migrate_memory_v2_src",
            "tag": ["archive", "memory_v2_source"],
        })
    return sources


def scan_source(source: dict) -> list:
    """扫描单个数据源"""
    records = []
    spath = source["path"]

    if source.get("type") == "single_file":
        if os.path.exists(spath):
            try:
                with open(spath, "r", encoding="utf-8") as f:
                    content = f.read()[:3000]
                key = f"migrated_{os.path.basename(spath).replace('.', '_')}"
                records.append({
                    "key": key,
                    "content": content,
                    "source": source["source"],
                    "space": source["space"],
                    "tags": source["tag"],
                })
                print(f"  [SCAN] {source['name']}: 1 条记录")
            except Exception as e:
                print(f"  [WARN] {source['name']}: 读取失败 {e}")
        else:
            print(f"  [SKIP] {source['name']}: 路径不存在")
        return records

    if not os.path.isdir(spath):
        print(f"  [SKIP] {source['name']}: 路径不存在")
        return records

    file_pattern = source.get("glob", "*")
    files = glob.glob(os.path.join(spath, file_pattern))
    files.sort()

    for fp in files:
        try:
            with open(fp, "r", encoding="utf-8") as f:
                content = f.read()[:2000]
            if not content.strip():
                continue
            name = os.path.basename(fp).replace(".", "_")
            key = f"migrated_{name[:60]}"
            records.append({
                "key": key,
                "content": content,
                "source": source["source"],
                "space": source["space"],
                "tags": source["tag"],
            })
        except Exception as e:
            print(f"  [WARN] 跳过 {fp}: {e}")

    print(f"  [SCAN] {source['name']}: {len(records)} 条记录")
    return records


def main():
    parser = argparse.ArgumentParser(description="迁移旧数据到 Shalou · 流动的记忆")
    parser.add_argument("--dry-run", action="store_true", help="仅预览不写入")
    parser.add_argument("--mempalace-dir", default="", help="旧 MemPalace 根目录")
    parser.add_argument("--memory-md", default="", help="旧 MEMORY.md 路径")
    parser.add_argument("--memory-v2-dir", default="", help="旧 memory_v2 目录")
    args = parser.parse_args()

    all_records = []
    print("=== 扫描数据源 ===\n")
    for source in build_data_sources(args):
        records = scan_source(source)
        all_records.extend(records)

    total = len(all_records)
    print(f"\n=== 共 {total} 条记录待迁移 ===")
    if total == 0:
        print("[INFO] 无数据需要迁移")
        return

    if args.dry_run:
        print("\n[DONE] DRY-RUN 完成，未写入任何数据")
        return

    print("\n=== 执行迁移 ===")
    count = 0
    with CodexMemoryAdapter() as adapter:
        for rec in all_records:
            ok = adapter.archive(rec["key"], rec["content"], source=rec["source"])
            if ok:
                count += 1
            else:
                print(f"  [WARN] 迁移失败: {rec['key'][:40]}")
    
    print(f"\n[DONE] 迁移完成！已写入 {count}/{total} 条记录到 Shalou")
    print(f"[INFO] 存储路径: ~/.codex/shalou/memory.db")

    # Show stats
    stats = CodexMemoryAdapter().stats()
    print(f"[INFO] Shalou 当前状态: {stats}")


if __name__ == "__main__":
    main()
