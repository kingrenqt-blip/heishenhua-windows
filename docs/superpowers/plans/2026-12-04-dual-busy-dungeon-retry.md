# 双修占用时副本挂机与台账优先 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 打怪/合欢执行前以共享台账校准次数；双修被拒后自己必定回副本挂机，并仅对这类副本每 30 分钟退出重试双修。

**Architecture:** 沿用 `wxmacro/scheduler.py` 的单一双修/副本状态机与 `dual_dungeon.busy_enter` 标记，不新增持久化状态。打怪共享计数与现有合欢共享计数一样和本地取大值；普通任务副本维持原完成规则，busy 副本用 30 分钟门槛独立控制重试。

**Tech Stack:** Python 3、unittest、现有 `ledgerdb` SQLite 台账、YAML 配置；Mac 根目录与 `windows/` 镜像保持逐字一致。

---

## 文件结构

Tasks 1–3 以 `windows/` 为工作目录和 Git 仓库，直接修改并测试其中的文件；Task 4 再同步到 Mac 根目录。

- 修改 `windows/wxmacro/scheduler.py`：共享打怪计数、任务入口预检、双修被拒回副本、busy 副本 30 分钟重试。
- 修改 `windows/tests/test_routines.py`：更新旧行为断言，增加台账、重试边界与冷却回归测试。
- 同步 `wxmacro/scheduler.py` 与 `tests/test_routines.py`：最终与 Windows 对应文件逐字一致。
- 不修改无关的 `windows/wxmacro/mission.py`；当前 Windows 工作区已有该文件的未提交改动，提交时不得带入。

### Task 1: 共享台账预检

**Files:**
- Modify: `wxmacro/scheduler.py`（`_run_routine`、`_dd_daguai_done`、`_dd_hehuan_done`）
- Test: `tests/test_routines.py`

- [ ] **Step 1: 写共享计数与任务入口失败测试**

在 `TestDualDungeonLedger` 增加打怪共享值回填、共享值不回退本地的测试；在 `TestRoutines` 增加两项共享次数满额时 daguai 入口直接委托状态机的测试。核心断言如下：

```python
def test_daguai_shared_counter_backfills_and_never_lowers_local(self):
    day = datetime.now().strftime("%Y-%m-%d")
    self._counter("daguai", 8)
    self.state.data["daily_tasks"] = {"daguai": {day: 2}}
    self.assertEqual(scheduler._daguai_recorded_count(
        self.cfg, self.state, day), 8)
    self.assertEqual(self.state.task_sent_today("daguai"), 8)

    self.state.data["daily_tasks"] = {"daguai": {day: 6}}
    self._counter("daguai", 3)
    self.assertEqual(scheduler._daguai_recorded_count(
        self.cfg, self.state, day), 6)


def test_daguai_preflight_uses_shared_completed_counters(self):
    day = datetime.now().strftime("%Y-%m-%d")
    self.state.data["daily_tasks"] = {"daguai": {day: 0}}
    self.state.data["hehuan_day"] = {"date": day, "summons": 0}
    with mock.patch.object(scheduler, "_daguai_recorded_count", return_value=8), \
         mock.patch.object(scheduler, "_hehuan_recorded_summons", return_value=5), \
         mock.patch.object(scheduler, "_run_dual_dungeon",
                           return_value={"status": "sent", "why": "双修"} ) as dual:
        out = scheduler._run_routine(
            self.cfg, object(), 2.0, "daguai", self.state,
            {"name": "daguai", "routine": "daguai"})
    self.assertEqual(out["status"], "sent")
    dual.assert_called_once()
    self.assertIn("台账", out["why"])
```

- [ ] **Step 2: 运行测试并确认旧代码失败**

Run: `python3 -m unittest tests.test_routines.TestDualDungeonLedger.test_daguai_shared_counter_backfills_and_never_lowers_local tests.test_routines.TestRoutines.test_daguai_preflight_uses_shared_completed_counters -v`

Expected: FAIL，原因是 `_daguai_recorded_count` 不存在，且 daguai 仍进入原打怪流程。

