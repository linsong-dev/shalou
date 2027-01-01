<!-- A1_DELIVER_PRE: current Shalou skill is UTF-8 BOM + CRLF. -->
---
name: shalou
description: "Shalou · 流动的记忆 — v1.3.5 本地语义记忆引擎。固定 11 空间、三层腔、显式读写范围与可恢复迁移，零外部模型依赖。"
---

# Shalou · 流动的记忆

## 当前契约

- 行为规范：迭进/沙漏 **v1.3.5 十章（律令九章 + 持行·律令章）**。
- 插件/Python 包版本：`3.10.50`（当前缓存版本
  `3.10.50+codex.20270102030000`）。
- Python + numpy 本地运行，无外部模型、API Key 或网络依赖。
- SQLite 负责持久化；活动记忆和向量索引按空间加载后在内存检索。

## 固定 11 空间

Shalou 使用 **11 空间、三层腔**：

### 上腔（4）

- `raw_chat`
- `codex`
- `case_prototype`
- `anomaly_vault`

### 下腔（6）

- `rule`
- `pattern`
- `abstract`
- `trade`
- `goal`
- `verification`

### 第三腔（1）

- `engine_state`

`engine_state` 是机器状态文档，不进入语义向量检索；只通过专用状态 API
读写。`state` 与 `raw_file` 仅作为 legacy 迁移兼容空间，不属于上述
**11 空间**，也不是新的核心语义写入或读取目标。

## 显式读取范围

`core.retrieve(...)` 不再默认搜索所有历史空间。调用方必须给出明确空间，
或使用 `shalou.space_contract` 的内置用途档案：

| 用途 | 允许读取 |
|:--|:--|
| `pre_strategy` | `rule`、`pattern`、`trade`、`goal` |
| `constancy` | `codex`、`goal` |
| `verification` | 上腔 4 + 下腔 6 的认知空间 |
| `direction` | `raw_chat` |
| `attack7` | `rule`、`goal` |
| `shousan` | `pattern`、`case_prototype`、`codex`、`verification`、`goal` |
| `governor` | `rule`、`pattern`、`codex`、`goal` |
| `self_mirror` | `codex`、`anomaly_vault`、`rule`、`pattern`、`goal` |
| `seal` | 全部认知空间 |

第三腔 `engine_state` 与 legacy 空间不能传给语义检索接口。

## 独立使用

```python
from shalou.core import Shalou

core = Shalou(persist=False)
core.add_unit(
    text="发布前必须执行冻结制品校验",
    source="release-guide",
    space="codex",
)

hits = core.retrieve(
    "发布前校验",
    top_k=5,
    spaces=["codex"],
)
for unit, score in hits:
    print(score, unit.text)
core.close()
```

持久化模式：

```python
core = Shalou(persist=True, storage_path="./memory")
core.add_unit(text="示例记忆", source="guide", space="codex")
core.save()
core.close()
```

## 与迭进配合

迭进通过用途档案读取所需空间，不再进行无边界的全库语义搜索：

- 预策：读取执行所需的下腔知识；
- 恒常门：读取任务、进度与目标；
- 去伪存真/验证：读取允许的认知空间并保留独立裁决；
- 攻七：把经独立验证的结果写入 `verification`，再写 `pattern`；
- 守三：读取模式、案例、验证与目标以完成归因；
- 自照镜：读取行为、异常与规则信息校准方向；
- 收束：封存认知结果，第三腔只保存机器状态。

## Legacy 迁移

历史 `state` / `raw_file` 数据使用迁移工具处理：

```bash
python scripts/migrate_legacy_spaces.py --storage ./memory
python scripts/migrate_legacy_spaces.py --storage ./memory --apply
```

默认是 dry-run。正式迁移会先在线备份，再把完整 legacy 数据写入冷存并
替换为受控指针；过程幂等、可恢复，不把 legacy 数据重新放入语义检索。

## 验证

```bash
python -m pytest tests/shalou -q
```
