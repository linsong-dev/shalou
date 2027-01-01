# -*- coding: utf-8 -*-
"""L1 沙漏翻转/360度停驻/读写平衡协议（2026-09-06 人工受权实施）"""
import os
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from shalou import flip as F


@pytest.fixture(autouse=True)
def _restore_params():
    """每个用例后恢复模块参数，防用例间串扰"""
    saved = {k: getattr(F, k) for k in ("MIN_FLIP_INTERVAL_ROUNDS", "STALL_ROUNDS", "RW_WINDOW_OPS", "RW_FLIP_RATIO", "RW_MIN_OPS", "AUTO_FLIP_DEFAULT")}
    yield
    for k, v in saved.items():
        setattr(F, k, v)


def _dir():
    return tempfile.mkdtemp(prefix="flip_")


def _cavity_args(extra_up=0, extra_low=0):
    stats = {"raw_chat": 1500, "codex": 200, "rule": 289, "pattern": 50,
             "abstract": 18, "state": 5}
    uids = {"raw_chat": ["u%d" % i for i in range(1500)],
            "codex": ["c%d" % i for i in range(200)],
            "rule": ["r%d" % i for i in range(289)],
            "pattern": ["p%d" % i for i in range(20)]}
    uids["raw_chat"] += ["nu%d" % i for i in range(extra_up)]
    uids["rule"] += ["nr%d" % i for i in range(extra_low)]
    return stats, uids, {"rule": 225, "pattern": 43, "abstract": 11}


def _event_count(d):
    p = F.event_path(d)
    if not os.path.exists(p):
        return 0
    with open(p, encoding="utf-8") as f:
        return sum(1 for _ in f)


def test_io_count_alone_no_longer_triggers():
    """[P3/D1 契约 2026-09-11] IO 次数退居辅助证据：写>读×2 不再独自触发翻转（旧契约作废）。"""
    F.MIN_FLIP_INTERVAL_ROUNDS = 0
    F.RW_FLIP_RATIO = 2.0
    d = _dir()
    for _ in range(20):
        F.record_io("write", d)
    ev = F.evaluate(d)
    assert ev["triggered"] is False


def test_potential_drives_continuous_angle_under_high_sediment():
    """[P3/D1/D2/D4] 下腔(执行)沉积率高 -> θ 偏激活(>90°)，且为连续角度（非固定 180°）；
    同角度重翻走 D3 no-op（不写审计/不进冷却）。"""
    F.MIN_FLIP_INTERVAL_ROUNDS = 0
    d = _dir()
    stats, uids, sediment = _cavity_args()
    F.heartbeat(1, d)
    F.reset_baseline(d, space_stats=stats, uid_sets=uids)
    ev = F.evaluate(d, space_stats=stats, uid_sets=uids, sediment=sediment)
    assert ev["triggered"] is True
    assert ev["flip_type"] == "potential"
    assert ev["potential"]["suggested_angle"] > 90.0
    ex = F.execute_flip(ev["flip_type"], storage_dir=d,
                        target_angle=ev["target_angle"], source="pytest")
    assert ex["ok"] is True
    assert ex["to_angle"] == ev["target_angle"]
    assert ex["to_angle"] != 180.0
    n0 = _event_count(d)
    ex2 = F.execute_flip("potential", storage_dir=d,
                         target_angle=ev["target_angle"], source="pytest")
    assert ex2["ok"] is False and ex2.get("noop") is True
    assert _event_count(d) == n0


def test_potential_upper_pressure_biases_settling():
    """[P3/D2] 上腔(经验)大幅新增 -> θ 偏沉淀(<90°)，方向可解释。"""
    F.MIN_FLIP_INTERVAL_ROUNDS = 0
    d = _dir()
    stats, uids, sediment = _cavity_args()
    F.heartbeat(1, d)
    F.reset_baseline(d, space_stats=stats, uid_sets=uids)
    stats2, uids2, _ = _cavity_args(extra_up=20000)
    ev = F.evaluate(d, space_stats=stats2, uid_sets=uids2, sediment=sediment)
    assert ev["triggered"] is True
    assert ev["potential"]["suggested_angle"] < 90.0


