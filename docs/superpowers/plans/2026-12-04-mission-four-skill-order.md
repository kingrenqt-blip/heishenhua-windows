# 秘境四技能 a/q/w/e 顺序 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将秘境战斗技能优先级改为 `a → q → w → e`，保留冷却跳过、免费 a 兜底和四次出手后重查。

**Architecture:** 保留现有 `Mission.fight()` 战斗状态机，只调整 `SKILL_ORDER` 和本轮已用技能标记。Mac 与 Windows 的 `wxmacro/mission.py` 做相同修改，测试在 Mac 工作区的 `tests/test_mission.py` 中维护。

**Tech Stack:** Python 3、unittest、YAML（本次无需改配置）

---

### Task 1: 添加四技能顺序回归测试

**Files:**
- Modify: `/Users/renqiangtang/Documents/黑神话/wechat-macro/tests/test_mission.py`（`TestKillTaskChain`）

- [ ] **Step 1: 写入失败测试**

在 `test_requery_skill_board_after_four_uses` 前加入：

```python
    def test_all_ready_skills_follow_aqwe_order(self):
        m, sent, boards = self._mk(["秘境战斗未结束"] * 4)
        m.fight(max_hits=4)
        skills = [s for s in sent if s.startswith("秘境#")]
        self.assertEqual(skills, ["秘境#a", "秘境#q", "秘境#w", "秘境#e"])
```

- [ ] **Step 2: 验证旧代码失败**

Run: `./.venv/bin/python -m unittest tests.test_mission.TestKillTaskChain.test_all_ready_skills_follow_aqwe_order`
Working directory: `/Users/renqiangtang/Documents/黑神话/wechat-macro`
Expected: FAIL，旧顺序为 `秘境#e、秘境#w、秘境#q、秘境#a`。

### Task 2: 最小修改双端技能选择

**Files:**
- Modify: `/Users/renqiangtang/Documents/黑神话/wechat-macro/wxmacro/mission.py:53`
- Modify: `/Users/renqiangtang/Documents/黑神话/wechat-macro/wxmacro/mission.py:2608`
- Modify: `/Users/renqiangtang/Documents/黑神话/wechat-macro/windows/wxmacro/mission.py:53`
- Modify: `/Users/renqiangtang/Documents/黑神话/wechat-macro/windows/wxmacro/mission.py:2608`

- [ ] **Step 1: 修改双端技能顺序**

两端统一改为：

```python
SKILL_ORDER = ("a", "q", "w", "e")
```

`pick_skill()` 保持现有结构：

```python
def pick_skill(ready):
    for key in SKILL_ORDER:
        if ready.get(key):
            return key
    return "a"  # 神威斩免费兜底
```

- [ ] **Step 2: 让 a 也参与本轮已用标记**

将两端 `fight()` 中的：

```python
            if key != "a":
                ready[key] = False
```

改为：

```python
            # a 也标记本轮已用，否则永远优先 a，轮不到 q/w/e；
            # 全部不可用或冷却时 pick_skill 仍保留免费 a 兜底。
            ready[key] = False
```

- [ ] **Step 3: 验证目标测试通过**

Run: `./.venv/bin/python -m unittest tests.test_mission.TestKillTaskChain`
Working directory: `/Users/renqiangtang/Documents/黑神话/wechat-macro`
Expected: `TestKillTaskChain` 全部 OK，包括四次出手后重查技能面板。

### Task 3: 回归、双端一致性与提交

**Files:**
- Test: `/Users/renqiangtang/Documents/黑神话/wechat-macro/tests/test_mission.py`
- Verify: Mac/Windows 两份 `wxmacro/mission.py`

- [ ] **Step 1: 检查双端逐字一致**

Run: `cmp -s "/Users/renqiangtang/Documents/黑神话/wechat-macro/wxmacro/mission.py" "/Users/renqiangtang/Documents/黑神话/wechat-macro/windows/wxmacro/mission.py"`
Expected: exit code 0。

- [ ] **Step 2: 运行秘境与全量测试**

Run: `./.venv/bin/python -m unittest tests/test_mission.py`
Expected: 全部 OK（仅既有 skip）。

Run: `./.venv/bin/python -m unittest discover -s tests -p 'test_*.py'`
Expected: 全部 OK（仅既有 skip）。

- [ ] **Step 3: 检查差异并提交推送**

在 `/Users/renqiangtang/Documents/黑神话/wechat-macro/windows` 运行：

```bash
git diff --check
git add wxmacro/mission.py
git commit -m "fix: 调整秘境四技能出手顺序"
git push origin main
```

Expected: 只提交 `wxmacro/mission.py` 源码；测试文件位于 Mac 工作区，不属于该仓库。Mac 端不代为重启，由用户手动启动后生效。