- [ ] **Step 3: 实现共享打怪计数、合欢真实次数判定和入口预检**

在 `_dd_daguai_done` 前新增：

```python
def _daguai_recorded_count(cfg, state, day):
    local = state.task_sent_today("daguai")
    cap = _task_daily_cap(cfg, "daguai", 8)
    inst = _instance_name(cfg) or state.data.get("instance_name")
    if not inst:
        return local
    rows = ledgerdb.counters(
        cfg, "daguai", datetime.strptime(day, "%Y-%m-%d"))
    shared = 0
    if rows:
        shared = max(r["count"] for r in rows
                     if r["key"] == _counter_key(cfg, inst, "daguai", day))
    if shared < cap:
        for key in ("hehuan_daguai", "double_daguai"):
            for r in ledgerdb.counters(
                    cfg, key, datetime.strptime(day, "%Y-%m-%d")):
                if r["key"] == _counter_key(cfg, inst, key, day):
                    shared = max(shared, r["count"])
    count = max(local, shared)
    if count != local:
        tasks = state.data.setdefault("daily_tasks", {})
        per_day = tasks.setdefault("daguai", {})
        per_day[day] = count
        state.save()
    return count
```

让完成判定使用共享真实次数：

```python
def _dd_daguai_done(cfg, state):
    return _daguai_recorded_count(
        cfg, state, datetime.now().strftime("%Y-%m-%d")) >= _task_daily_cap(
            cfg, "daguai", 8)


def _dd_hehuan_done(cfg, state):
    if state.data.get("hehuan_day_stop", {}).get("date") == datetime.now().strftime("%Y-%m-%d"):
        return True
    if state.data.get("hehuan_boss_alive"):
        return False
    return _hehuan_recorded_summons(cfg, state) >= _task_daily_cap(
        cfg, "hehuan_mozhu", 5)
```

在 `_run_routine` 取得 `state` 后、进入任何打怪/合欢具体流程前插入：

```python
if kind in ("daguai", "hehuan") and state is not None:
    if _dd_daguai_done(cfg, state) and _dd_hehuan_done(cfg, state):
        out = _run_dual_dungeon(cfg, win, scale, state)
        out["why"] = "台账打怪8/8、合欢5/5已完成；" + out.get("why", "")
        return out
```

- [ ] **Step 4: 跑相关测试并提交**

Run: `python3 -m unittest tests.test_routines.TestDualDungeonLedger tests.test_routines.TestRoutines -v`

Expected: PASS；原有未满 12 小时保护、存活 Boss 收尾和任务未完成副本测试不回归。

```bash
git add wxmacro/scheduler.py tests/test_routines.py
git commit -m "fix: 副本任务前按共享台账校准完成次数"
git push origin main
```

### Task 2: 双修被拒统一重新进入副本

**Files:**
- Modify: `wxmacro/scheduler.py`（`_run_dual_dungeon` 的 mode none、dual、dungeon 分支）
- Test: `tests/test_routines.py`

- [ ] **Step 1: 更新旧「只等双修」测试为失败的新行为断言**

将 `test_status_none_but_busy_only_duals_when_tasks_done` 改为断言重新进副本：

```python
self.assertEqual(out["phase"], "dungeon")
self.assertEqual(sent, ["双修", "结束副本", "开始副本", "进入副本#10"])
self.assertTrue(self.state.data["dual_dungeon"].get("busy_enter"))
```

将 `test_dual_12h_redual_rejected_never_enters_when_tasks_done` 改为：

```python
self.assertEqual(out["status"], "sent")
self.assertEqual(out["phase"], "dungeon")
self.assertEqual(sent, ["结束双修", "双修", "结束副本", "开始副本", "进入副本#10"])
self.assertTrue(self.state.data["dual_dungeon"].get("busy_enter"))
```

新增普通任务副本两项完成后双修被拒的测试，使用 `_seed_dd("dungeon", 2 * 3600, daguai_today=8, hehuan_today=5)` 且不设 `busy_enter`，期望：

```python
self.assertEqual(sent, ["结束副本", "双修", "结束副本", "开始副本", "进入副本#10"])
self.assertEqual(out["phase"], "dungeon")
self.assertTrue(self.state.data["dual_dungeon"]["busy_enter"])
```