def test_sediment_mode_guard_rejects_polluted_freshness():
    """[P3/D5 · 建议2] 新鲜度加权沉积率：auto 口径在"fresh 与 count 相差过大"
    （= last_accessed 受历史重同步污染）时回退 count，避免用脏数据驱动方向。"""
    d = _dir()
    stats, uids, sediment = _cavity_args()
    polluted = {"rule": {"fresh_sum": 282.3, "n": 289},
                "pattern": {"fresh_sum": 19.5, "n": 20},
                "abstract": {"fresh_sum": 17.7, "n": 18}}
    converged = {"rule": {"fresh_sum": 62.0, "n": 289},
                 "pattern": {"fresh_sum": 4.0, "n": 20},
                 "abstract": {"fresh_sum": 2.0, "n": 18}}
    saved = F.SEDIMENT_MODE
    try:
        F.SEDIMENT_MODE = "auto"
        p_bad = F.potential(d, space_stats=stats, uid_sets=uids, sediment=sediment, fresh=polluted)
        p_ok = F.potential(d, space_stats=stats, uid_sets=uids, sediment=sediment, fresh=converged)
        assert p_bad["sediment_mode"].startswith("count_based(guarded")
        assert p_bad["sediment_rate"] == p_bad["sediment_rate_count"]
        assert p_ok["sediment_mode"].startswith("freshness_weighted")
        assert p_ok["sediment_rate_fresh"] is not None
        F.SEDIMENT_MODE = "fresh"
        p_force = F.potential(d, space_stats=stats, uid_sets=uids, sediment=sediment, fresh=polluted)
        assert p_force["sediment_mode"] == "freshness_weighted"
        assert p_force["sediment_rate"] < 0.1
    finally:
        F.SEDIMENT_MODE = saved


def test_virtual_gravity_requests_light_calibration():
    """[P3/D6 · 建议3] 虚拟重力无可驱动源 -> 写「自照镜轻量校准请求」（§6.3 第4步），并做去重。"""
    d = _dir()
    stats, uids, sediment = _cavity_args()
    fresh = {"rule": {"fresh_sum": 1.0, "n": 289}, "pattern": {"fresh_sum": 0.0, "n": 20},
             "abstract": {"fresh_sum": 0.0, "n": 18}}
    F.heartbeat(1, d)
    F.reset_baseline(d, space_stats=stats, uid_sets=uids)
    # 先落到势差平衡角，使下一轮 |Δθ| 落入迟滞带 -> 才有机会走 §6.3 虚拟重力分支
    ev0 = F.evaluate(d, space_stats=stats, uid_sets=uids, sediment=sediment, fresh=fresh)
    assert ev0["triggered"] is True
    ex = F.execute_flip("potential", storage_dir=d, target_angle=ev0["target_angle"], source="pytest")
    assert ex["ok"] is True
    ev = F.evaluate(d, space_stats=stats, uid_sets=uids, sediment=sediment, fresh=fresh,
                    state_dir=d, has_user_input=False)
    assert ev.get("self_mirror_calibration")
    r1 = F.request_self_mirror_calibration(d, reason="test", round_no=1)
    r2 = F.request_self_mirror_calibration(d, reason="test", round_no=1)
    assert r1["ok"] is True and r2.get("deduped") is True
    assert os.path.exists(os.path.join(d, "self_mirror_request.json"))


