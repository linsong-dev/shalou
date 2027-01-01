# -*- coding: utf-8 -*-
"""shalou.flip - 沙漏翻转 / 360度任意角度停驻 / 读写平衡协议（L1 结构级机制）

规范来源：Shalou v1.3.5 开发文档 §二/§三.3/§五
落地原则（2026-09-05 L1 流程·人工受权实施）：
- 仅新增运行时方向/停驻状态与协调逻辑；**不动 memory.db 两表结构与既有空间**。
- 读写计数在 Shalou 内核瓶颈(add_unit=写 / retrieve=读)统一打点，反映真实读写频率。
- 翻转 = 沙漏模型方向标志翻转（0度正放 经验->执行 / 180度倒放 执行->经验），
  用于指导运行方向、待机停驻与资源治理；不改变 Shalou 实际存取语义。
- 自动翻转带冷却(默认 3 轮)+最小样本(8次IO)，防频繁翻转失稳。
- 停驻/任意角度由用户或协调器显式 set_angle；侧放(90度)为待机，由持行章侧压系数治理资源。

腔归属（L1 · 2026-09-11 人工拍板）：上腔=经验（供应端/大量/倒漏斗▽宽顶），下腔=执行（接收端/精炼/▽尖底）；
  覆盖 4+6+1=11，与「沙漏§2.1 十一个核心存储空间」吻合；state/raw_file
  为旧版迁移兼容项，不属于规范第三腔。

状态文件：<shalou存储目录>/flip_state.json；审计日志：<shalou存储目录>/flip_events.jsonl
"""
from __future__ import annotations
import datetime as _dt
import json
import math
import os
import threading
import time
from contextlib import contextmanager

# ── 参数（运维手册/沙漏文档口径；保守默认，防自动动作过频）──────────────────
# [W1-A 2026-10-04 全去时间化] 本模块三个触发参数改「轮次/条数」刻度，判定不再读时钟：
#   · 冷却 = 距上次翻转的**轮次差** < MIN_FLIP_INTERVAL_ROUNDS
#   · 停滞 = 距上次 IO 的**轮次差** >= STALL_ROUNDS
#   · 读写份额窗 = 取 io 事件环**尾 N 条**（原「最近 10 分钟」）
#   W0-4 换算（1 轮 ≈ 50s）仅用于设定默认阈值与投影 ts，不作运行时判据。
RW_WINDOW_OPS = 40                 # 读写平衡统计窗口（IO 事件条数窗；原 RW_WINDOW_MIN=10 分钟）
RW_FLIP_RATIO = 2.0                # 读写频率失衡触发阈值（一端 >= 另一端×该值）
RW_MIN_OPS = 8                     # 窗口最小样本数（不足不触发，防抖动）
MIN_FLIP_INTERVAL_ROUNDS = 3       # 两次翻转最小间隔（轮次；原 MIN_FLIP_INTERVAL_MIN=120 分钟）
STALL_ROUNDS = 2                   # 流动停滞判定（连续无 IO 轮次；原 STALL_MINUTES=15 分钟）
ROUND_SECONDS = 50                 # [W0-4] 轮次↔时间换算口径（1 轮 ≈ 50s）；仅用于投影 ts 字段
AUTO_FLIP_DEFAULT = True           # 自动翻转总开关（可用环境变量 SHALOU_FLIP_AUTO=0 关闭）
MODE_BY_ANGLE = {0: "upright", 90: "side", 180: "upside_down"}  # 其余=arbitrary
_STATE_FILE = "flip_state.json"
_BASELINE_FILE = "flip_baseline.json"   # 势差基线（仅翻转/初始化时写，避开 record_io 的写放大）
_EVENT_FILE = "flip_events.jsonl"
_FLIP_LOCK_FILE = ".flip_state.lock"
_MAX_EVENTS = 64
_MAX_SNAPS = 5
_MAX_HISTORY = 10

_LOCK = threading.Lock()

# ── 腔归属表（L1 · 2026-09-11 人工拍板）────────────────────────────────────
# 权威：沙漏_动态架构开发文档 §2.1（"供应端"=上腔 / "接收端"=下腔）
#       §2.4（0度正放：上腔经验 → 下腔执行）
#       §1.2（写入=倒漏斗▽：大量原始经验 → 极少量；读取=正漏斗△：精炼 → 全量）
# 覆盖校验：4 + 6 + 1 = 11 ✓（沙漏§2.1「十一个核心存储空间」）
CAVITY_UPPER = (
    "raw_chat",
    "codex",
    "case_prototype",
    "anomaly_vault",
)
CAVITY_LOWER = (
    "rule",
    "pattern",
    "abstract",
    "trade",
    "goal",
    "verification",
)
CAVITY_THIRD = ("engine_state",)
# Legacy migration spaces do not belong to any canonical chamber.
GHOST_SPACES = ("state", "raw_file")


def cavity_of(space: str) -> str:
    """空间 -> 腔：upper(上腔·经验) / lower(下腔·执行) / third(第三类) / ghost / unknown。"""
    s = str(space or "")
    if s in CAVITY_UPPER:
        return "upper"
    if s in CAVITY_LOWER:
        return "lower"
    if s in CAVITY_THIRD:
        return "third"
    if s in GHOST_SPACES:
        return "ghost"
    return "unknown"


def cavity_mass(space_stats: dict) -> dict:
    """按腔归属表汇总沙量（space_stats: {空间名: 条数}）；third/ghost/unknown 不入两腔。"""
    up = lo = 0
    detail = {}
    if isinstance(space_stats, dict):
        for k, v in space_stats.items():
            try:
                n = int(v or 0)
            except Exception:
                continue
            c = cavity_of(k)
            detail[str(k)] = {"n": n, "cavity": c}
            if c == "upper":
                up += n
            elif c == "lower":
                lo += n
    return {"upper": up, "lower": lo,
            "ratio_upper_lower": round(up / max(1, lo), 3), "detail": detail}