- [ ] **Step 2: 运行更新后的三个测试并确认失败**

Run: `python3 -m unittest tests.test_routines.TestRoutines.test_status_none_but_busy_only_duals_when_tasks_done tests.test_routines.TestRoutines.test_dual_12h_redual_rejected_never_enters_when_tasks_done tests.test_routines.TestRoutines.test_dungeon_tasks_done_busy_rejected_reenters -v`

Expected: FAIL；旧分支只修改 phase 或继续等待，没有发送「开始副本 / 进入副本」。

- [ ] **Step 3: 删除「只等双修」分支并复用现有进场步骤**

mode none 的 busy 回执不再区分 `tasks_done`，统一走现有：

```python
steps.append(_dd_step(win, "结束副本"))
steps.append(_dd_step(win, "开始副本"))
level = _dd_learn_level(cfg, win, scale)
layer = _dd_layer(cfg, level)
out = _dd_enter_and_level_up(cfg, win, scale, layer, level)
steps.extend(out["steps"])
layer = out["layer"]
_dd_transition(state, "dungeon", now, busy_enter=True)
```

`dual + tasks_done` 和 `dungeon + tasks_done` 的 busy 回执也执行同一组指令，并返回：

```python
return {"status": "sent", "steps": steps, "phase": "dungeon", "level": level,
        "layer": layer, "why": "双修被拒（对方副本占用），已回副本挂机，30分钟后重试"}
```

只有非 busy 的双修回执才走原「继续等下一轮双修」分支。不要修改未满 12 小时保护或普通任务未完成时进副本的逻辑。

- [ ] **Step 4: 跑状态机测试并提交**

Run: `python3 -m unittest tests.test_routines.TestRoutines -v`

Expected: PASS；所有「对方副本占用」场景均实际回副本，不再出现 phase 标为 dual/dungeon 但游戏无状态的假等待。

```bash
git add wxmacro/scheduler.py tests/test_routines.py
git commit -m "fix: 双修被副本占用时统一回副本挂机"
git push origin main
```

### Task 3: busy 副本 30 分钟重试

**Files:**
- Modify: `wxmacro/scheduler.py`（DD 常量与 `_run_dual_dungeon` dungeon 分支）
- Test: `tests/test_routines.py`

- [ ] **Step 1: 增加 29/30 分钟和普通副本隔离测试**

增加以下场景：

```python
def test_busy_dungeon_waits_30_minutes_even_when_tasks_done(self):
    self._seed_dd("dungeon", 29 * 60, daguai_today=8, hehuan_today=5)
    self.state.data["dual_dungeon"]["busy_enter"] = True
    self.state.save()
    out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_SHORT,))
    self.assertEqual(out["status"], "skipped")
    self.assertEqual(sent, [])
    self.assertIn("30分钟", out["why"])


def test_busy_dungeon_retries_dual_after_30_minutes_with_tasks_left(self):
    self._seed_dd("dungeon", 30 * 60, daguai_today=3, hehuan_today=5)
    self.state.data["dual_dungeon"]["busy_enter"] = True
    self.state.save()
    out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_SHORT,))
    self.assertEqual(out["status"], "sent")
    self.assertEqual(out["phase"], "dual")
    self.assertEqual(sent, ["结束副本", "双修"])
```

将 `test_busy_entered_dungeon_only_duals_when_tasks_done` 改成 30 分钟重试仍被拒后立即重进副本，期望指令为 `结束副本 → 双修 → 结束副本 → 开始副本 → 进入副本#10`，并断言 `started_at` 已重置、`busy_enter=True`。保留普通副本任务未完成时 30 分钟不结束的既有测试。

- [ ] **Step 2: 运行边界测试并确认失败**

Run: `python3 -m unittest tests.test_routines.TestRoutines.test_busy_dungeon_waits_30_minutes_even_when_tasks_done tests.test_routines.TestRoutines.test_busy_dungeon_retries_dual_after_30_minutes_with_tasks_left tests.test_routines.TestRoutines.test_busy_entered_dungeon_only_duals_when_tasks_done -v`