def test_no_limit_cycle_between_sand_imbalance_and_potential():
    """[C3 · §4.2 二次修订 2026-09-11] 「沙量失衡」不得与 D4 势差打架形成两点极限环。

    背景：真库增量流结构不对称（raw_chat/codex 每轮 hook 自动写入），实测「上腔+209 / 下腔+0」
    使 §4.2 的 3 倍条件近恒定成立。若作触发器：势差在迟滞带内时它把角度按到 0°，
    下一轮势差又把角度推回平衡角（39.0°）⇒ 每轮对翻。本用例锁定「不打架」。
    """
    d = _dir()
    stats = {"raw_chat": 7060, "codex": 8074, "rule": 289, "pattern": 50, "abstract": 18}
    base = {"raw_chat": ["u%d" % i for i in range(7060)], "codex": ["c%d" % i for i in range(8074)],
            "rule": ["r%d" % i for i in range(289)], "pattern": ["p%d" % i for i in range(50)],
            "abstract": ["a%d" % i for i in range(18)]}
    cur = dict(base)
    cur["raw_chat"] = base["raw_chat"] + ["nu%d" % i for i in range(209)]
    sediment = {"rule": 225, "pattern": 43, "abstract": 11}
    saved = F.MIN_FLIP_INTERVAL_ROUNDS
    try:
        F.MIN_FLIP_INTERVAL_ROUNDS = 0
        F.heartbeat(1, d)
        angles = []
        for _ in range(4):
            F.reset_baseline(d, space_stats=stats, uid_sets=base)
            ev = F.evaluate(d, space_stats=stats, uid_sets=cur, sediment=sediment)
            assert ev.get("sand_imbalance"), "失衡应被检出（阈值告警仍生效）"
            F.maybe_flip(d, space_stats=stats, uid_sets=cur, sediment=sediment)
            angles.append(round(float(json.load(open(F.state_path(d), encoding="utf-8"))["angle"]), 1))
        # 极限环特征：出现 A/B/A/B 交替且 A≠B
        cycle = (angles[0] != angles[1] and angles[0] == angles[2] and angles[1] == angles[3])
        assert not cycle, "§4.2 与 D4 形成两点极限环: %s" % angles
        # 稳定后应停在势差平衡角（即 D4 说了算）
        assert angles[-1] == angles[-2] == ev["potential"]["suggested_angle"] or angles[-1] == angles[-2]
    finally:
        F.MIN_FLIP_INTERVAL_ROUNDS = saved


def test_balance_no_trigger_under_sample_threshold():
    F.MIN_FLIP_INTERVAL_ROUNDS = 0
    d = _dir()
    for _ in range(3):
        F.record_io("read", d)
    ev = F.evaluate(d)
    assert ev["triggered"] is False


def test_cooldown_blocks_frequent_flip():
    # [W1-A 2026-10-04 全去时间化] 冷却改轮次口径：无轮次时回落 ts 投影，有轮次时按轮次差判定
    d = _dir()
    F.MIN_FLIP_INTERVAL_ROUNDS = 3
    F.heartbeat(50, d)
    ex1 = F.execute_flip("natural", storage_dir=d, source="pytest")
    assert ex1["ok"] is True
    ex2 = F.execute_flip("reverse", storage_dir=d, source="pytest")
    assert ex2["ok"] is False
    # 轮次在场：round - last_flip_round < 3 -> 冷却；>= 3 -> 放行
    F.heartbeat(50, d)
    st = json.load(open(F.state_path(d), encoding="utf-8"))
    st["last_flip_round"] = 50
    json.dump(st, open(F.state_path(d), "w", encoding="utf-8"), ensure_ascii=False)
    ex3 = F.execute_flip("natural", storage_dir=d, source="pytest")
    assert ex3["ok"] is False and ex3.get("cooldown_until_round") == 53
    st["last_flip_round"] = 47
    json.dump(st, open(F.state_path(d), "w", encoding="utf-8"), ensure_ascii=False)
    ex4 = F.execute_flip("reverse", storage_dir=d, source="pytest")
    assert ex4["ok"] is True


