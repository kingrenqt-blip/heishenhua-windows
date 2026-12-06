# 阵法升级前先刻画 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 阵法升级前自动检查未刻画装备并先刻画，避免 `升级阵法#N` 因未刻画直接失败。

**Architecture:** 扩展 `parse_zhenfa` 识别 `我的阵法` 中的未刻画槽位/卦位；在 `zhenfa` routine 中先发 `我的阵法` 预检并补刻，再逐件升级；升级回复若出现 `尚未刻画，请先【刻画#N#X】`，补刻后重试该槽位一次。所有指令严格白名单化（槽位 1~10、卦位有限集合）。

**Tech Stack:** Python unittest，Mac 主目录与 Windows 仓库双端逐字同步，git main 提交推送，Mac 服务重启。

---

### Task 1: 解析未刻画阵法

**Files:**
- Modify: `wxmacro/scheduler.py` 中 `parse_zhenfa`
- Test: `tests/test_routines.py`

- [ ] **Step 1: 写失败测试**
  - `test_parse_zhenfa_marks_uncarved_pieces`：输入含 `精卫衔石链乾未刻画`，断言第 7 件 `carved=False, mark='乾', slot=7`。
  - `test_parse_zhenfa_carved_piece_stays_true`：含 `玄天珠坤12级`，断言 `carved=True`。

- [ ] **Step 2: 运行测试，确认失败**
  - `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m unittest tests.test_routines.TestSchedulerParser -v`（若测试类不存在，放入 `TestRoutines`）。

- [ ] **Step 3: 最小实现**
  - `parse_zhenfa` 输出 `pieces` 每项增加 `slot`、`carved`；正则先匹配已刻画 `...卦位 + 数字级`，再匹配 `...卦位 + 未刻画/尚未刻画/未激活`。

- [ ] **Step 4: 运行测试，确认通过**
  - 同上。

### Task 2: 升级前预检并补刻

**Files:**
- Modify: `wxmacro/scheduler.py` 中 `zhenfa` routine
- Test: `tests/test_routines.py`

- [ ] **Step 1: 写失败测试**
  - mock `_query_reply`：`我的阵法` 返回 7 未刻画，`刻画#7#乾` 返回成功，`升级阵法#7` 返回成功；断言发送顺序为 `我的阵法 → 刻画#7#乾 → 升级阵法#7`。

- [ ] **Step 2: 运行测试，确认失败**
  - 目标测试 FAIL。

- [ ] **Step 3: 最小实现**
  - routine 开始查询 `我的阵法`；对解析到的未刻画且槽位在升级列表内的装备，依次 `刻画#N#X`；之后继续升级。
  - 增加 `parse_zhenfa_carve_hint` 解析升级回复中的 `尚未刻画，请先【刻画#N#X】`。

- [ ] **Step 4: 运行测试，确认通过**
  - 目标测试 PASS。

### Task 3: 升级报错兜底补刻重试

**Files:**
- Modify: `wxmacro/scheduler.py` 中 `zhenfa` routine
- Test: `tests/test_routines.py`

- [ ] **Step 1: 写失败测试**
  - 第一次 `升级阵法#7` 返回未刻画提示，`刻画#7#乾` 返回成功，第二次 `升级阵法#7` 返回成功；断言重试一次且没有无限循环。

- [ ] **Step 2: 运行测试，确认失败**
  - 目标测试 FAIL。

- [ ] **Step 3: 最小实现**
  - 每个槽位升级最多重试 1 次；命中 carve hint 才补刻并重试；非法 hint 不发指令。

- [ ] **Step 4: 运行测试，确认通过**
  - 目标测试 PASS。

### Task 4: 双端同步与全量验证

**Files:**
- Modify: `wxmacro/scheduler.py`, `tests/test_routines.py`（Mac 与 Windows 双端）

- [ ] **Step 1: 同步双端文件并验证逐字一致**
  - 用 worktree 生成补丁，`patch --dry-run` 检查 Mac/Windows。

- [ ] **Step 2: 运行 Mac 全量测试**
  - `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m unittest discover -s tests -q`

- [ ] **Step 3: 运行 Windows 回归与双端一致性**
  - `../.venv/bin/python -m unittest tests.test_routines tests.test_mission tests.test_windows_smoke -q`

- [ ] **Step 4: 提交并推送 main**
  - commit message：`fix: 阵法升级前自动补刻未刻画装备`

- [ ] **Step 5: 重启 Mac 服务并确认健康**
  - `zsh 重启控制台.command`（必要时禁用沙箱保证常驻）。
