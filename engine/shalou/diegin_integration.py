"""shalou.diegin_integration — 迭进引擎桥接（shalou ↔ diegin）

架构角色：
  Shalou 是迭进的语义记忆引擎（权威存储），本模块是 RuleEngine 之外
  给迭进工作流（call_diegin.py / main.py）提供的 Shalou 访问适配层。

数据流：
  pre_check()  → memory_format_context()  → 注入历史语义上下文到裁决
  post_review() → memory_archive()          → 决策归档到 Shalou codex 空间
  main.py       → memory_archive()          → 行为/反馈/复盘归档
  main.py       → memory_search()           → 语义检索（别名 mempalace_search）
  main.py       → get_memory_stats()        → 记忆统计
  main.py       → close_memory()            → 关闭时清理

后端：
  codex_adapter.CodexMemoryAdapter → Shalou 核心实例

不再有 MemPalace。Shalou 是唯一记忆后端。
"""
from __future__ import annotations
import hashlib, json, os, sqlite3
import re as _re
from datetime import datetime
from typing import Any, Dict, List, Optional
from .codex_adapter import CodexMemoryAdapter
from .space_contract import resolve_read_spaces

_MEMORY_ADAPTER: Optional[CodexMemoryAdapter] = None

# P1 写入脱敏（防敏感内容永久沉淀进记忆库）：token/凭证命中即替换为占位符
# 与 checkpush SENSITIVE_PATTERNS 同源；路径类不脱敏（语义检索需要路径上下文）
_SANITIZE_PATTERNS = [
    (r"ghp_[A-Za-z0-9]{20,}", "[REDACTED_GHP]"),
    (r"github_pat_[A-Za-z0-9_]{20,}", "[REDACTED_PAT]"),
    (r"gho_[A-Za-z0-9]{20,}", "[REDACTED_GHO]"),
    (r"ghs_[A-Za-z0-9]{20,}", "[REDACTED_GHS]"),
    (r"ghr_[A-Za-z0-9]{20,}", "[REDACTED_GHR]"),
    # 负向前瞻排除已脱敏占位符：保证脱敏幂等 + 扫描不误报
    # 字符串拼接避免审计自指（源码不出现连续 "x-access-token:" 字面量）
    (r"x-access" + r"-token:(?!\[REDACTED\])[^\s@]+@", r"x-access" + r"-token:[REDACTED]@"),
    (r"sk-[A-Za-z0-9]{20,}", "[REDACTED_SK]"),
    (r"AIza[0-9A-Za-z_-]{20,}", "[REDACTED_AIZA]"),
    (r"(?i)(authorization\s*[:=]\s*)(?:token|bearer)\s+[A-Za-z0-9\-._~+/]{20,}", r"\1[REDACTED]"),
]


def sanitize_text(text: str) -> str:
    """记忆库写入前脱敏（P1 防线）：token/凭证命中即替换为占位符，防止泄露内容落库"""
    if not text:
        return text
    for _p, _r in _SANITIZE_PATTERNS:
        try:
            text = _re.sub(_p, _r, text)
        except Exception:
            pass
    return text


def pattern_unit_uid(pattern: Dict[str, Any]) -> str:
    """Return the canonical Shalou UID without doubling a ``pat_`` id."""
    reference = str(
        pattern.get("id") or pattern.get("canonical_id") or ""
    ).strip()
    if not reference:
        raise ValueError("pattern id required")
    return reference if reference.startswith("pat_") else "pat_" + reference


def memory_write_pattern(pattern: Dict[str, Any]) -> Dict[str, Any]:
    """W02 兼容入口：把已验证的攻七模式写入 pattern 空间。

    真源字段缺失时拒绝写入；旧 ``id`` 作为查找键保留，``canonical_id`` 进入
    metadata 作为新索引。重复写入沿用既有战绩字段，避免计数清零。
    """
    payload = dict(pattern or {})
    required = ("canonical_id", "source", "success_context", "confidence", "status", "layer")
    missing = [key for key in required if payload.get(key) in (None, "")]
    if missing:
        return {"ok": False, "error": "pattern_schema_missing", "missing": missing}
    if payload.get("source") != "攻七":
        return {"ok": False, "error": "pattern_source_invalid"}
    if not str(payload.get("canonical_id") or "").startswith("pattern_"):
        return {"ok": False, "error": "pattern_canonical_id_invalid"}
    if payload.get("status") not in ("active", "archived"):
        return {"ok": False, "error": "pattern_status_invalid"}
    if payload.get("layer") not in ("active", "archived"):
        return {"ok": False, "error": "pattern_layer_invalid"}
    uid = pattern_unit_uid(payload)
    core = _get_adapter()._ensure_core()
    meta = {"schema": "shalou.pattern.v1", "writer": "W02", **payload}
    old = core.get_unit(uid)
    if old is not None and getattr(old, "metadata", None):
        old_meta = dict(old.metadata or {})
        for key in (
            "adopt_count", "veto_count", "offered_count", "delivered_count",
            "verified_use_count", "regression_count", "triggered_count",
        ):
            merged = max(
                int(meta.get(key, 0) or 0),
                int(old_meta.get(key, 0) or 0),
            )
            meta[key] = merged
            payload[key] = merged
    text = json.dumps(payload, ensure_ascii=False)
    unit = core.add_unit(
        text=sanitize_text(text),
        source="攻七",
        uid=uid,
        space=core.SPACE_PATTERN,
        metadata=meta,
        status=payload.get("status"),
    )
    if hasattr(core, "flush"):
        core.flush()
    else:
        core.save()
    return {"ok": True, "uid": unit.uid, "canonical_id": payload.get("canonical_id")}