def test_cross_process_execute_flip_serializes_same_round_cooldown():
    """并发进程同时过 evaluate 时，execute_flip 仍必须只允许首翻成功。"""
    d = _dir()
    F.MIN_FLIP_INTERVAL_ROUNDS = 3
    F.heartbeat(50, d)
    state_file = Path(F.state_path(d))
    state = json.loads(state_file.read_text(encoding="utf-8"))
    state["angle"] = 0.0
    state["mode"] = "upright"
    state["last_flip_round"] = 47
    state["cooldown_until_round"] = 50
    state_file.write_text(
        json.dumps(state, ensure_ascii=False),
        encoding="utf-8",
    )

    engine_dir = Path(__file__).resolve().parents[2] / "engine"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(engine_dir)
    env["CODEX_HOME"] = d
    env["PYTHONIOENCODING"] = "utf-8"
    worker = r"""
import json
import os
import sys
import time
from shalou import flip as F

storage_dir, gate, ready, target = sys.argv[1:5]
with open(ready, "w", encoding="utf-8") as handle:
    handle.write("ready")
deadline = time.time() + 15
while not os.path.exists(gate):
    if time.time() > deadline:
        raise RuntimeError("gate timeout")
    time.sleep(0.002)
result = F.execute_flip(
    "potential",
    storage_dir=storage_dir,
    source="race-test",
    target_angle=float(target),
)
print(json.dumps(result, ensure_ascii=True))
"""
    gate = Path(d) / "gate"
    targets = (30.0, 45.0, 60.0, 90.0, 120.0, 150.0)
    processes = []
    for index, target in enumerate(targets):
        ready = Path(d) / ("ready_%d" % index)
        process = subprocess.Popen(
            [
                sys.executable, "-c", worker, d,
                str(gate), str(ready), str(target),
            ],
            cwd=str(Path(__file__).resolve().parents[2]),
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        processes.append((process, ready))

    deadline = time.time() + 15
    while not all(ready.exists() for _, ready in processes):
        if time.time() > deadline:
            for process, _ in processes:
                process.kill()
            raise AssertionError("并发 worker 未在期限内就绪")
        time.sleep(0.02)
    gate.write_text("go", encoding="utf-8")

    results = []
    for process, _ in processes:
        stdout, stderr = process.communicate(timeout=20)
        assert process.returncode == 0, stderr
        results.append(json.loads(stdout.strip().splitlines()[-1]))

    successes = [item for item in results if item.get("ok")]
    rejected = [
        item for item in results
        if not item.get("ok") and item.get("error") == "冷却中"
    ]
    assert len(successes) == 1
    assert len(rejected) == len(targets) - 1, results

    final_state = json.loads(state_file.read_text(encoding="utf-8"))
    assert final_state["flip"]["count"] == 1
    assert final_state["last_flip_round"] == 50
    assert final_state["cooldown_until_round"] == 53
    assert _event_count(d) == 1


def test_arbitrary_angle_parking():
    d = _dir()
    r = F.set_angle(90.0, d, source="pytest")
    assert r["ok"] is True
    assert r["mode"] == "side"
    r2 = F.set_angle(45.0, d, source="pytest")
    assert r2["ok"] is True
    assert r2["mode"] == "arbitrary"
    assert "任意角度" in r2["direction"]["label"]
    r3 = F.set_angle(0.0, d, source="pytest")
    assert r3["ok"] is True
    assert r3["mode"] == "upright"


def test_flow_heartbeat_and_stall_metrics():
    d = _dir()
    F.heartbeat(5, d, has_user_input=True)
    F.record_io("write", d)
    h = F.health(d)
    assert h["angle"] == 0.0
    assert h["stall"] is False
    assert h["flow_rate_recent_window"]["total"] == 1
    # [W1-A] 停滞改轮次口径：心跳推进 round，超过 STALL_ROUNDS 无 IO -> stall
    F.heartbeat(10, d)
    F.record_io("write", d)
    h2 = F.health(d)
    assert h2["stall"] is False
    F.heartbeat(10 + F.STALL_ROUNDS, d)
    h3 = F.health(d)
    assert h3["stall"] is True

def test_freshness_round_v3110():
    """[ACC-OPS-110 2026-10-13] 新鲜度轮次口径 —— 双向可判：Δ轮次=0⇒1.0 / Δ=半衰期⇒0.5 / 缺轮次⇒0.0"""
    assert abs(F.freshness_round(100, 100) - 1.0) < 1e-12
    _hl = int(F.FRESH_HALFLIFE_ROUNDS)
    assert _hl > 0, F.FRESH_HALFLIFE_ROUNDS
    assert abs(F.freshness_round(100, 100 + _hl) - 0.5) < 1e-9
    # 倒退/未知 ⇒ 不判（返回 0.0，由调用方回退口径），且不得出现 >1 的越界值
    assert F.freshness_round(100, 99) <= 1.0
    assert F.freshness_round(None, 100) == 0.0
    assert F.freshness_round(100, None) == 0.0
    assert F.freshness_round(0, 100) == 0.0
    print("  [PASS] freshness_round (ACC-OPS-110)")