# 翻转类型 -> (目标角度, 语义, 文档出处)
FLIP_SPEC = {
    "natural":   (180.0, "执行产出累积/写主导 -> 倒放(180度)：沉淀提炼(执行->经验)", "沙漏§2.2自然翻转"),
    "reverse":   (0.0,   "读主导/规则沉积 -> 正放(0度)：经验重新激活到执行(经验->执行)", "沙漏§2.2逆向翻转"),
    "direction": (0.0,   "自照镜方向偏离 -> 方向校准后回到执行调用方向(经验->执行)", "沙漏§2.2方向翻转/§4.2方向漂移"),
    "accumulate":(0.0,   "上腔经验累积 -> 正放(0度)：新一轮泛化与精炼(经验->执行)", "沙漏§2.2蓄势翻转"),
    "potential": (None,  "势差驱动 -> 360度任意角度停驻(D4 连续角度)，角度由势差/沉积率推出", "沙漏§2.2状态条件/§2.4任意角度"),
}


# ── P3 动态化参数（L1 机制已人工拍板 2026-09-11；L2 数字锚点为养护可调，改动需记参数变更日志）──
POT_TAU = 0.35                 # 势差 -> 角度 logistic 斜率 τ（L2）
POT_HYST = 0.08                # no-op 迟滞带：|Δθ| < 180°×8% 即不动作（L2）
FRESH_HALFLIFE_ROUNDS = 7.0    # 沙量新鲜度半衰期（L2，唯一运行口径）
# 旧时间戳 API 的兼容默认值；DGEN 运行链不得读取。
LEGACY_FRESH_HALFLIFE_DAYS = 7.0
FRESH_HALFLIFE_DAYS = LEGACY_FRESH_HALFLIFE_DAYS
GRAVITY_IDLE_MIN = 30          # [未使用·非判据] 历史遗留；§6.2 空闲判定现由 has_user_input 表达（§2.4 保留）
# §4.2 沙量失衡「沙量」口径 = **增量**（L1 修订 · 2026-09-11 用户定稿方案A）：
#   旧口径 Σ条数 实测 上腔/下腔 = 41.9 恒 ≥3（倒漏斗▽宽顶天然是"大量"，与尖底不同量级）⇒ 恒真、恒空转；
#   新口径 = 自上次翻转以来两腔**真新增量**（uid 集合差分，与 D1 同源、量纲可比、翻转后归零自消）。
# 方向与 D4 连续角天然同向（上腔增量滞压->沉淀0°；下腔增量淤积->调用180°），故不与之打架（修订待办 C3 ✓）。
SAND_IMBALANCE_TRIGGERS = False
# ↑ 实测证伪「可作触发器」（2026-09-11 20:1x · C3 复核）：增量口径虽比存量口径量纲可比，
#   但**增量流本身结构不对称**——raw_chat/codex 由每轮 hook 自动写入，故「上腔增量 ≥ 3× 下腔增量」
#   仍近恒定成立（实测 209 : 0）。若作触发器：势差落入迟滞带时被它按到 0°，下一轮势差又把角度推回
#   平衡角（实测 39.0°）⇒ 形成 **0° ↔ 39° 极限环，每轮对翻**（= P3 要消灭的"翻了个寂寞"）。
#   ⇒ §4.2 的**方向交由 D4 连续角表达**（二者本就同源）；SAND_IMBALANCE 仅作**阈值告警**上报。
#   保留本开关仅为可回退；除非同时给 §4.2 独立的、与 D4 不重叠的驱动量，否则勿置 True。
SAND_IMBALANCE_MIN_DELTA = 8     # 最小样本：两腔增量合计不足此数不判失衡（防 0 vs 0 抖动）
# [建议2 · D5] 沉积率口径（L2 可调）："count"=裸计数(从未被调用占比) / "fresh"=新鲜度加权
# / "auto"=二者相差 ≤SEDIMENT_GUARD_DELTA 才采信 fresh，否则回退 count 并标记 guarded。
# 为何需要 auto：P2 修复前的全量重同步曾把 last_accessed 反复刷成 now ⇒ 历史条目的"新鲜度"
# 系统性偏高（实测 rule 空间 Σ新鲜度 282.3/289），fresh 口径会把真沉积误判为新鲜。
# 收敛判据：待污染值自然老化后 |fresh - count| ≤ 0.1（预计 1–2 周），auto 自动切换并持续自洽。
SEDIMENT_MODE = "auto"
SEDIMENT_GUARD_DELTA = 0.10


def baseline_path(storage_dir: str = "") -> str:
    return os.path.join(storage_dir or default_dir(), _BASELINE_FILE)


def freshness(ts, now_ts: float = None,
              halflife_days: float = LEGACY_FRESH_HALFLIFE_DAYS) -> float:
    """旧版时间戳兼容函数；不属 DGEN 运行判据，不得用于当前轮次调度。"""
    try:
        ts = float(ts)
        now = float(now_ts if now_ts is not None else _dt.datetime.now().timestamp())
    except Exception:
        return 0.0
    if ts <= 0:
        return 0.0
    dt_days = max(0.0, (now - ts) / 86400.0)
    return math.exp(-(math.log(2.0) / max(0.01, float(halflife_days))) * dt_days)


def freshness_round(round_val, now_round,
                    halflife_rounds: float = FRESH_HALFLIFE_ROUNDS) -> float:
    """D5 新鲜度（**轮次口径**，ACC-OPS-110 去时钟）：exp(-lambda * Δ轮)，半衰期同上但以轮计。

    与 freshness() 同形，自变量换成轮次 —— 关机 N 天不推进轮次 ⇒ 新鲜度不因
    「没开机」而掉；只有真交互（轮次推进）才会变旧。
    round_val / now_round 任一缺失或 <=0 ⇒ 返回 0.0；调用方必须回退计数口径，
    不得改读墙钟。
    """
    try:
        r = int(round_val); n = int(now_round)
    except Exception:
        return 0.0
    if r <= 0 or n <= 0:
        return 0.0
    d_rounds = max(0, n - r)
    return math.exp(-(math.log(2.0) / max(1.0, float(halflife_rounds))) * d_rounds)


def reset_baseline(storage_dir: str = "", space_stats: dict = None, uid_sets: dict = None) -> bool:
    """D1：把「自上次翻转以来的增量」基线归零重算（翻转成功后调用）。"""
    counts = {}
    for k, v in (space_stats or {}).items():
        try:
            counts[str(k)] = int(v or 0)
        except Exception:
            continue
    data = {"ts": _now(), "counts": counts,
            "uid_sets": {str(k): sorted(str(x) for x in (v or [])) for k, v in (uid_sets or {}).items()}}
    return _save(baseline_path(storage_dir), data)