def memory_write_abstract(abstract: Dict[str, Any]) -> Dict[str, Any]:
    """W03: write a 举一反三 shalou.abstract.v1 document."""
    payload = dict(abstract or {})
    required = (
        "id",
        "source",
        "base_rule_id",
        "generalized_condition",
        "generalized_action",
        "confidence",
        "status",
    )
    missing = [key for key in required if payload.get(key) in (None, "")]
    if missing:
        return {"ok": False, "error": "abstract_schema_missing", "missing": missing}
    if not _re.fullmatch(r"abstract_\d+_[a-f0-9]+", str(payload.get("id") or "")):
        return {"ok": False, "error": "abstract_id_invalid"}
    if payload.get("source") != "举一反三":
        return {"ok": False, "error": "abstract_source_invalid"}
    if payload.get("status") not in (
        "staging", "active", "abandoned", "pending_manual"
    ):
        return {"ok": False, "error": "abstract_status_invalid"}
    uid = str(payload["id"])
    core = _get_adapter()._ensure_core()
    old = core.get_unit(uid)
    if old is not None:
        try:
            old_status = json.loads(old.text).get("status")
        except Exception:
            old_status = getattr(old, "status", "")
        if old_status == "active" and payload.get("status") == "staging":
            return {"ok": False, "error": "abstract_lifecycle_regression"}
        if old_status == "abandoned" and payload.get("status") == "staging":
            return {"ok": False, "error": "abstract_lifecycle_regression"}
    meta = {"schema": "shalou.abstract.v1", "writer": "W03", **payload}
    unit = core.add_unit(
        text=sanitize_text(json.dumps(payload, ensure_ascii=False)),
        source="举一反三",
        uid=uid,
        space=core.SPACE_ABSTRACT,
        metadata=meta,
        status=payload.get("status"),
    )
    if hasattr(core, "flush"):
        core.flush()
    else:
        core.save()
    return {"ok": True, "uid": unit.uid, "id": payload.get("id")}


def memory_write_verification(document: Dict[str, Any]) -> Dict[str, Any]:
    """W10: persist a 去伪存真 shalou.verification.v1 conclusion."""
    payload = dict(document or {})
    required = ("id", "source", "verdict", "created_round")
    missing = [key for key in required if payload.get(key) in (None, "")]
    if missing:
        return {
            "ok": False,
            "error": "verification_schema_missing",
            "missing": missing,
        }
    if not _re.fullmatch(
        r"verification_\d+_[a-f0-9]+", str(payload.get("id") or "")
    ):
        return {"ok": False, "error": "verification_id_invalid"}
    if payload.get("source") != "去伪存真":
        return {"ok": False, "error": "verification_source_invalid"}
    if payload.get("verdict") not in ("true", "false", "pending"):
        return {"ok": False, "error": "verification_verdict_invalid"}
    status = payload.get("status") or (
        "pending" if payload.get("verdict") == "pending" else "resolved"
    )
    if status not in ("pending", "resolved", "compressed"):
        return {"ok": False, "error": "verification_status_invalid"}
    payload["status"] = status
    uid = str(payload["id"])
    core = _get_adapter()._ensure_core()
    meta = {"schema": "shalou.verification.v1", "writer": "W10", **payload}
    unit = core.add_unit(
        text=json.dumps(payload, ensure_ascii=False),
        source="去伪存真",
        uid=uid,
        space=core.SPACE_VERIFICATION,
        metadata=meta,
        status=status,
    )
    if hasattr(core, "flush"):
        core.flush()
    else:
        core.save()
    return {"ok": True, "uid": unit.uid, "id": payload.get("id")}


def memory_write_goal_snapshot(
    goal: Dict[str, Any],
    source: str = "恒常门",
) -> Dict[str, Any]:
    """W05: write a frozen shalou.goal.v1 target snapshot."""
    payload = dict(goal or {})
    required = (
        "goal_id",
        "intent_summary",
        "status",
        "progress",
        "snapshot_frozen",
    )
    missing = [key for key in required if payload.get(key) in (None, "")]
    if missing:
        return {"ok": False, "error": "goal_schema_missing", "missing": missing}
    if not _re.fullmatch(r"goal_[a-f0-9]+", str(payload.get("goal_id") or "")):
        return {"ok": False, "error": "goal_id_invalid"}
    if source not in ("恒常门", "止观门"):
        return {"ok": False, "error": "goal_source_invalid"}
    if payload.get("status") not in (
        "active", "paused", "completed", "abandoned"
    ):
        return {"ok": False, "error": "goal_status_invalid"}
    try:
        progress = float(payload.get("progress"))
    except Exception:
        progress = -1.0
    if not 0.0 <= progress <= 1.0:
        return {"ok": False, "error": "goal_progress_invalid"}
    if payload.get("snapshot_frozen") is not True:
        return {"ok": False, "error": "goal_snapshot_not_frozen"}
    uid = "goal_" + str(payload["goal_id"]).split("_", 1)[1]
    core = _get_adapter()._ensure_core()
    meta = {"schema": "shalou.goal.v1", "writer": "W05", **payload}
    unit = core.add_unit(
        text=json.dumps(payload, ensure_ascii=False),
        source=source,
        uid=uid,
        space=core.SPACE_GOAL,
        metadata=meta,
        status=payload.get("status"),
    )
    if hasattr(core, "flush"):
        core.flush()
    else:
        core.save()
    return {"ok": True, "uid": unit.uid, "goal_id": payload.get("goal_id")}


