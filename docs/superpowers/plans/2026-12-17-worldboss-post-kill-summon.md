# 世界 Boss 击杀后召唤与跨群续战 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 本群世界 Boss 击杀后先发送一次「世界boss」，按真实回执原地续战或立即跨群续战。

**Architecture:** 在现有 `_run_worldboss_inner` 击杀分支中复用状态分类、冷却解析和轮换函数，不新增子系统。保留真实 `summon_at` 直到找到存活 Boss，并用 `TestWorldbossRoutine` 的 mock 回执驱动全部新增分支。

**Tech Stack:** Python 3、unittest、unittest.mock、YAML 配置、四端副本同步。

---

## 文件结构

- `windows/tests/test_routines.py`：先写击杀后三种回执、未知回执及冷却保存测试。
- `windows/wxmacro/scheduler.py`：修改击杀分支、轮换状态保存和命中存活后的状态清理。
- `wxmacro/scheduler.py`、`windows-lite/wxmacro/scheduler.py`、`mac-lite/wxmacro/scheduler.py`：同步相同逻辑片段，不覆盖 lite 授权代码。
- `tests/test_routines.py`、`windows-lite/tests/test_routines.py`、`mac-lite/tests/test_routines.py`：同步对应测试片段。
- 不修改 `config.yaml`，不触碰现有摘星、邪族和 `__pycache__` 未提交改动。

### Task 1: 用真实回执建立失败测试

**Files:**
- Modify: `windows/tests/test_routines.py`（`TestWorldbossRoutine`，约 2438–2520 行）

- [ ] **Step 1: 添加击杀后原地续战测试**

在 `TestWorldbossRoutine` 中加入以下两个测试；`BOSS_ALIVE_BLOB`、`BOSS_SUMMON_BLOB`、`BOSS_KILL_BLOB`、`BOSS_HIT_BLOB` 均为文件已有常量：

```python
    def test_kill_then_existing_boss_stays_and_attacks(self):
        first = "部落4~15本①群"
        old = dict(scheduler._GROUP_STATE)
        self.addCleanup(scheduler._GROUP_STATE.update, old)
        scheduler._GROUP_STATE.update(name=first, silent_since=time.time())
        out = self._run(wb=self._alive_state(ticks=1),
                        query_replies=(BOSS_ALIVE_BLOB,),
                        burst_blobs=(BOSS_KILL_BLOB, BOSS_HIT_BLOB))
        self.assertEqual(self.query_commands.count("世界boss"), 1)
        self.assertEqual(self.switched, [])
        self.assertEqual(self.bursts[-1], ["boss#a"])
        self.assertEqual(out["hp"], 9725030)
        self.assertTrue(self.state.data["worldboss"]["alive"])

    def test_kill_then_summon_success_stays_and_attacks(self):
        first = "部落4~15本①群"
        old = dict(scheduler._GROUP_STATE)
        self.addCleanup(scheduler._GROUP_STATE.update, old)
        scheduler._GROUP_STATE.update(name=first, silent_since=time.time())
        out = self._run(wb=self._alive_state(ticks=1),
                        query_replies=(BOSS_SUMMON_BLOB,),
                        burst_blobs=(BOSS_KILL_BLOB, BOSS_HIT_BLOB))
        self.assertEqual(self.query_commands.count("世界boss"), 1)
        self.assertEqual(self.switched, [])
        self.assertEqual(out["hp"], 9725030)
        self.assertFalse(self.state.data["worldboss"]["rotation_active"])
```

- [ ] **Step 2: 添加冷却切群、未知回执及无目标群测试**

继续在同类中加入：