def potential(storage_dir: str = "", space_stats: dict = None, uid_sets: dict = None,
              sediment: dict = None, now_ts: float = None, fresh: dict = None) -> dict:
    """D1 增量势差 + D2 方向 + D4 连续角度。

    驱动量 = 「自上次翻转以来两腔的真新增量」，用 uid 集合差分求得（避开 timestamp 被同步刷新之坑）；
    IO 次数不再参与触发。角度 θ = 180° × logistic(-x/τ)：
      上腔(经验)滞压/下腔沉积率低 -> x>0 -> θ→0°(正放·经验沉淀到执行)
      下腔(执行)沉积率高(精炼产物没人用) -> x<0 -> θ→180°(倒放·执行调用/激活)

    space_stats: {空间名: 条数}
    uid_sets:    {空间名: [uid,...]}（调用方按空间给出当前 uid 集合；缺省则退回计数差，精度较低）
    sediment:    {空间名: 从未被调用条数}（access_count==0，裸计数口径，仅作对照）
    fresh:       {空间名: {"fresh_sum": Σ新鲜度, "n": 条数}}（D5 本义落点 · 建议2 2026-09-11）：
                 沉积率 = Σ(1 - 新鲜度) / N —— 用 last_accessed 经 exp(-λΔt) 加权，
                 半衰期 FRESH_HALFLIFE_ROUNDS。缺省时回退裸计数口径。
    """
    now_ts = float(now_ts if now_ts is not None else _dt.datetime.now().timestamp())
    cm = cavity_mass(space_stats)
    base = _load(baseline_path(storage_dir), {}) or {}
    b_sets = base.get("uid_sets") or {}
    b_counts = base.get("counts") or {}
    delta = {"upper": 0, "lower": 0}
    detail = {}
    if isinstance(uid_sets, dict) and uid_sets:
        for sp, uids in uid_sets.items():
            cur = {str(x) for x in (uids or [])}
            old = {str(x) for x in (b_sets.get(str(sp)) or [])}
            d_new, d_gone = len(cur - old), len(old - cur)
            c = cavity_of(sp)
            detail[str(sp)] = {"new": d_new, "removed": d_gone, "cavity": c, "exact": True}
            if c in delta:
                delta[c] += d_new
    else:
        for sp, n in (space_stats or {}).items():
            try:
                n = int(n or 0)
            except Exception:
                continue
            d_new = max(0, n - int(b_counts.get(str(sp), 0) or 0))
            c = cavity_of(sp)
            detail[str(sp)] = {"new": d_new, "removed": 0, "cavity": c, "exact": False}
            if c in delta:
                delta[c] += d_new
    sed = sediment or {}
    low_never = sum(int(sed.get(s, 0) or 0) for s in CAVITY_LOWER)
    low_n = cm["lower"] or sum(int((space_stats or {}).get(s, 0) or 0) for s in CAVITY_LOWER)
    sed_rate_count = low_never / max(1, low_n)
    # [建议2 · D5] 新鲜度加权沉积率：新鲜(近期被调用)的份额不算沉积
    sed_rate = sed_rate_count
    fresh_n = fresh_sum = stale_sum = 0
    sed_rate_fresh = None
    if isinstance(fresh, dict) and fresh:
        for s in CAVITY_LOWER:
            _d = fresh.get(s) or {}
            try:
                _n = int(_d.get("n", 0) or 0)
                _fs = float(_d.get("fresh_sum", 0.0) or 0.0)
            except Exception:
                continue
            fresh_n += _n
            fresh_sum += _fs
        if fresh_n > 0:
            stale_sum = max(0.0, fresh_n - fresh_sum)
            sed_rate_fresh = stale_sum / fresh_n
    # 口径选择（SEDIMENT_MODE · L2 可调）
    sed_mode = "count_based"
    if sed_rate_fresh is not None:
        if SEDIMENT_MODE == "fresh":
            sed_rate, sed_mode = sed_rate_fresh, "freshness_weighted"
        elif SEDIMENT_MODE == "auto":
            if abs(sed_rate_fresh - sed_rate_count) <= SEDIMENT_GUARD_DELTA:
                sed_rate, sed_mode = sed_rate_fresh, "freshness_weighted(converged)"
            else:
                sed_mode = "count_based(guarded Δ=%.3f)" % abs(sed_rate_fresh - sed_rate_count)
    denom = max(1.0, float(delta["upper"] + delta["lower"]))
    x = (delta["upper"] - delta["lower"]) / denom + 2.0 * (0.5 - sed_rate)
    theta = 180.0 / (1.0 + math.exp(max(-60.0, min(60.0, x / max(0.01, POT_TAU)))))
    st = _load(state_path(storage_dir), {}) or {}
    try:
        cur = float(st.get("angle", 0.0) or 0.0)
    except Exception:
        cur = 0.0
    gap = abs(theta - cur)
    return {"upper_new": delta["upper"], "lower_new": delta["lower"],
            "upper_mass": cm["upper"], "lower_mass": cm["lower"],
            "sediment_rate": round(sed_rate, 4), "sediment_rate_count": round(sed_rate_count, 4),
            "sediment_rate_fresh": (round(sed_rate_fresh, 4) if sed_rate_fresh is not None else None),
            "sediment_mode": sed_mode, "sediment_mode_setting": SEDIMENT_MODE,
            "lower_fresh_n": fresh_n,
            "freshness_halflife_rounds": FRESH_HALFLIFE_ROUNDS, "x": round(x, 4),
            "suggested_angle": round(theta, 2), "current_angle": cur, "gap": round(gap, 2),
            "hyst_band": round(180.0 * POT_HYST, 2), "noop_guard": bool(gap < 180.0 * POT_HYST),
            "tau": POT_TAU, "baseline_ts": base.get("ts", ""), "detail": detail,
            "ts": _now()}