def memory_write_codex_package(
    package: Dict[str, Any],
    source: str = "恒常门",
) -> Dict[str, Any]:
    """W08: write a shalou.codex.v1 archive/report package."""
    payload = dict(package or {})
    required = ("id", "type", "content", "storage_tier")
    missing = [key for key in required if payload.get(key) in (None, "")]
    if missing:
        return {"ok": False, "error": "codex_schema_missing", "missing": missing}
    if not _re.fullmatch(r"codex_\d+_[a-f0-9]+", str(payload.get("id") or "")):
        return {"ok": False, "error": "codex_id_invalid"}
    if payload.get("storage_tier") not in ("hot", "cold", "archived"):
        return {"ok": False, "error": "codex_storage_tier_invalid"}
    if not isinstance(payload.get("content"), dict):
        return {"ok": False, "error": "codex_content_invalid"}
    uid = str(payload["id"])
    core = _get_adapter()._ensure_core()
    meta = {"schema": "shalou.codex.v1", "writer": "W08", **payload}
    unit = core.add_unit(
        text=sanitize_text(json.dumps(payload, ensure_ascii=False)),
        source=str(source),
        uid=uid,
        space=core.SPACE_CODEX,
        metadata=meta,
        status="active",
    )
    if hasattr(core, "flush"):
        core.flush()
    else:
        core.save()
    return {"ok": True, "uid": unit.uid, "id": payload.get("id")}


def memory_get_unit_document(uid: str) -> Optional[Dict[str, Any]]:
    """Read one Shalou document for W03/W10 chain coordination."""
    core = _get_adapter()._ensure_core()
    unit = core.get_unit(str(uid))
    if unit is None:
        return None
    try:
        document = json.loads(unit.text)
    except Exception:
        document = {"text": unit.text}
    return {
        "uid": unit.uid,
        "space": unit.space,
        "source": unit.source,
        "status": unit.status,
        "document": document,
        "metadata": dict(unit.metadata or {}),
    }


def memory_list_documents(space: str) -> List[Dict[str, Any]]:
    """Return decoded documents from one registered Shalou space."""
    core = _get_adapter()._ensure_core()
    memory_space = core.get_space(str(space))
    if memory_space is None:
        return []
    output = []
    for unit in sorted(memory_space.memory_units, key=lambda item: item.uid):
        try:
            document = json.loads(unit.text)
        except Exception:
            document = {"text": unit.text}
        output.append(
            {
                "uid": unit.uid,
                "space": unit.space,
                "source": unit.source,
                "status": unit.status,
                "document": document,
                "metadata": dict(unit.metadata or {}),
            }
        )
    return output


# [TOKEN 治理 2026-08-28] 注入噪声过滤：strike 原始 JSON、post_tool 命令转储、含转义路径的 JSON 规则体
# 每轮重复命中且为机器 JSON（含完整命令/转义路径），对模型无语义价值却持续占 token；仅过滤注入面，不触碰检索裁决。
_NOISE_MARKERS = (
    '"count"', 'first_seen', 'last_detail',
    'exit \u2295',
    'post_tool: tool=',
    '\\\\users\\\\',
)

# [DGEN 2026-10-08 整改 ⑥ 学人而非记己] 「本例自己的动作」与「外部/他人输入」必须分流：
#   取证：raw_chat 26,973 条中 source='post_tool' 25,786（95.6%）全是本机命令回灌 ⇒ 检索命中即
#   自我回声（connect_backup 11 条命中全部是本会话自己的 Bash 命令），把先验知识挤出注入位。
#   口径：这些 source 属于状态层/文件日志，不再写入任何 Shalou 核心空间；
#   只有 source='user'（人说的话）才写入规范的 raw_chat。
_SELF_ECHO_SOURCES = ("post_tool", "chat_post_tool", "self_command", "hook_post_tool", "tool", "assistant")

def _is_noise_unit(text):
    if not text:
        return True
    return any(_m in text for _m in _NOISE_MARKERS)

def _clean_mem_text(text, limit=150):
    """联想/检索注入文本清洗：去噪声、去 [联想] 前缀、JSON 规则体提取可读 name、折叠空白、限长；垃圾返回空串。"""
    t = (text or "").strip()
    if not t or _is_noise_unit(t):
        return ""
    parts = [p.strip() for p in t.split(" ⊕ ")]
    cleaned = []
    for p in parts:
        if p.startswith("[联想] "):
            p = p[len("[联想] "):].strip()
        if p.startswith("{"):
            _nm = ""
            _sc = ""
            try:
                _o = json.loads(p)
                if isinstance(_o, dict):
                    _nm = str(_o.get("name", "") or "").strip()
                    _sc = str(_o.get("scene", "") or "").strip()
            except Exception:
                # 截断 JSON（core.associate 取 text[:120]）无法整体解析 → 正则提取可读字段
                _m1 = _re.search(r'"name"\s*:\s*"([^"]*)"', p)
                _m2 = _re.search(r'"scene"\s*:\s*"([^"]*)"', p)
                if _m1:
                    _nm = _m1.group(1).strip()
                if _m2:
                    _sc = _m2.group(1).strip()
            if _nm:
                p = _nm + ("（" + _sc[:40] + "）" if _sc else "")
        p = p.replace("\r", " ").replace("\n", " ")
        p = _re.sub(r"\s+", " ", p).strip()
        if p:
            cleaned.append(p)
    t = " ⊕ ".join(cleaned)
    if len(t) > limit:
        t = t[:limit] + "…"
    return t

