# 批次计划循环影子跑（2026-11-18）

> 目的：用 notes-hap 已收口的两个真实批次（A2、B）验证批次计划状态机，不新开批次会话、不改产品代码。结论只证明“计划表的下一步判断”成立，不替代真实批次验收。

## 输入

| 批次 | 07 账本 | 计数 |
|---|---|---|
| A2 | `notes-hap/docs/验收/verity/2026-11-16-V1.2回归A2-启动导航列表/07-验收回归清单.md` | 通过 42 / 未覆盖 19 |
| B | `notes-hap/docs/验收/verity/2026-11-16-V1.2回归B-编辑搜索标签/07-验收回归清单.md` | 通过 61 / 未覆盖 7 |

## 计划与逐步结果

计划：`A2:regression → B:regression → C:release`，欠账在主线跑完后自动要求补复测批。

1. A2 收口（19 项欠账）→ `next` 返回 `dispatch B`，没有停在“A2 未交付”。
2. B 收口（7 项欠账）→ `next` 返回 `plan_retest`，列出 26 个欠账 ID。
3. `add R:retest` → `next` 返回 `dispatch R`。
4. R 收口并清空 26 项欠账 → `next` 返回 `dispatch C`（发布批）。

## 读数

```text
A2 closed: 42 pass / 0 fail / 19 uncovered
next after A2: {"action": "dispatch", "batch": "B", "type": "regression"}
B closed: 61 pass / 0 fail / 7 uncovered
next after B: {"action": "plan_retest", "ids": [26 项]}
add R:retest -> {"action": "dispatch", "batch": "R", "type": "retest"}
R closed (cleared 26 debt) -> {"action": "dispatch", "batch": "C", "type": "release"}
```

## 结论

- 影子跑覆盖 2 个真实批次，计划表在“有欠账”时继续主线、主线跑完后补复测批，没有误停。
- 未覆盖项没有变成通过；发布批仍在等复测清零后派发。
- 未做：真实新会话批次、真实设备取证、发布批收口。这部分留到 notes-hap 接入后的无人值守链路。