Expected: FAIL；旧逻辑可能提前因 tasks_done 退出、任务未满时一直等 12 小时，或重试失败后不重新进场。

- [ ] **Step 3: 增加重试常量并重排 dungeon 分支优先级**

在 DD 常量旁增加：

```python
DD_BUSY_RETRY_SEC = 30 * 60
```

在 dungeon 分支用以下判定替代原 busy/tasks/full 拦截顺序：

```python
retry_busy = bool(dd_now.busy_enter and elapsed >= DD_BUSY_RETRY_SEC)
if dd_now.busy_enter and not retry_busy:
    return {"status": "skipped", "steps": steps, "phase": "dungeon",
            "why": "双修占用后的副本挂机未满30分钟，继续挂机"}
if not (full or tasks_done or retry_busy):
    return {"status": "skipped", "steps": steps, "phase": "dungeon",
            "why": "打怪/合欢未做完且副本未满 12h，继续探索"}
```

保留原 12 小时续挂分支的全部分支体，只把该分支条件改为：

```python
if full and not tasks_done and not retry_busy:
```

随后统一执行「结束副本→双修」；若 `retry_busy` 且再次 busy，则按 Task 2 重新进副本。成功时使用：

```python
_dd_transition(state, "dual", now, busy_enter=False)
```

失败重进时使用：

```python
_dd_transition(state, "dungeon", now, busy_enter=True)
```

busy 冷却期间不得被 `tasks_done` 绕过；普通 `busy_enter=False` 副本不得因 `retry_busy` 触发。

- [ ] **Step 4: 跑状态机与台账测试并提交**

Run: `python3 -m unittest tests.test_routines.TestRoutines tests.test_routines.TestDualDungeonLedger -v`

Expected: PASS；29 分钟无动作，30 分钟尝试，失败重进并重计时，普通任务副本行为不变。

```bash
git add wxmacro/scheduler.py tests/test_routines.py
git commit -m "feat: 双修占用副本每30分钟退出重试"
git push origin main
```

### Task 4: 双端同步与全量验证

**Files:**
- Sync: `windows/wxmacro/scheduler.py` → `wxmacro/scheduler.py`
- Sync: `windows/tests/test_routines.py` → `tests/test_routines.py`
- Verify: `windows/docs/superpowers/specs/2026-12-04-dual-busy-dungeon-retry-design.md`

- [ ] **Step 1: 同步并逐字比较**

将 Windows 两个修改文件复制到 Mac 对应路径，然后从 Mac 根目录运行：

```bash
cmp wxmacro/scheduler.py windows/wxmacro/scheduler.py
cmp tests/test_routines.py windows/tests/test_routines.py
```

Expected: 两个命令均无输出、退出码为 0。不得覆盖或提交 Windows 已有的无关 `wxmacro/mission.py` 改动。

- [ ] **Step 2: 在 Windows 副本运行目标测试**

Run: `python3 -m unittest tests.test_routines.TestRoutines tests.test_routines.TestDualDungeonLedger -v`（cwd 为 `windows/`）

Expected: PASS，结果数量与 Mac 对应测试一致。

- [ ] **Step 3: 运行 Mac 全量测试**

Run: `python3 -m unittest discover -s tests -p 'test_*.py'`

Expected: 全部 PASS；若有失败，先判断是否由本改动引起，只修复本改动回归，不夹带无关重构。

- [ ] **Step 4: 检查差异、提交并推送最终同步**

```bash
git -C windows status --short
git -C windows diff --check
git -C windows diff origin/main...HEAD -- wxmacro/scheduler.py tests/test_routines.py
```

Expected: 差异只包含本设计相关改动；`mission.py` 保持未暂存。若 Tasks 1–3 已在 Windows 仓库逐步提交，本步只提交双端同步产生的剩余差异；没有剩余差异则不创建空提交。最后：

```bash
git -C windows push origin main
git -C windows status --short
```

Expected: main 与 origin/main 同步；只剩用户或其他任务已有的无关 `mission.py` 修改（若仍存在）。