def _get_adapter() -> CodexMemoryAdapter:
    """获取/初始化 Shalou 适配器（单例懒加载）"""
    global _MEMORY_ADAPTER
    if _MEMORY_ADAPTER is None:
        _MEMORY_ADAPTER = CodexMemoryAdapter()
    return _MEMORY_ADAPTER

# v3.6: 检索缓存（同进程内同 query 不重复计算）+ 超时熔断
import threading as _thr
_SEARCH_CACHE = {}
_SEARCH_TIMEOUT = 2.5


def _record_read_failure(exc: BaseException, operation: str) -> None:
    """在迭进侧 local 记录 [SHALOU-READ-FAIL]；不写 stdout/stderr。"""
    try:
        codex_home = os.path.abspath(
            os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"))
        local_dir = os.path.join(codex_home, "diegin", "var", "local")
        os.makedirs(local_dir, exist_ok=True)
        round_id = None
        try:
            with open(os.path.join(
                    codex_home, "diegin", "var", "state", "self_mirror.json"),
                    "r", encoding="utf-8-sig") as fh:
                round_id = (json.load(fh) or {}).get("round")
        except Exception:
            pass
        rec = {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "round_id": round_id,
            "code": "SHALOU-READ-FAIL",
            "operation": str(operation),
            "error_type": type(exc).__name__,
            "detail": str(exc)[:300],
        }
        with open(os.path.join(local_dir, "shalou_read_fail.jsonl"),
                  "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _search_with_timeout(
    query: str,
    max_results: int,
    spaces=None,
) -> List[Dict]:
    """带超时熔断的 Shalou 检索；缓存键必须包含空间范围和结果数。"""
    if not query:
        return []
    target_spaces = resolve_read_spaces(spaces)
    cache_key = (str(query), int(max_results), target_spaces)
    if cache_key in _SEARCH_CACHE:
        return _SEARCH_CACHE[cache_key]
    result_box = []
    error_box = []
    def _do():
        try:
            result_box.append(
                _get_adapter().search(
                    query,
                    top_k=max_results,
                    spaces=list(target_spaces),
                )
            )
        except Exception as exc:
            error_box.append(exc)
    t = _thr.Thread(target=_do, daemon=True)
    t.start()
    t.join(_SEARCH_TIMEOUT)
    if t.is_alive():
        raise TimeoutError("Shalou search deadline exceeded")
    if error_box:
        raise error_box[0]
    r = result_box[0] if result_box else []
    _SEARCH_CACHE[cache_key] = r
    return r

def memory_search(
    query: str,
    max_results: int = 5,
    spaces=None,
    purpose: Optional[str] = None,
) -> List[Dict]:
    """按显式空间或迭进角色读档搜索，禁止无目的的宽搜。"""
    try:
        target_spaces = resolve_read_spaces(spaces=spaces, purpose=purpose)
        return _search_with_timeout(
            query,
            max_results,
            spaces=target_spaces,
        )
    except Exception as exc:
        _record_read_failure(exc, "memory_search")
        raise

# [TOKEN 治理 2026-08-31] 写侧降噪：JSON 全文/长命令转储不落 Shalou（语义检索只需可读摘要）
_ARCHIVE_DECISION_LIMIT = 240
_ARCHIVE_CONTEXT_LIMIT = 120
_ARCHIVE_TOTAL_LIMIT = 420

def _archive_summary(decision: str) -> str:
    """把归档 decision 压缩为可读摘要：JSON 提取核心字段，命令折叠空白，超限截断。"""
    d = (decision or "").strip()
    if not d:
        return ""
    if d.startswith("{") or d.startswith("["):
        try:
            obj = json.loads(d)
            if isinstance(obj, dict):
                picks = []
                for key in ("action", "status", "summary", "intent_summary", "completion_criteria",
                            "reason", "result", "report", "decision", "task_id", "task_type"):
                    v = obj.get(key)
                    if v is None:
                        continue
                    if isinstance(v, (dict, list)):
                        v = json.dumps(v, ensure_ascii=False)[:60]
                    picks.append(f"{key}={str(v)[:60]}")
                if picks:
                    d = " | ".join(picks)
            elif isinstance(obj, list):
                d = f"list({len(obj)} items)"
        except Exception:
            pass
    d = d.replace("\r", " ").replace("\n", " ")
    d = _re.sub(r"\s+", " ", d).strip()
    if len(d) > _ARCHIVE_DECISION_LIMIT:
        d = d[:_ARCHIVE_DECISION_LIMIT - 1] + "…"
    return d

def memory_archive(rule_id: str, decision: str, context: Dict = None) -> bool:
    """归档决策记录到 Shalou（对外别名: dgen_archive，兼容旧调用方）。
    [TOKEN 治理 2026-08-31] 写侧降噪：不落 JSON 全文/命令转储，只落可读摘要。"""
    try:
        content = f"[{rule_id}] {_archive_summary(decision)}"
        if context:
            try:
                ctx_str = json.dumps(context, ensure_ascii=False)
                if len(ctx_str) > _ARCHIVE_CONTEXT_LIMIT:
                    ctx_str = ctx_str[:_ARCHIVE_CONTEXT_LIMIT] + "…"
                content += f" | ctx: {ctx_str}"
            except Exception:
                pass
        if len(content) > _ARCHIVE_TOTAL_LIMIT:
            content = content[:_ARCHIVE_TOTAL_LIMIT] + "…"
        return _get_adapter().archive(rule_id, content)
    except Exception: return False

def memory_format_context(
    query: str = "",
    top_k: int = 3,
    spaces=None,
    purpose: Optional[str] = None,
) -> str:
    """格式化记忆上下文，用于注入到 pre_check() 裁决结果
    [TOKEN 治理 2026-08-28] 注入前过滤噪声单元（strike JSON / post_tool 转储 / 转义路径）。"""
    try:
        a = _get_adapter()
        target_spaces = resolve_read_spaces(spaces=spaces, purpose=purpose)
        r = (
            _search_with_timeout(query, top_k, spaces=target_spaces)
            if query
            else []
        )
        r = [x for x in r if not _is_noise_unit(str(x.get("text", "")))]
        return a.format_context(r)
    except Exception as exc:
        _record_read_failure(exc, "memory_format_context")
        raise

def memory_decay(round_no=None) -> Dict:
    """记忆代谢：按轮次龄衰减 + 自动休眠，供维护任务调用。

    返回统计 {decayed, dormant, skipped, unstamped, mode}；失败返回空字典（不阻断维护任务）。
    round_no 未给出时由 core 从轮次锚解析；仍不可得则 fail-safe 不衰减，绝不回退墙钟。
    """
    try:
        return _get_adapter()._ensure_core().decay_and_dormancy(round_no=round_no)
    except Exception:
        return {}

def get_memory_stats() -> Dict[str, int]:
    """获取各空间统计"""
    try: return _get_adapter().stats()
    except Exception: return {}

def memory_set_mood(val: float, source: str = "") -> float:
    """注入情绪标量（自照镜 courage → Shalou mood），驱动检索空间权重调制。
    失败静默（不阻断主链路）。"""
    try:
        return _get_adapter().set_mood(val, source)
    except Exception:
        return 0.0

def memory_get_mood() -> Dict[str, float]:
    try:
        return _get_adapter().get_mood()
    except Exception:
        return {"mood": 0.0, "source": ""}

def memory_associate(query: str, top_k: int = 3) -> List[Dict]:
    """跨空间联想候选（供预策/恒常门参考；检索失败静默返回空）。
    [TOKEN 治理 2026-08-28] 注入前剔除 strike JSON/命令转储噪声、清洗并去重，返回纯文本。"""
    try:
        out = []
        for a in _get_adapter().associate(query, top_k=top_k * 4):
            t = _clean_mem_text(str(a.get("text", "")))
            if t and t not in out:
                out.append(t)
            if len(out) >= top_k:
                break
        return [{"text": t, "space": "associate"} for t in out]
    except Exception:
        return []

def save_chat(text: str, source: str = "user", metadata: dict = None) -> bool:
    """保存对话内容到 Shalou raw_chat 空间（单写）。
    [PERF-C 2026-08-20] 去掉 codex 空间双写——retrieve 默认遍历全空间检索，
    raw_chat 已被覆盖，双写纯冗余（每工具调用省 1 条写入）。"""
    try:
        text = sanitize_text(text)  # P1 写入脱敏：token/凭证不落库
        adapter = _get_adapter()
        core = adapter._ensure_core()
        _src = str(source or "").strip().lower()
        _is_self = _src in _SELF_ECHO_SOURCES
        if _is_self:
            # Operation/tool echoes belong to the rebuildable state layer,
            # never to the eleven-space semantic core.
            return True
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        uid = f"chat_{ts}_{hash(text) % 10000:04d}"
        _meta = {"source": source, "saved_at": datetime.now().isoformat(), **(metadata or {})}
        core.add_unit(
            text=text[:2000],
            source=source,
            uid=uid,
            space=core.SPACE_RAW_CHAT,
            metadata=_meta
        )
        core.save()
        return True
    except Exception:
        return False

def close_memory():

    """关闭 Shalou 连接"""
    global _MEMORY_ADAPTER
    if _MEMORY_ADAPTER: _MEMORY_ADAPTER.close(); _MEMORY_ADAPTER = None


CASE_PROTOTYPE_SOURCE = "叙事类比通道"
CASE_PROTOTYPE_SCHEMA = "shalou.case_prototype.v1"
CASE_PROTOTYPE_SCHEMA_VERSION = "1.0"
CASE_PROTOTYPE_TTL_ROUNDS = 50
CASE_PROTOTYPE_PROMOTION_THRESHOLD = 3
CASE_PROTOTYPE_STATUSES = (
    "pending", "ready_to_convert", "converting", "expired",
)
_CASE_ID_RE = _re.compile(r"^case_\d+_[a-f0-9]+$")


def _nonnegative_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _round_int(value) -> int:
    try:
        result = int(value)
        return result if result >= 0 else 0
    except (TypeError, ValueError):
        return 0


def _case_metadata(value) -> Dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value:
        try:
            decoded = json.loads(value)
            return dict(decoded) if isinstance(decoded, dict) else {}
        except Exception:
            return {}
    return {}


def _case_document(value) -> Optional[Dict[str, Any]]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.lstrip().startswith("{"):
        try:
            decoded = json.loads(value)
            return dict(decoded) if isinstance(decoded, dict) else None
        except Exception:
            return None
    return None


def _case_id_token(uid: str) -> str:
    text = str(uid or "").lower()
    if _re.fullmatch(r"[a-f0-9]+", text):
        return text
    return hashlib.sha256(str(uid or "").encode("utf-8")).hexdigest()[:16]


def case_prototype_schema_issues(document) -> List[str]:
    """返回 case_prototype v1 契约问题；空列表表示正文 Schema 合法。"""
    if not isinstance(document, dict):
        return ["document_not_object"]
    issues = []
    for key in ("id", "source", "narrative_summary", "status", "ttl_rounds"):
        if document.get(key) in (None, ""):
            issues.append("missing:%s" % key)
    case_id = document.get("id")
    if case_id not in (None, "") and (
            not isinstance(case_id, str) or not _CASE_ID_RE.fullmatch(case_id)):
        issues.append("id_invalid")
    if document.get("source") not in (None, "") and (
            document.get("source") != CASE_PROTOTYPE_SOURCE):
        issues.append("source_invalid")
    if document.get("status") not in (None, "") and (
            document.get("status") not in CASE_PROTOTYPE_STATUSES):
        issues.append("status_invalid")
    if document.get("ttl_rounds") not in (None, "") and not (
            _nonnegative_int(document.get("ttl_rounds"))
            and document.get("ttl_rounds") > 0):
        issues.append("ttl_rounds_invalid")
    for key in (
        "hit_count", "success_count", "failure_count", "consecutive_success",
    ):
        if key in document and not _nonnegative_int(document.get(key)):
            issues.append("%s_invalid" % key)
    if all(_nonnegative_int(document.get(key)) for key in (
            "hit_count", "success_count", "failure_count")):
        if document["hit_count"] != (
                document["success_count"] + document["failure_count"]):
            issues.append("count_sum_mismatch")
    if "metadata" in document and not isinstance(document.get("metadata"), dict):
        issues.append("metadata_not_object")
    created = document.get("created_round")
    expire = document.get("expire_round")
    if created not in (None, ""):
        try:
            int(created)
        except (TypeError, ValueError):
            issues.append("created_round_invalid")
    if expire not in (None, ""):
        try:
            int(expire)
        except (TypeError, ValueError):
            issues.append("expire_round_invalid")
    if created not in (None, "") and expire not in (None, "") and all(
            _nonnegative_int(document.get(key)) for key in ("ttl_rounds",)):
        try:
            if int(expire) != int(created) + int(document["ttl_rounds"]):
                issues.append("expire_round_mismatch")
        except (TypeError, ValueError):
            pass
    nested = document.get("metadata")
    if isinstance(nested, dict) and nested.get("schema_version") not in (
            None, "", CASE_PROTOTYPE_SCHEMA_VERSION):
        issues.append("metadata.schema_version_invalid")
    return issues


def _build_case_document(uid: str, text: str, outer_metadata,
                         outer_status: str, round_hint=None,
                         legacy: bool = False) -> Dict[str, Any]:
    metadata = _case_metadata(outer_metadata)
    parsed = _case_document(text)
    valid_existing = parsed is not None and not case_prototype_schema_issues(parsed)
    source_doc = parsed if valid_existing else {}
    nested = _case_metadata(source_doc.get("metadata"))
    nested["schema_version"] = CASE_PROTOTYPE_SCHEMA_VERSION
    if legacy:
        nested["legacy_outer_status"] = str(outer_status or "")
        nested["legacy_text_sha256"] = hashlib.sha256(
            str(text or "").encode("utf-8")).hexdigest()
        nested["legacy_text"] = str(text or "")
    created_round = _round_int(
        source_doc.get("created_round")
        or metadata.get("created_round")
        or metadata.get("round")
        or round_hint
    )
    ttl_rounds = _round_int(
        source_doc.get("ttl_rounds")
        or metadata.get("ttl_rounds")
        or CASE_PROTOTYPE_TTL_ROUNDS
    ) or CASE_PROTOTYPE_TTL_ROUNDS
    hit_count = _round_int(
        source_doc.get("hit_count")
        if "hit_count" in source_doc
        else metadata.get("hit_count")
    )
    success_count = _round_int(
        source_doc.get("success_count")
        if "success_count" in source_doc
        else metadata.get("total_success", metadata.get("success_count"))
    )
    failure_count = _round_int(
        source_doc.get("failure_count")
        if "failure_count" in source_doc
        else metadata.get("total_fail", metadata.get("failure_count"))
    )
    if "hit_count" not in source_doc and "hit_count" not in metadata:
        hit_count = success_count + failure_count
    consecutive = _round_int(
        source_doc.get(
            "consecutive_success", metadata.get("consecutive_success"))
    )
    existing_status = source_doc.get("status")
    if existing_status in CASE_PROTOTYPE_STATUSES:
        status = existing_status
    elif consecutive >= CASE_PROTOTYPE_PROMOTION_THRESHOLD:
        status = "ready_to_convert"
    else:
        status = "pending"
    if status == "ready_to_convert":
        nested["conversion_target"] = "abstract"
    narrative = (
        source_doc.get("narrative_summary")
        if valid_existing else None
    ) or str(text or "")
    document = {
        "id": source_doc.get("id") or "case_%d_%s" % (
            created_round, _case_id_token(uid)),
        "source": CASE_PROTOTYPE_SOURCE,
        "narrative_summary": str(narrative)[:2000],
        "similarity_threshold": source_doc.get(
            "similarity_threshold", metadata.get("similarity_threshold", 0.7)),
        "hit_count": hit_count,
        "success_count": success_count,
        "failure_count": failure_count,
        "consecutive_success": consecutive,
        "last_hit_round": str(
            source_doc.get("last_hit_round")
            or metadata.get("last_hit_round")
            or ""
        ),
        "created_round": str(created_round),
        "expire_round": str(
            _round_int(source_doc.get("expire_round"))
            or (created_round + ttl_rounds)
        ),
        "ttl_rounds": ttl_rounds,
        "status": status,
        "environment_signature": source_doc.get(
            "environment_signature", metadata.get("environment_signature")),
        "metadata": nested,
    }
    return document


def _outer_case_metadata(original, document: Dict[str, Any],
                         source: str) -> Dict[str, Any]:
    metadata = _case_metadata(original)
    metadata.update({
        "schema_version": CASE_PROTOTYPE_SCHEMA_VERSION,
        "case_prototype_schema": CASE_PROTOTYPE_SCHEMA,
        "case_status": document["status"],
        "consecutive_success": int(document["consecutive_success"]),
        "total_success": int(document["success_count"]),
        "total_fail": int(document["failure_count"]),
        "hit_count": int(document["hit_count"]),
    })
    if str(source or "").strip():
        metadata.setdefault("source", str(source)[:40])
    if document["status"] == "ready_to_convert":
        metadata["conversion_target"] = "abstract"
    elif document["status"] == "pending":
        metadata.pop("conversion_target", None)
    if not metadata.get("created_at"):
        metadata["created_at"] = datetime.now().isoformat()
    return metadata


def case_uid(text: str) -> str:
    """case_prototype 稳定 uid：与 core.add_unit 默认 uid 同源（sha256(text)[:16]），保证幂等。"""
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:16]