def request_self_mirror_calibration(state_dir: str = "", reason: str = "",
                                    source: str = "virtual_gravity",
                                    dedupe_rounds: int = 3,
                                    round_no: int = None) -> dict:
    """§6.3 末步：虚拟重力四源皆空/无角度映射时，请求「自照镜轻量校准」（建议3 · 2026-09-11）。
    只写请求文件（不跑自照镜、不改规则）；self_mirror.warm_start_due() 消费后清除。
    去重只按轮次；轮次不可得时不伪造时间戳去重。"""
    if not state_dir:
        return {"ok": False, "error": "state_dir 为空"}
    try:
        os.makedirs(state_dir, exist_ok=True)
    except Exception:
        return {"ok": False, "error": "state_dir 不可写"}
    path = os.path.join(state_dir, "self_mirror_request.json")
    old = _load(path, {}) or {}
    try:
        _old_round = int(old.get("round", 0) or 0)
        _cur_round = int(round_no if round_no is not None else 0)
    except Exception:
        _old_round = 0
        _cur_round = 0
    if _cur_round <= 0:
        return {"ok": False, "written": False, "error": "round_unavailable",
                "reason": "轮次不可用 -> 不写自照镜校准请求（不回落墙钟）"}
    if _old_round > 0 and _cur_round > 0 and (
            _cur_round - _old_round) < max(1, int(dedupe_rounds)):
        return {"ok": False, "deduped": True,
                "reason": "距上次请求不足 %d 轮" % max(1, int(dedupe_rounds)),
                "request": old}
    req = {"ts": _now(), "round": _cur_round or None,
           "source": str(source)[:40], "reason": str(reason)[:200],
           "doc": "沙漏§6.3 虚拟重力方向选择流程第4步"}
    _save(path, req)
    _append_event(event_path(state_dir), {"kind": "self_mirror_request", **req})
    return {"ok": True, "request": req}


def virtual_gravity(state_dir: str = "", now_ts: float = None,
                    oldest_unprocessed_ts: float = 0.0) -> list:
    """D6 / 沙漏§6.2-6.3 虚拟重力：无外部输入时，「哪边朝上」由内部四源按优先级生成。

    返回 [(来源, 优先级, 取值说明), ...]，按优先级从高到低；四源皆空则返回 []（→ 自照镜轻量校准）。
    """
    out = []
    if not state_dir:
        return out
    sm = _load(os.path.join(state_dir, "self_mirror.json"), {}) or {}
    reps = sm.get("reports") or []
    if reps:
        last = reps[-1] if isinstance(reps[-1], dict) else {}
        sig = last.get("direction_calibration") or last.get("dir_kind")
        if sig:
            out.append(("自照镜方向信号", "最高", str(sig)[:60]))
    hs = _load(os.path.join(state_dir, "holder_state.json"), {}) or {}
    dep = hs.get("deposition_streak")
    modes = hs.get("modes") or {}
    if dep or (isinstance(modes, dict) and any(bool(v) for v in modes.values())):
        out.append(("持行章审计信号", "高", "deposition_streak=%s" % dep))
    sd = _load(os.path.join(state_dir, "strikes_db.json"), {}) or {}
    if isinstance(sd, dict) and sd:
        try:
            k, v = max(sd.items(), key=lambda kv: int((kv[1] or {}).get("count", 0) or 0))
            out.append(("守三strike频率", "中", "%s x%s" % (k, (v or {}).get("count"))))
        except Exception:
            pass
    if oldest_unprocessed_ts:
        out.append(("Shalou最旧未处理数据", "低",
                    "age=%.1fd" % max(0.0, ((now_ts or _dt.datetime.now().timestamp()) - float(oldest_unprocessed_ts)) / 86400.0)))
    return out


def gravity_flip_type(gravity: list):
    """虚拟重力 -> 已定义角度的翻转类型（§2.2）；无对应映射的来源只上报不驱动（真伪门：不发明方向）。"""
    if not gravity:
        return None
    top = gravity[0][0]
    if top == "自照镜方向信号":
        return ("direction", "虚拟重力(最高)=自照镜方向信号 -> 方向校准(§2.2方向翻转/§6.3)")
    if top == "持行章审计信号":
        return ("reverse", "虚拟重力(高)=持行章审计信号 -> 被遗忘规则重新激活(§2.2逆向翻转/§6.3)")
    return None