```python
    def test_kill_then_cooldown_switches_group_and_preserves_retry(self):
        first = "部落4~15本①群"
        old = dict(scheduler._GROUP_STATE)
        self.addCleanup(scheduler._GROUP_STATE.update, old)
        scheduler._GROUP_STATE.update(name=first, silent_since=time.time())
        with mock.patch.object(scheduler.safety, "target_needles",
                               return_value=[first, "群2"]):
            out = self._run(wb=self._alive_state(ticks=1),
                            query_replies=("世界 BOSS 召唤冷却中，剩余 39分9秒",),
                            burst_blobs=(BOSS_KILL_BLOB, BOSS_HIT_BLOB))
        self.assertEqual(self.query_commands.count("世界boss"), 1)
        self.assertEqual(self.switched, ["群2"])
        self.assertEqual(self.bursts[-1], ["boss#a"])
        self.assertEqual(out["hp"], 9725030)

    def test_kill_then_unknown_reply_waits_without_switch(self):
        out = self._run(wb=self._alive_state(ticks=1),
                        query_replies=("无法识别的回执",),
                        burst_blob=BOSS_KILL_BLOB)
        self.assertEqual(out["probe"], "unclear")
        self.assertEqual(self.query_commands.count("世界boss"), 1)
        self.assertEqual(self.switched, [])
        self.assertIsNone(self.state.data["worldboss"]["alive"])

    def test_kill_then_cooldown_without_other_groups_keeps_summon_at(self):
        first = "部落4~15本①群"
        old = dict(scheduler._GROUP_STATE)
        self.addCleanup(scheduler._GROUP_STATE.update, old)
        scheduler._GROUP_STATE.update(name=first, silent_since=time.time())
        before = time.time()
        with mock.patch.object(scheduler.safety, "target_needles", return_value=[first]):
            self._run(wb=self._alive_state(ticks=1),
                      query_replies=("世界 BOSS 召唤冷却中，剩余 39分9秒",),
                      burst_blob=BOSS_KILL_BLOB)
        wb = self.state.data["worldboss"]
        self.assertEqual(self.switched, [])
        self.assertFalse(wb["alive"])
        self.assertIsNone(wb["dead_at"])
        self.assertGreaterEqual(wb["summon_at"], before + 39 * 60 + 9 + 5)
        self.assertLess(wb["summon_at"], time.time() + 39 * 60 + 9 + 6)

    def test_kill_then_dead_without_countdown_uses_fallback(self):
        first = "部落4~15本①群"
        old = dict(scheduler._GROUP_STATE)
        self.addCleanup(scheduler._GROUP_STATE.update, old)
        scheduler._GROUP_STATE.update(name=first, silent_since=time.time())
        before = time.time()
        with mock.patch.object(scheduler.safety, "target_needles", return_value=[first]):
            self._run(wb=self._alive_state(ticks=1),
                      query_replies=("每日魔王已消失",),
                      burst_blob=BOSS_KILL_BLOB)
        wb = self.state.data["worldboss"]
        self.assertFalse(wb["alive"])
        self.assertIsNone(wb["summon_at"])
        self.assertGreaterEqual(wb["dead_at"], before)
```

- [ ] **Step 3: 更新既有击杀轮换测试的输入和断言**

对 `test_kill_switches_next_group_and_attacks`、`test_kill_reply_with_beaten_wording_switches_group`、`test_rotation_rejection_moves_to_following_group`、`test_rotation_switch_failure_skips_group` 和 `test_rotation_exhausted_waits_without_summon` 的 `_run(...)` 调用加入：

```python
query_replies=("世界 BOSS 召唤冷却中，剩余 39分9秒",)
```

将 `test_rotation_rejection_moves_to_following_group` 末尾的：

```python
self.assertNotIn("世界boss", self.query_commands)
```

改为：

```python
self.assertEqual(self.query_commands.count("世界boss"), 1)
```

将最后一个测试重命名为 `test_rotation_exhausted_preserves_real_cooldown`，保留“各群均无存活”和轮换清理断言，把“不发世界boss”的断言改为：

```python
self.assertEqual(self.query_commands.count("世界boss"), 1)
self.assertIsNotNone(self.state.data["worldboss"]["summon_at"])
```

- [ ] **Step 4: 运行新增测试并确认旧代码失败**

Run:

```bash
cd windows
../.venv/bin/python -m unittest \
  tests.test_routines.TestWorldbossRoutine.test_kill_then_existing_boss_stays_and_attacks \
  tests.test_routines.TestWorldbossRoutine.test_kill_then_summon_success_stays_and_attacks \
  tests.test_routines.TestWorldbossRoutine.test_kill_then_cooldown_switches_group_and_preserves_retry \
  tests.test_routines.TestWorldbossRoutine.test_kill_then_unknown_reply_waits_without_switch \
  tests.test_routines.TestWorldbossRoutine.test_kill_then_cooldown_without_other_groups_keeps_summon_at \
  tests.test_routines.TestWorldbossRoutine.test_kill_then_dead_without_countdown_uses_fallback
```

Expected: 至少原地续战测试出现 `KeyError: 'hp'` 或切群断言失败；未知回执测试出现 `KeyError: 'probe'`。失败必须源于缺少新分支，而不是测试语法错误。

### Task 2: 实现击杀后召唤和冷却保持

**Files:**
- Modify: `windows/wxmacro/scheduler.py`（`_rotate_worldboss_group`、`_run_worldboss_inner`）

- [ ] **Step 1: 保留轮换期间的真实冷却**

把 `_rotate_worldboss_group` 中循环内的：

```python
        data.update(alive=True, dead_at=None, summon_at=None, group_retry=0,
                    rotation_active=True, rotation_queue=queue)
```

改为：

```python
        data.update(alive=True, group_retry=0,
                    rotation_active=True, rotation_queue=queue)
```

把轮换结束处的：

```python
    data.update(alive=False, dead_at=now, summon_at=None, group_retry=0,
                rotation_active=False, rotation_queue=[])
```

改为：

```python
    data.update(alive=False, group_retry=0,
                rotation_active=False, rotation_queue=[])
    if not data.get("summon_at"):
        data["dead_at"] = now
```

- [ ] **Step 2: 替换击杀后直接切群的旧分支**

将 `if hit and hit.get("status") == "dead":` 整段替换为：

```python
        if hit and hit.get("status") == "dead":
            # 2026-12-17：本群击杀后先原地发一次「世界boss」。已有/新召唤 Boss
            # 就原地续打；明确召唤冷却才跨群用技能寻找其他存活 Boss。
            _mark_boss_group(data)
            current = data.get("boss_group") or _current_group_name()
            data.update(alive=False, group_retry=0, dead_at=now, summon_at=None,
                        rotation_active=False, rotation_queue=[],
                        last_summon_try=now)
            state.save()
            record(cfg, "worldboss_killed", group=current)
            summon_blob = _query_reply(
                cfg, win, scale, "世界boss",
                accept=lambda b: any(k in b for k in
                                     ("boss", "魔王", "击杀", "冷却", "召唤", "进行中")),
                timeout=20, changed=False)
            summon_status = classify_boss_status(summon_blob or "")
            record(cfg, "worldboss_probe", status=summon_status,
                   trigger="post_kill", raw=(summon_blob or "")[:300])
            if summon_status == "alive":
                data.update(alive=True, dead_at=None, summon_at=None, ticks=0,
                            unclear_streak=0, group_retry=0,
                            rotation_active=False, rotation_queue=[])
                _mark_boss_group(data)
                state.save()
                return _run_worldboss(cfg, win, scale, state)
            if summon_status == "dead":
                left = parse_boss_summon_left(summon_blob or "")
                data["rotation_active"] = True
                data["rotation_queue"] = _worldboss_rotation_targets(cfg, current)
                if left is not None:
                    data["dead_at"] = None
                    data["summon_at"] = now + left + 5
                state.save()
                return _rotate_worldboss_group(cfg, win, scale, state, data, now,
                                               reason="post_kill_cooldown")
            data["alive"] = None
            state.save()
            return {"status": "sent", "probe": "unclear",
                    "why": "击杀后召唤回复读不到状态，下轮重探"}
```

- [ ] **Step 3: 找到存活 Boss 后清掉旧死亡和冷却状态**

把 `if hit and hit.get("status") == "alive":` 分支开头的状态清理改为：

```python
        if hit and hit.get("status") == "alive":
            data["group_retry"] = 0
            data["rotation_active"] = False
            data["rotation_queue"] = []
            data["dead_at"] = None
            data["summon_at"] = None
            _mark_boss_group(data)
```

- [ ] **Step 4: 运行世界 Boss 测试**

Run:

```bash
cd windows
../.venv/bin/python -m unittest tests.test_routines.TestWorldbossRoutine
```

Expected: 全部通过；若既有测试仍期待“击杀后不查询直接切群”，只按 Task 1 已明确的新规则修正对应 fixture，不放宽其他断言。

- [ ] **Step 5: 提交 Windows 端逻辑和测试**

`scheduler.py` 和 `tests/test_routines.py` 已含其他会话的未提交摘星改动，因此计划文档整文件暂存，代码和测试用交互式分块暂存；只接受本次世界 Boss hunks，拒绝摘星、邪族及其他 hunks：

```bash
cd windows
git add -- docs/superpowers/plans/2026-12-17-worldboss-post-kill-summon.md
git add -p -- wxmacro/scheduler.py tests/test_routines.py
git diff --cached
git commit -m "feat(worldboss): 击杀后先召唤，冷却时切群续战"
```

`git diff --cached` 必须只显示计划文档和本次世界 Boss 改动；发现无关改动时先 `git restore --staged <path>` 再重新分块暂存，不得直接提交。

### Task 3: 四端同步与完整验证

**Files:**
- Modify: `wxmacro/scheduler.py`
- Modify: `windows-lite/wxmacro/scheduler.py`
- Modify: `mac-lite/wxmacro/scheduler.py`
- Modify: `tests/test_routines.py`
- Modify: `windows-lite/tests/test_routines.py`
- Modify: `mac-lite/tests/test_routines.py`

- [ ] **Step 1: 同步相同逻辑片段**

Mac 主版与 Windows 主版的调度器当前一致，可将 Windows 文件同步到 Mac 主版：

```bash
cp windows/wxmacro/scheduler.py wxmacro/scheduler.py
cp windows/tests/test_routines.py tests/test_routines.py
```

对 `windows-lite` 和 `mac-lite` 只用编辑器应用 Task 2 的三个精确替换及 Task 1 的测试替换；禁止整文件覆盖 lite 的 `scheduler.py`、`webui.py` 或授权模块。

- [ ] **Step 2: 检查四端目标代码一致且未破坏 lite 授权**

Run:

```bash
python3 -m py_compile wxmacro/scheduler.py windows/wxmacro/scheduler.py \
  windows-lite/wxmacro/scheduler.py mac-lite/wxmacro/scheduler.py
cmp wxmacro/scheduler.py windows/wxmacro/scheduler.py
cmp windows-lite/wxmacro/scheduler.py mac-lite/wxmacro/scheduler.py
```

Expected: `py_compile` 无输出且退出 0；两条 `cmp` 无输出且退出 0。

- [ ] **Step 3: 分别运行四端世界 Boss 测试**

Run:

```bash
.venv/bin/python -m unittest tests.test_routines.TestWorldbossRoutine
(cd windows && ../.venv/bin/python -m unittest tests.test_routines.TestWorldbossRoutine)
(cd windows-lite && ../.venv/bin/python -m unittest tests.test_routines.TestWorldbossRoutine)
(cd mac-lite && .venv/bin/python -m unittest tests.test_routines.TestWorldbossRoutine)
```

Expected: 四端均 `OK`。

- [ ] **Step 4: 运行完整 routine 与 lite 授权回归**

Run:

```bash
.venv/bin/python -m unittest tests.test_routines
(cd windows && ../.venv/bin/python -m unittest tests.test_routines)
(cd windows-lite && ../.venv/bin/python -m unittest tests.test_routines tests.test_license)
(cd mac-lite && .venv/bin/python -m unittest tests.test_routines tests.test_license)
```

Expected: 世界 Boss 新增用例及授权用例全部通过；若出现失败，先与改动前基线对比，只修复本次引入的问题，不顺带改无关旧失败。

- [ ] **Step 5: 检查最终差异并提交推送**

Run:

```bash
cd windows
git status --short
git diff --check
git diff --cached
git push origin main
```

Expected: 提交只包含已审阅的设计、计划和本次世界 Boss 代码/测试；推送成功。随后记录提交号与测试结果，不声称已在真实群聊发送指令，除非另行完成运行服务重启和页面/日志验证。