def write_case_prototype(text, source="case_prototype", metadata=None, uid_seed=None) -> str:
    """写入 case_prototype v1 JSON 正文；同 uid 重复登记保留既有战绩与外层状态。"""
    try:
        text = sanitize_text(str(text)[:2000])
        if not text:
            return ""
        core = _get_adapter()._ensure_core()
        uid = case_uid(str(uid_seed or text))
        old = core.get_unit(uid)
        if old is None and hasattr(core, "_db_prev_unit"):
            old = core._db_prev_unit(uid)
        old_metadata = dict(getattr(old, "metadata", None) or {})
        old_status = str(getattr(old, "status", "") or "active")
        supplied = dict(metadata or {})
        combined = dict(old_metadata)
        combined.update(supplied)
        document = _build_case_document(
            uid, text, combined, old_status,
            round_hint=supplied.get("round"),
            legacy=False,
        )
        outer_meta = _outer_case_metadata(
            combined, document, str(source or "case_prototype"))
        round_id = _round_int(document.get("created_round"))
        unit = core.add_unit(
            text=json.dumps(document, ensure_ascii=False, allow_nan=False),
            source=str(source or "case_prototype")[:40],
            uid=uid,
            space=core.SPACE_CASE_PROTOTYPE,
            metadata=outer_meta,
            round=round_id or None,
        )
        core.save()
        return unit.uid
    except Exception:
        return ""


