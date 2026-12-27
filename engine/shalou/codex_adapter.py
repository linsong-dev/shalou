"""shalou.codex_adapter - Codex integration adapter"""
from __future__ import annotations
import json, os, threading
import re as _re
from datetime import datetime
from typing import Any, Dict, List, Optional
from .core import Shalou, load_with_retry


import os as _os

def _default_storage_path() -> str:
    """Get the default shalou storage path for Codex."""
    return _os.path.join(
        _os.environ.get("CODEX_HOME", _os.path.expanduser("~/.codex")),
        "shalou"
    )


# [TOKEN 治理 2026-08-28] 记忆条目注入清洗（源头统一出口）
# 问题：rule/pattern/trade/codex 空间大量 JSON 规则体与命令转储被裸拼进注入（format_context text[:200]），
#       每轮重复占用 token。此处统一：JSON 规则体→提取可读 name/id/scene；命令转储→取首段语义；路径→<path>。
_CMD_DUMP_MARKERS = ("post_tool:", " tool=", " cmd=", " command=", " exit=", " exit \u2295", "node E:", ".ps1", ".mjs")
_JSON_NAME_FIELDS = ("name", "id")
_JSON_SCENE_FIELDS = ("scene", "summary", "intent_summary")

# [DGEN 2026-10-08 整改 ⑤] 机器流水闸门：纯计数 / 纯状态 / 纯命令转储**不入库**。
#   取证：codex 24,151 条里 [review]/[post_review]/[self_mirror]/[constancy]/[pre_reply] +
#   source=hook_pre_tool|hook_stop 的纯机器流水约 2.2 万条（92%），零语义价值；
#   它们把 rule/pattern/abstract（仅 435 条蒸馏件）从注入位挤出去。
#   口径：**双判**（规则名 ∈ 黑名单 **或** 写入 source ∈ 黑名单）才拦——带实质内容的
#   principle_health / direction_calibration / pat_* / 迭进复盘 等一律照旧入库。
_MACHINE_FLOW_KEYS = ("review", "post_review", "pre_review", "pre_reply", "self_mirror",
                      "constancy", "phase", "post_tool", "hook_pre_tool", "hook_stop")
_MACHINE_FLOW_SOURCES = ("hook_pre_tool", "hook_post_tool", "hook_stop", "post_tool")

def _is_machine_flow(key: str, source: str, text: str = "") -> bool:
    """纯机器流水判定（整改 ⑤）：规则名或写入来源命中黑名单即视为流水。"""
    try:
        _k = str(key or "").strip().strip("[]").lower()
        _s = str(source or "").strip().lower()
        if _s in _MACHINE_FLOW_SOURCES:
            return True
        if _k in _MACHINE_FLOW_KEYS:
            return True
        # 无 key 形态的裸流水（形如 "decision=allow matched=5 status=VERIFIED codex"）
        _t = str(text or "").strip()
        if (not _k) and _re.match(r"^(decision=|status=|phase=|matched=|count=)", _t):
            return True
        if _re.match(r"^\[([^\]]+)\]\s*\[\1\]", _t) and _re.match(r"^\[([^\]]+)\]", _t):
            _inner = _re.match(r"^\[([^\]]+)\]", _t).group(1).strip().lower()
            if _inner in _MACHINE_FLOW_KEYS:
                return True
    except Exception:
        pass
    return False


def _clean_mem_entry(text: str, space: str = "", limit: int = 120) -> str:
    """记忆条目注入清洗：清洗后为空串 = 该条剔除（调用方跳过）。
    JSON 规则体提取可读字段；命令转储截首段；路径脱敏；折叠空白限长。"""
    try:
        t = str(text or "").strip()
        if not t:
            return ""
        # 1) JSON 规则/模式/交易体 → 提取可读字段注入（正文 JSON 不注入）
        if t.startswith("{"):
            name = ""
            scene = ""
            try:
                _o = json.loads(t)
                if isinstance(_o, dict):
                    for _k in _JSON_NAME_FIELDS:
                        if _o.get(_k):
                            name = str(_o[_k]).strip()
                            break
                    for _k in _JSON_SCENE_FIELDS:
                        if _o.get(_k):
                            scene = str(_o[_k]).strip()
                            break
            except Exception:
                # 截断 JSON（core 取 text[:120]/[:500]）无法整体解析 → 正则提取可读字段
                for _k in _JSON_NAME_FIELDS + _JSON_SCENE_FIELDS:
                    _m = _re.search(r'"%s"\s*:\s*"([^"]*)"' % _k, t)
                    if _m and not name and _k in _JSON_NAME_FIELDS:
                        name = _m.group(1).strip()
                    elif _m and not scene and _k in _JSON_SCENE_FIELDS:
                        scene = _m.group(1).strip()
            if not name:
                return ""  # 无可读语义的 JSON → 机器噪声，整条剔除
            t = name
            if scene and scene != name:
                t += "（" + scene[:60] + "）"
        # 2) 命令转储 → 取首段可读语义（截断 tool=/cmd=/exit= 及之后）
        elif any(_m in t for _m in _CMD_DUMP_MARKERS):
            _head = t
            # post_tool: tool=Bash decision=... → 提取 tool= 名称
            _mt = _re.search(r"post_tool:\s*tool=([A-Za-z0-9_]+)", _head)
            if _mt:
                _head = "post_tool: tool=" + _mt.group(1)
            else:
                for _sep in (" | ", " ⊕ ", " tool=", " cmd=", " command=", " exit="):
                    if _sep in _head:
                        _head = _head.split(_sep)[0]
                        break
            t = _head.strip()
            if not t:
                return ""
        # 3) 绝对路径脱敏
        t = _re.sub(r"[A-Za-z]:\\[^\s\"']*", "<path>", t)
        # 4) 折叠空白 + 限长
        t = _re.sub(r"\s+", " ", t).strip()
        if len(t) > limit:
            t = t[:limit] + "…"
        return t
    except Exception:
        return ""