def default_dir() -> str:
    return os.path.join(os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex")), "shalou")


def state_path(storage_dir: str = "") -> str:
    return os.path.join(storage_dir or default_dir(), _STATE_FILE)


def event_path(storage_dir: str = "") -> str:
    return os.path.join(storage_dir or default_dir(), _EVENT_FILE)


def flip_lock_path(storage_dir: str = "") -> str:
    """跨进程状态锁；Diegin 的 pose 协调器必须使用同一路径。"""
    return os.path.join(storage_dir or default_dir(), _FLIP_LOCK_FILE)


class _FlipProcessLock:
    """句柄跨进程锁；进程退出由操作系统释放，不使用 mtime/TTL。"""

    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        self._fh = None

    def acquire(self, attempts: int = 500, retry_delay: float = 0.01) -> bool:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._fh = open(self.path, "a+b")
        self._fh.seek(0, os.SEEK_END)
        if self._fh.tell() == 0:
            self._fh.write(b"\0")
            self._fh.flush()
        total = max(1, int(attempts))
        for attempt in range(total):
            try:
                self._fh.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._fh.fileno(),
                                fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except (OSError, IOError):
                if attempt + 1 < total and retry_delay > 0:
                    time.sleep(retry_delay)
        self.release()
        return False

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            self._fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            self._fh.close()
        finally:
            self._fh = None


@contextmanager
def _flip_state_guard(storage_dir: str = ""):
    """线程锁 + 同一锁文件的跨进程互斥。"""
    with _LOCK:
        lock = _FlipProcessLock(flip_lock_path(storage_dir))
        if not lock.acquire():
            raise RuntimeError("flip_state_lock_busy")
        try:
            yield
        finally:
            lock.release()


def _now() -> str:
    return _dt.datetime.now().isoformat()


def _ts_float(v) -> float:
    try:
        return _dt.datetime.fromisoformat(str(v)).timestamp()
    except Exception:
        return 0.0


def _load(path, default=None) -> dict:
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else (default or {})
    except Exception:
        pass
    return default if isinstance(default, dict) else {}


def _save(path, data) -> bool:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def _append_event(path, ev: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _empty(angle: float = 0.0) -> dict:
    mode = MODE_BY_ANGLE.get(int(angle) if float(angle).is_integer() else -1, "arbitrary")
    if abs(float(angle) - 90.0) < 1e-6:
        mode = "side"
    return {
        "schema": 1,
        "angle": float(angle),
        "mode": mode,
        "direction": direction_text(float(angle)),
        "updated_ts": _now(),
        "auto_flip": AUTO_FLIP_DEFAULT,
        "flow": {"total_read": 0, "total_write": 0,
                 "last_io_ts": "", "last_io_kind": "",
                 "io": []},
        "round": {"last": 0, "user_input_last": 0},
        "flip": {"count": 0, "last": None, "events": []},
        "snapshots": [],
"cooldown_until_ts": "",
"cooldown_until_round": 0,
"last_flip_round": 0,
    }


def _get(path: str, storage_dir: str = "") -> dict:
    st = _load(path)
    if not st:
        st = _empty()
        _save(path, st)
    return st


def direction_text(angle: float) -> dict:
    """由角度推导沙漏方向：0=正放(经验->执行)；180=倒放(执行->经验)；90=侧放(读写停驻)；其余=混合。"""
    a = float(angle) % 360.0
    if abs(a) < 1e-6 or abs(a - 360) < 1e-6:
        return {"source": "experience", "sink": "execution", "label": "正放(0度)"}
    if abs(a - 180.0) < 1e-6:
        return {"source": "execution", "sink": "experience", "label": "倒放(180度)"}
    if abs(a - 90.0) < 1e-6:
        return {"source": "", "sink": "", "label": "侧放(90度·读写停驻)"}
    w = round(min(1.0, max(0.0, a / 180.0)), 3)
    return {"source": "mixed", "sink": "mixed", "label": "任意角度(%.0f度)" % a, "write_share": w, "read_share": round(1 - w, 3)}


def record_io(kind: str, storage_dir: str = "") -> bool:
    """读写平衡计数（Shalou 内核瓶颈打点：add_unit=write / retrieve=read）。
    幂等、失败静默；每次操作原子落盘（tiny file + os.replace）。"""
    kind = "read" if str(kind).lower() in ("read", "r") else "write"
    path = state_path(storage_dir)
    try:
        with _flip_state_guard(storage_dir):
            st = _get(path, storage_dir)
            fl = st.setdefault("flow", {})
            key = "total_read" if kind == "read" else "total_write"
            fl[key] = int(fl.get(key, 0) or 0) + 1
            fl["last_io_ts"] = _now()
            fl["last_io_kind"] = kind
            # [W1-A 全去时间化] 停滞判定用轮次：记下本次 IO 时的已观测轮次（无 IO 则不推进）
            fl["last_io_round"] = int(st.get("round", {}).get("last", 0) or 0)
            ioq = fl.setdefault("io", [])
            if not isinstance(ioq, list):
                ioq = []
            ioq.append({"ts": _now(), "kind": kind})
            fl["io"] = ioq[-_MAX_EVENTS:]
            st["updated_ts"] = _now()
            _save(path, st)
        return True
    except Exception:
        return False


def _window_counts(ioq, nops: int = RW_WINDOW_OPS) -> dict:
    """[W1-A 2026-10-04 全去时间化] 条数窗：取 io 事件环**尾 nops 条**统计读写（原「最近 N 分钟」）。"""
    if not isinstance(ioq, list) or not ioq:
        return {"read": 0, "write": 0, "ops": 0, "window_ops": nops}
    tail = ioq[-int(max(1, nops)):]
    r = sum(1 for e in tail if isinstance(e, dict) and e.get("kind") == "read")
    w = len(tail) - r
    return {"read": r, "write": w, "ops": r + w, "window_ops": nops}


def heartbeat(round_no: int, storage_dir: str = "", has_user_input: bool = False) -> dict:
    """每轮入口打心跳（持行章 ch10_entry 调用）：记录轮次，供停滞判定与翻转冷却。"""
    path = state_path(storage_dir)
    try:
        with _flip_state_guard(storage_dir):
            st = _get(path, storage_dir)
            r = st.setdefault("round", {})
            r["last"] = int(round_no or 0)
            if has_user_input:
                r["user_input_last"] = int(round_no or 0)
            # [W0-3 全去时间化] 回填轮次锚点：旧状态文件缺 last_flip_round 时，
            # 从翻转事件 at_round 补齐（迁移只补一次，不回溯时钟）。
            if not st.get("last_flip_round"):
                _fl = st.get("flip", {}) or {}
                _le = (_fl.get("last") or {})
                _ar = int(_le.get("at_round", 0) or 0)
                if _ar <= 0:
                    for _e in reversed(_fl.get("events") or []):
                        _ar = int((_e or {}).get("at_round", 0) or 0)
                        if _ar > 0:
                            break
                if _ar > 0:
                    st["last_flip_round"] = _ar
                    st["cooldown_until_round"] = _ar + MIN_FLIP_INTERVAL_ROUNDS
            st.setdefault("last_flip_round", 0)
            st.setdefault("cooldown_until_round", 0)
            st["updated_ts"] = _now()
            _save(path, st)
            return {"round": r.get("last", 0)}
    except Exception:
        return {}


def set_angle(angle: float, storage_dir: str = "", source: str = "manual",
              reason: str = "") -> dict:
    """360度任意角度停驻/方向设置（显式动作，走审计）。
    angle: 0~360；90=侧放(读写停驻/待机)；0/180/任意角度均合法。"""
    try:
        angle = float(angle)
    except Exception:
        return {"ok": False, "error": "angle 需为数值"}
    if angle < 0 or angle > 360:
        return {"ok": False, "error": "angle 需在 0~360 范围"}
    if angle > 180:
        angle = 360.0 - angle  # 归一化语义角(0..180)；>180 视为反向的 360-a
    path = state_path(storage_dir)
    with _flip_state_guard(storage_dir):
        st = _get(path, storage_dir)
        before = {"angle": st.get("angle", 0.0), "mode": st.get("mode", "upright")}
        st["angle"] = float(angle)
        st["mode"] = MODE_BY_ANGLE.get(int(angle) if float(angle).is_integer() else -1, "arbitrary")
        if abs(float(angle) - 90.0) < 1e-6:
            st["mode"] = "side"
        st["direction"] = direction_text(float(angle))
        st["updated_ts"] = _now()
        _save(path, st)
    ev = {"ts": _now(), "kind": "park_or_set", "source": str(source)[:40],
          "angle": float(angle), "mode": st["mode"],
          "from": before, "reason": str(reason)[:200],
          "note": "沙漏§5.1/§2.4：角度停驻/方向显式设置（L1 授权实施）"}
    _append_event(event_path(storage_dir), ev)
    return {"ok": True, "angle": float(angle), "mode": st["mode"],
            "direction": st["direction"], "event": ev}


def evaluate(storage_dir: str = "", signals: dict = None,
             space_stats: dict = None, uid_sets: dict = None, sediment: dict = None,
             state_dir: str = "", has_user_input: bool = None, now_ts: float = None,
             fresh: dict = None) -> dict:
    """流动评估（P3 · D1-D6）：状态驱动为主，冷却只是下限；不自动执行。

    signals:        {deposition_warning, direction_deviation, accumulate_hint}（§2.2 状态条件）
    space_stats:    {空间名: 条数}       —— 沙量失衡（§4.2）
    uid_sets:       {空间名: [uid,...]}  —— 势差 uid 集合差分（D1，精确）
    sediment:       {空间名: 从未调用数} —— 下腔沉积率（D2）
    fresh:          {空间名: {"fresh_sum": Σ新鲜度, "n": 条数}} —— D5/建议2 新鲜度加权沉积率
    state_dir:      虚拟重力四源目录（D6/§6.2）
    has_user_input: 本轮是否有外部输入（None=未知 -> 不启用虚拟重力）
    """
    now_ts = float(now_ts if now_ts is not None else _dt.datetime.now().timestamp())
    st = _get(state_path(storage_dir), storage_dir)
    fl = st.get("flow", {}) or {}
    wc = _window_counts(fl.get("io", []) or [])
    _ro_e = int(st.get("round", {}).get("last", 0) or 0)
    if _ro_e <= 0:
        return {"triggered": False, "flip_type": None, "target_angle": None,
                "reason": "轮次不可用 -> 不执行自动翻转（不回落墙钟）",
                "round_unavailable": True, "window": wc}
    pot = potential(storage_dir, space_stats=space_stats, uid_sets=uid_sets,
                    sediment=sediment, now_ts=now_ts, fresh=fresh)
    out = {"triggered": False, "flip_type": None, "target_angle": None, "reason": "",
           "window": wc, "potential": pot}
    if not (st.get("auto_flip", AUTO_FLIP_DEFAULT)):
        out["reason"] = "自动翻转已关闭(SHALOU_FLIP_AUTO=0)"
        return out

    # 势差基线缺失 -> 先落基线（D1「翻转后归零重算」的首次零点），本轮不翻转
    if not pot.get("baseline_ts"):
        reset_baseline(storage_dir, space_stats=space_stats, uid_sets=uid_sets)
        out["reason"] = "势差基线初始化（首次）：以当前态为零点，本轮不翻转（D1）"
        return out
    # 冷却 = 「最快不得快于此」的下限，不再担当触发器（D5）
    # [W1-A 全去时间化] round - last_flip_round < N ⇒ 冷却中；
    # 轮次不可用已在入口 fail-closed，禁止回落时间戳。
    _lfr_e = int(st.get("last_flip_round", 0) or 0)
    in_cd = _lfr_e > 0 and (_ro_e - _lfr_e) < MIN_FLIP_INTERVAL_ROUNDS

    # ── 候选方向（§2.2 状态条件；无一是「到点即翻」）──
    sig = signals or {}
    cand = None
    if sig.get("deposition_warning"):
        cand = ("reverse", "规则沉积警告：被遗忘规则重新激活到当前执行（§2.2逆向翻转）")
    elif sig.get("direction_deviation"):
        cand = ("direction", "自照镜方向偏离超阈值：方向信号重新成为驱动源（§2.2方向翻转）")
    elif sig.get("accumulate_hint"):
        cand = ("accumulate", "上腔经验累积达阈值：新一轮泛化与精炼（§2.2蓄势翻转）")
    else:
        cm = cavity_mass(space_stats) if isinstance(space_stats, dict) else {
            "upper": 0, "lower": 0, "ratio_upper_lower": 0.0}
        out["cavity"] = {"upper": cm.get("upper", 0), "lower": cm.get("lower", 0)}
        # §4.2 沙量失衡（方案A · 增量口径 2026-09-11 定稿）：用自上次翻转以来的真新增量判失衡
        _up_n, _lo_n = int(pot.get("upper_new", 0) or 0), int(pot.get("lower_new", 0) or 0)
        _imbal, _imbal_dir = "", 0
        if (_up_n + _lo_n) >= SAND_IMBALANCE_MIN_DELTA:
            if _up_n >= 3 * max(1, _lo_n) and _up_n > 0:
                _imbal = "上腔增量%d/下腔增量%d >=3：经验滞压" % (_up_n, _lo_n)
                _imbal_dir = 1
            elif _lo_n >= 3 * max(1, _up_n) and _lo_n > 0:
                _imbal = "下腔增量%d/上腔增量%d >=3：执行产出淤积" % (_lo_n, _up_n)
                _imbal_dir = -1
        out["sand_imbalance"] = _imbal
        out["sand_imbalance_basis"] = "delta(uid差分·方案A)"
        if not pot.get("noop_guard"):
            # ④ 势差驱动（D1/D2/D4）：IO 次数退居辅助证据（仍随 window 上报）
            cand = ("potential", "势差驱动(D1/D2/D4)：上腔新增%d/下腔新增%d 沉积率%.1f%% -> 建议角度%.1f°（Δ%.1f°）" % (
                pot["upper_new"], pot["lower_new"], pot["sediment_rate"] * 100,
                pot["suggested_angle"], pot["gap"]))
        elif _imbal and SAND_IMBALANCE_TRIGGERS:
            # 势差落在迟滞带内、但增量已 3 倍失衡 -> 用 §4.2 条款定向（方向与 D4 同向，不打架）
            # ⚠ 默认关闭：见 SAND_IMBALANCE_TRIGGERS 处实测说明（开启会与 D4 形成 0°↔平衡角 极限环）
            cand = ("accumulate", "沙量失衡(增量口径A) %s -> 沉淀提炼(§2.2蓄势·§4.2)" % _imbal) if _imbal_dir > 0 else \
                   ("natural", "沙量失衡(增量口径A) %s -> 执行调用(§2.2自然·§4.2)" % _imbal)
        elif has_user_input is False:
            # D6/§6.2：无外部输入 -> 虚拟重力内部生成方向（只用已定义角度的两源驱动，其余只上报）
            g = virtual_gravity(state_dir, now_ts=now_ts)
            out["virtual_gravity"] = g
            gm = gravity_flip_type(g)
            if gm:
                cand = gm
            else:
                # §6.3 第4步（建议3 · 2026-09-11）：无角度映射的来源(守三strike/最旧未处理) 或 四源皆空
                # -> 不发明方向，转为请求「自照镜轻量校准」生成方向信号
                out["self_mirror_calibration"] = (
                    "虚拟重力可驱动源缺失（top=%s）-> 请求自照镜轻量校准(§6.3第4步)"
                    % (g[0][0] if g else "四源皆空"))

    # ── 停滞检测（D5）：停滞 -> 侧放/待机建议，不翻转 ──
    # [W1-A 全去时间化] round - last_io_round >= STALL_ROUNDS ⇒ 停滞；不读时间戳。
    if not cand:
        _lio_e = int(fl.get("last_io_round", 0) or 0)
        _stall_hit = _lio_e > 0 and (_ro_e - _lio_e) >= STALL_ROUNDS
        if _stall_hit:
            out["suggest_side"] = True
            out["reason"] = ("流动停滞（距上次 IO ≥%d 轮）-> 建议侧放/待机（§5.5），不翻转（D5）"
                             % STALL_ROUNDS)
            return out
        out["reason"] = "无状态条件成立（势差在迟滞带内/无真新增量）-> 维持当前方向"
        return out

    ftype, reason = cand
    tgt = pot["suggested_angle"] if ftype == "potential" else FLIP_SPEC.get(ftype, (None,))[0]
    if tgt is None:
        out["reason"] = "无目标角度可推（%s）-> 维持当前方向" % ftype
        return out
    tgt = float(tgt)
    try:
        cur = float(st.get("angle", 0.0) or 0.0)
    except Exception:
        cur = 0.0
    gap = abs(tgt - cur)
    if gap < 180.0 * POT_HYST:
        # D3 no-op 抑制：不记数、不进冷却、不写审计
        out["noop"] = True
        out["reason"] = "no-op 抑制(D3)：|Δθ|=%.1f° < 迟滞带 %.1f° -> 不记数/不进冷却/不写审计" % (gap, 180.0 * POT_HYST)
        return out
    if in_cd:
        out["deferred"] = True
        out["reason"] = "%s；冷却中（冷却=下限，达下限后执行）" % reason
        return out
    out.update({"triggered": True, "flip_type": ftype, "target_angle": tgt, "reason": reason})
    return out


def execute_flip(flip_type: str, storage_dir: str = "", reason: str = "",
                 source: str = "auto", target_angle: float = None) -> dict:
    """翻转原子操作（沙漏§5.3）：冻结->快照->更新方向标志->恢复->审计。
    原子性：单进程锁 + JSON 临时文件 os.replace 原子替换；不触发跨库事务（无表结构改动）。
    target_angle: D4 连续角度；None 时取 FLIP_SPEC 的离散目标角（"potential" 类型必须显式给出）。"""
    if flip_type not in FLIP_SPEC:
        return {"ok": False, "error": "未知翻转类型: %s" % flip_type}
    _spec_target, spec_txt, _src = FLIP_SPEC[flip_type]
    if target_angle is None:
        target_angle = _spec_target
    if target_angle is None:
        return {"ok": False, "error": "该翻转类型需显式 target_angle: %s" % flip_type}
    try:
        target_angle = float(target_angle)
    except Exception:
        return {"ok": False, "error": "target_angle 需为数值"}
    if target_angle > 180.0:          # 语义角归一化(0..180)，与 set_angle 同口径
        target_angle = 360.0 - target_angle
    target_angle = max(0.0, min(180.0, target_angle))
    path = state_path(storage_dir)
    with _flip_state_guard(storage_dir):
        st = _get(path, storage_dir)
        # 冷却二次校验（并发安全）：只按轮次；轮次不可用即 fail-closed。
        _ro_f = int(st.get("round", {}).get("last", 0) or 0)
        _lfr_f = int(st.get("last_flip_round", 0) or 0)
        if _ro_f <= 0:
            return {"ok": False, "error": "round_unavailable",
                    "reason": "轮次不可用 -> 不执行翻转（不回落墙钟）"}
        if _lfr_f > 0 and (_ro_f - _lfr_f) < MIN_FLIP_INTERVAL_ROUNDS:
            return {"ok": False, "error": "冷却中",
                    "cooldown_until_round": _lfr_f + MIN_FLIP_INTERVAL_ROUNDS,
                    "round": _ro_f}
        from_angle = float(st.get("angle", 0.0) or 0.0)
        from_mode = st.get("mode", "upright")
        # D3 no-op 抑制：迟滞带内不动（不记数/不进冷却/不写审计）
        if abs(target_angle - from_angle) < 180.0 * POT_HYST:
            return {"ok": False, "noop": True, "from_angle": from_angle,
                    "target_angle": target_angle,
                    "reason": "no-op 抑制(D3)：|Δθ|<迟滞带(%.1f°) -> 不记数/不进冷却/不写审计" % (180.0 * POT_HYST)}
        # ① 冻结 + ② 保存快照（原子操作第 1-2 步）
        snaps = st.setdefault("snapshots", [])
        if not isinstance(snaps, list):
            snaps = []
        fl = st.get("flow", {}) or {}
        snaps.append({"ts": _now(), "from_angle": from_angle, "from_mode": from_mode,
                      "total_read": int(fl.get("total_read", 0) or 0),
                      "total_write": int(fl.get("total_write", 0) or 0)})
        st["snapshots"] = snaps[-_MAX_SNAPS:]
        # ③ 更新方向标志
        st["angle"] = target_angle
        st["mode"] = MODE_BY_ANGLE.get(int(target_angle), "arbitrary") if float(target_angle).is_integer() else "arbitrary"
        if abs(target_angle - 90.0) < 1e-6:
            st["mode"] = "side"
        st["direction"] = direction_text(target_angle)
        # [W1-A] 轮次为判据；ts 字段按 W0-4 换算口径投影（1 轮≈50s）同时写，供人类阅读
        if _ro_f > 0:
            st["last_flip_round"] = _ro_f
            st["cooldown_until_round"] = _ro_f + MIN_FLIP_INTERVAL_ROUNDS
        st["cooldown_until_ts"] = (_dt.datetime.now()
                                   + _dt.timedelta(seconds=MIN_FLIP_INTERVAL_ROUNDS * ROUND_SECONDS)).isoformat()
        st["updated_ts"] = _now()
        fcnt = int(st.get("flip", {}).get("count", 0) or 0) + 1
        fev = {"ts": _now(), "type": flip_type, "from_angle": from_angle, "to_angle": target_angle,
               "from_mode": from_mode, "to_mode": st["mode"], "reason": str(reason or spec_txt)[:200],
               "source": str(source)[:40], "count": fcnt,
               "at_round": _ro_f,
               "spec": spec_txt, "doc": _src,
               "first_round": ["检查新方向下待处理规则/模式/信号（沙漏§5.4）",
                               "有则按新方向优先级处理；无则触发自照镜轻量校准生成方向信号"]}
        fp = st.setdefault("flip", {})
        hist = fp.setdefault("events", [])
        if not isinstance(hist, list):
            hist = []
        hist.append(fev)
        fp["events"] = hist[-_MAX_HISTORY:]
        fp["count"] = fcnt
        fp["last"] = fev
        _save(path, st)
    _append_event(event_path(storage_dir), {"kind": "flip", **fev})
    return {"ok": True, **fev}


def maybe_flip(storage_dir: str = "", signals: dict = None,
               space_stats: dict = None, reason_override: str = "",
               uid_sets: dict = None, sediment: dict = None, state_dir: str = "",
               has_user_input: bool = None, now_ts: float = None, fresh: dict = None) -> dict:
    """协调器每轮入口：evaluate -> execute（势差驱动 / 冷却为下限 / no-op 抑制）；
    翻转成功后基线与自上次翻转以来的增量一起归零重算（D1）。无触发返回 {"ok": False}。"""
    ev = evaluate(storage_dir, signals=signals, space_stats=space_stats, uid_sets=uid_sets,
                  sediment=sediment, state_dir=state_dir, has_user_input=has_user_input,
                  now_ts=now_ts, fresh=fresh)
    # §6.3 第4步（建议3）：无角度映射 -> 请求自照镜轻量校准（只写请求，不改规则）
    _smc = ev.get("self_mirror_calibration")
    if _smc:
        _ro_m = int((_get(state_path(storage_dir), storage_dir)
                     .get("round", {}).get("last", 0) or 0))
        _rq = request_self_mirror_calibration(
            state_dir, reason=_smc, source="virtual_gravity",
            round_no=_ro_m)
        ev["self_mirror_request"] = _rq
        if not ev.get("triggered"):
            return {"ok": False, "flip_type": None, "reason": ev.get("reason", ""),
                    "evaluate": ev, "self_mirror_request": _rq}
    if not ev.get("triggered"):
        return {"ok": False, "flip_type": None, "reason": ev.get("reason", ""), "evaluate": ev}
    res = execute_flip(ev["flip_type"], storage_dir=storage_dir,
                       reason=reason_override or ev.get("reason", ""), source="auto_coordinator",
                       target_angle=ev.get("target_angle"))
    if res.get("ok"):
        reset_baseline(storage_dir, space_stats=space_stats, uid_sets=uid_sets)
    return {"ok": bool(res.get("ok")), "flip_type": ev["flip_type"], "event": res, "evaluate": ev}


def health(storage_dir: str = "", space_stats: dict = None, uid_sets: dict = None,
           sediment: dict = None, state_dir: str = "", fresh: dict = None) -> dict:
    """沙漏健康检查/翻转监控（运维接口，沙漏§7）：流动速率/翻转频率/两端分布/方向状态。"""
    st = _get(state_path(storage_dir), storage_dir)
    fl = st.get("flow", {}) or {}
    ioq = fl.get("io", []) or []
    wc = _window_counts(ioq)  # [W1-A] 条数窗（原 minutes=10）
    fp = st.get("flip", {}) or {}
    last = fp.get("last") or {}
    recent_events = len((fp.get("events") or [])[-_MAX_HISTORY:])
    # 停滞只按 round - last_io_round；轮次缺失时明确不可判。
    stall = False
    stall_unavailable = False
    _ro_h = int(st.get("round", {}).get("last", 0) or 0)
    _lio_h = int(fl.get("last_io_round", 0) or 0)
    if _ro_h > 0 and _lio_h > 0:
        stall = (_ro_h - _lio_h) >= STALL_ROUNDS
    else:
        stall_unavailable = True
    upper = lower = 0
    if isinstance(space_stats, dict):
        _cm = cavity_mass(space_stats)
        upper, lower = _cm["upper"], _cm["lower"]
    dist = "n/a"
    if upper > 0 and lower > 0:
        dist = "%.2f" % (upper / max(1, lower))
    # 落地清单 #6：健康检查输出势差（flow_potential）+ 腔归属（上/下/第三类）
    try:
        _pot = potential(storage_dir, space_stats=space_stats, uid_sets=uid_sets,
                         sediment=sediment, fresh=fresh)
    except Exception as _e:
        _pot = {"error": str(_e)[:120]}
    return {
        "principle": "持存·沙漏流动模型",
        "angle": st.get("angle", 0.0),
        "mode": st.get("mode", "upright"),
        "direction": st.get("direction", {}),
        "flow_rate_recent_window": {"read": wc["read"], "write": wc["write"], "total": wc["ops"]},
        "total_io": {"read": int(fl.get("total_read", 0) or 0), "write": int(fl.get("total_write", 0) or 0)},
        "stall": stall,
        "stall_unavailable": stall_unavailable,
        "flip_count": int(fp.get("count", 0) or 0),
        "flip_recent_events": recent_events,
        "flip_last": last,
        "sand_ratio_upper_lower": dist,
        "cooldown_until_ts_observation_only": st.get("cooldown_until_ts", "") or "",
        "auto_flip": bool(st.get("auto_flip", AUTO_FLIP_DEFAULT)),
        "flow_potential": _pot,
        "cavity_table": {"upper": CAVITY_UPPER, "lower": CAVITY_LOWER, "third": CAVITY_THIRD,
                         "ghost": GHOST_SPACES},
        "note": "翻转频率适中；沙量失衡阈值>=3（沙漏§7.1）；侧放(90度)资源治理由持行章侧压系数执行",
    }