def record_case_outcome(uid, ok=True, note="", round_id=None) -> dict:
    """累计 case_prototype 战绩，并同步正文 JSON、外层 metadata 与晋级状态。"""
    try:
        core = _get_adapter()._ensure_core()
        unit = core.get_unit(uid)
        if unit is None:
            return {"found": False, "uid": uid}
        outer = dict(unit.metadata or {})
        document = _case_document(unit.text)
        if document is None:
            hit_count = int(
                outer.get("hit_count")
                or int(outer.get("total_success", 0) or 0)
                + int(outer.get("total_fail", 0) or 0)
            )
            success_count = int(outer.get("total_success", 0) or 0)
            failure_count = int(outer.get("total_fail", 0) or 0)
            consecutive = int(outer.get("consecutive_success", 0) or 0)
        else:
            hit_count = int(document.get("hit_count", 0) or 0)
            success_count = int(document.get("success_count", 0) or 0)
            failure_count = int(document.get("failure_count", 0) or 0)
            consecutive = int(document.get("consecutive_success", 0) or 0)
        hit_count += 1
        if ok:
            success_count += 1
            consecutive += 1
        else:
            failure_count += 1
            consecutive = 0
        current_round = _round_int(round_id)
        if not current_round:
            try:
                from .core import _resolve_round
                current_round = _round_int(
                    _resolve_round(getattr(core, "_storage_path", "")))
            except Exception:
                current_round = 0
        promotable = consecutive >= CASE_PROTOTYPE_PROMOTION_THRESHOLD
        if document is not None:
            old_status = document.get("status")
            if old_status in ("converting", "expired"):
                new_status = old_status
            else:
                new_status = "ready_to_convert" if promotable else "pending"
            document.update({
                "hit_count": hit_count,
                "success_count": success_count,
                "failure_count": failure_count,
                "consecutive_success": consecutive,
                "status": new_status,
            })
            if current_round:
                document["last_hit_round"] = str(current_round)
            nested = _case_metadata(document.get("metadata"))
            nested["schema_version"] = CASE_PROTOTYPE_SCHEMA_VERSION
            if new_status == "ready_to_convert":
                nested["conversion_target"] = "abstract"
            elif new_status == "pending":
                nested.pop("conversion_target", None)
            document["metadata"] = nested
            text = json.dumps(document, ensure_ascii=False, allow_nan=False)
        else:
            new_status = outer.get("case_status", "pending")
            text = unit.text
        outer.update({
            "schema_version": CASE_PROTOTYPE_SCHEMA_VERSION,
            "case_prototype_schema": CASE_PROTOTYPE_SCHEMA,
            "case_status": new_status,
            "hit_count": hit_count,
            "consecutive_success": consecutive,
            "total_success": success_count,
            "total_fail": failure_count,
            "last_outcome_at": datetime.now().isoformat(),
        })
        if current_round:
            outer["last_hit_round"] = current_round
        if promotable:
            outer["conversion_target"] = "abstract"
        elif new_status == "pending":
            outer.pop("conversion_target", None)
        if note:
            outer["last_note"] = str(note)[:120]
        unit_round = current_round
        if document is not None and not unit_round:
            unit_round = _round_int(document.get("created_round"))
        core.add_unit(
            text=text,
            source=str(unit.source or "case_prototype")[:40],
            uid=uid,
            space=unit.space,
            path=getattr(unit, "path", "") or "",
            metadata=outer,
            round=unit_round or None,
        )
        core.save()
        return {
            "found": True,
            "uid": uid,
            "ok": bool(ok),
            "hit_count": hit_count,
            "consecutive_success": consecutive,
            "total_success": success_count,
            "total_fail": failure_count,
            "promotable": promotable,
            "status": new_status,
        }
    except Exception:
        return {"found": False, "uid": uid, "error": True}