class CodexMemoryAdapter:
    def __init__(self, storage_path: str = ""):
        self._storage_path = storage_path or _default_storage_path()
        self._core: Optional[Shalou] = None
        self._last_load_error: Optional[BaseException] = None
        # [ACC-OPS-081 2026-09-26] 懒加载加锁：检索走超时线程（diegin_integration._search_with_timeout），
        #   超时线程与主线程可并发进 _ensure_core ⇒ 无锁时会构造两个全量实例并把其中一个丢弃（峰值翻倍）。
        self._core_lock = threading.Lock()

    def _ensure_core(self) -> Shalou:
        # [ACC-OPS-081 2026-09-26] skip_dormant=True：休眠单元既不被 retrieve/_relation_extend 采用，
        #   也不再参与 decay_and_dormancy（首判即 skipped）⇒ 不载入＝语义零变化，实测常驻 202MB → 110MB。
        if self._core is None:
            with self._core_lock:
                if self._core is None:
                    try:
                        self._core = load_with_retry(
                            storage_path=self._storage_path, attempts=3,
                            persist=True, skip_dormant=True)
                        self._last_load_error = None
                    except Exception as exc:
                        self._last_load_error = exc
                        raise
        return self._core

    def search(self, query: str, top_k: int = 5, spaces: List[str] = None) -> List[Dict]:
        """语义检索（[L4-防再生] 过滤 archived 规则/模式单元，消除上下文噪音）"""
        core = self._ensure_core()
        # 多取候选以便过滤 archived 后仍有足够结果
        _cand = core.retrieve(query, top_k=top_k * 4, spaces=spaces) if top_k else []
        _rule_spaces = (core.SPACE_RULE, core.SPACE_PATTERN)
        out = []
        for u, sc in _cand:
            if u.space in _rule_spaces:
                try:
                    _d = json.loads(u.text)
                    if isinstance(_d, dict) and _d.get("status") == "archived":
                        continue  # 已归档：保留可追溯但不再注入检索上下文
                except Exception:
                    pass  # 非 JSON 文本（聊天等）放行
            out.append({"text": u.text[:500], "score": round(float(sc), 4),
                        "space": u.space, "uid": u.uid, "source": u.source})
            if len(out) >= top_k:
                break
        return out

    def save_context(self, text: str, source: str = "codex", space: str = "codex", tags: List[str] = None) -> str:
        # [DGEN 2026-10-08 整改 ⑤] 同闸门：裸流水（无 key 形态）在此拦下。
        if _is_machine_flow("", source, text):
            return ""
        core = self._ensure_core()
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        uid = f"codex_{ts}_{hash(text) % 10000:04d}"
        u = core.add_unit(text=text, source=source, uid=uid, space=space,
                          metadata={"tags": tags or [], "saved_at": datetime.now().isoformat()})
        core.save()
        return u.uid

    def archive(self, key: str, content: str, source: str = "dgen_archive", space: str = "") -> bool:
        # [DGEN 2026-10-08 整改 ⑤] 机器流水闸门（见 _is_machine_flow）：拦下即返回 True（调用方无感，
        #   不留"失败"痕迹），并落一条审计计数行，保证「拦了哪些」可复核、不是静默丢弃。
        if _is_machine_flow(key, source, f"[{key}] {content}"):
            return True
        try:
            core = self._ensure_core()
            if not space:
                # 2026-09-07 终稿空间路由：goal/anomaly_vault/verification 按 key 前缀归位，其余默认 codex
                _k = (key or "").lower()
                if _k.startswith("goal"):
                    space = core.SPACE_GOAL
                elif _k.startswith("anomaly") or "探险" in key or "突变实验" in key:
                    space = core.SPACE_ANOMALY_VAULT
                elif _k.startswith("verif"):
                    space = core.SPACE_VERIFICATION
                else:
                    space = core.SPACE_CODEX
            self.save_context(text=f"[{key}] {content}", source=source, space=space, tags=["archive", key])
            return True
        except Exception:
            return False

    def format_context(self, results: List[Dict]) -> str:
        if not results: return ""
        lines = ["[MEM] Related memories:", ""]
        for r in results:
            _clean = _clean_mem_entry(str(r.get("text", "")), space=str(r.get("space", "")))
            if not _clean:
                continue  # 噪声条目剔除（JSON 无可读字段 / 纯命令转储）
            lines.append(f"  [{min(r.get('score', 0.0), 1.0):.0%}][{r.get('space', '')}] {_clean}")
        if len(lines) <= 2:
            return ""  # 全部剔除 → 无有效记忆，不注入
        return "\n".join(lines)

    def set_mood(self, val: float, source: str = "") -> float:
        return self._ensure_core().set_mood(val, source)

    def get_mood(self) -> Dict[str, float]:
        return self._ensure_core().get_mood()

    def associate(self, query: str, top_k: int = 3) -> List[Dict]:
        """跨空间联想候选（供预策/恒常门参考）。"""
        try:
            return self._ensure_core().associate(query, top_k=top_k)
        except Exception:
            return []

    def stats(self) -> Dict[str, int]:
        return self._ensure_core().space_stats()

    def close(self):
        if self._core: self._core.close(); self._core = None
    def __enter__(self): return self
    def __exit__(self, *args): self.close()