def _case_db_path(storage_path: str = "") -> str:
    path = storage_path or (
        _get_adapter()._storage_path if _MEMORY_ADAPTER is not None
        else os.path.join(os.environ.get(
            "CODEX_HOME", os.path.expanduser("~/.codex")), "shalou")
    )
    if os.path.isdir(path):
        return os.path.join(path, "memory.db")
    return path


def _case_sqlite_ro_uri(db_path: str) -> str:
    path = os.path.abspath(db_path).replace("\\", "/")
    if not path.startswith("/"):
        path = "/" + path
    return "file:" + path + "?mode=ro"


def migrate_case_prototypes(storage_path="", apply=False,
                            batch_size=100) -> Dict[str, Any]:
    """将旧纯文本 case_prototype 迁移为 v1 JSON；默认只读 dry-run。"""
    db_path = _case_db_path(storage_path)
    if not os.path.isfile(db_path):
        return {
            "ok": False, "error": "memory.db_not_found", "db_path": db_path,
            "scanned": 0, "changed": 0, "applied": False, "items": [],
        }
    con = sqlite3.connect(
        _case_sqlite_ro_uri(db_path), uri=True, timeout=10.0)
    try:
        con.execute("PRAGMA query_only=ON")
        rows = con.execute(
            "SELECT rowid, uid, source, text, metadata, status "
            "FROM memory_units WHERE space='case_prototype' ORDER BY rowid"
        ).fetchall()
    finally:
        con.close()

    items = []
    for rowid, uid, source, text, metadata, outer_status in rows:
        parsed = _case_document(text)
        if parsed is not None and not case_prototype_schema_issues(parsed):
            items.append({
                "rowid": rowid,
                "uid": uid,
                "outer_status": outer_status,
                "status": parsed.get("status"),
                "action": "unchanged",
            })
            continue
        document = _build_case_document(
            uid, str(text or ""), metadata, outer_status, legacy=True)
        outer = _outer_case_metadata(metadata, document, source)
        outer["legacy_outer_status"] = str(outer_status or "")
        outer["legacy_text_sha256"] = hashlib.sha256(
            str(text or "").encode("utf-8")).hexdigest()
        new_text = json.dumps(document, ensure_ascii=False, allow_nan=False)
        new_metadata = json.dumps(outer, ensure_ascii=False, allow_nan=False)
        item = {
            "rowid": rowid,
            "uid": uid,
            "outer_status": outer_status,
            "status": document["status"],
            "action": "migrate",
            "document": document,
        }
        item["_new_text"] = new_text
        item["_new_metadata"] = new_metadata
        item["_old_text"] = text
        item["_old_metadata"] = metadata
        items.append(item)

    changes = [item for item in items if item["action"] == "migrate"]
    result = {
        "ok": True,
        "db_path": db_path,
        "scanned": len(items),
        "changed": len(changes),
        "applied": bool(apply),
        "applied_count": 0,
        "items": items,
    }
    if not apply or not changes:
        return result

    writer = sqlite3.connect(db_path, timeout=10.0, isolation_level=None)
    try:
        writer.execute("PRAGMA busy_timeout=10000")
        size = max(1, int(batch_size))
        for start in range(0, len(changes), size):
            batch = changes[start:start + size]
            writer.execute("BEGIN IMMEDIATE")
            try:
                for item in batch:
                    cursor = writer.execute(
                        "UPDATE memory_units SET text=?, metadata=? "
                        "WHERE rowid=? AND space='case_prototype' "
                        "AND text=? AND metadata=? AND status=?",
                        (
                            item["_new_text"],
                            item["_new_metadata"],
                            item["rowid"],
                            item["_old_text"],
                            item["_old_metadata"],
                            item["outer_status"],
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise sqlite3.IntegrityError(
                            "case_prototype CAS failed uid=%s rowid=%s"
                            % (item["uid"], item["rowid"]))
                writer.commit()
            except Exception:
                writer.rollback()
                raise
            result["applied_count"] += len(batch)
    finally:
        writer.close()
    return result
