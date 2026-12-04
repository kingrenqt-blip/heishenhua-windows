# 独立台账与等待双修 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 本号打怪 8 次、合欢 5 次后立即结束副本并进入持久化 `waiting_dual`，只按本号游戏状态补结束副本或尝试双修，确认双修中后才解除等待；其他任务继续。

**Architecture:** 在现有 `dual_dungeon` 状态字典中增加布尔字段，不新增任务锁或跨账号依赖。开发在干净 detached worktree 完成，避免混入主工作区其他会话的调试改动；最终仅以补丁方式同步 Mac 与 Windows 的 `scheduler.py` 和 `test_routines.py`。

**Tech Stack:** Python 标准库、现有 `safety.State`、unittest、Git worktree/patch。

---

## 文件与隔离边界

- 开发 worktree：`/Users/renqiangtang/Documents/黑神话/dual-wait-worktree`
- 修改：`wxmacro/scheduler.py` 的 `_dd_state`、`_dd_transition`、`_dd_sync_observation`、`_run_dual_dungeon`。
- 修改：`tests/test_routines.py` 的 `TestEffectiveTasks` 与 `TestRoutines`。
- 不修改配置、控制台、秘境模块或其他任务文件。
- 不对主工作区执行 `git reset`、`git checkout`、`git restore` 或整文件覆盖。

### Task 0: 建立干净开发 worktree

- [ ] **Step 1: 创建 worktree**

```bash
git -C "/Users/renqiangtang/Documents/黑神话/wechat-macro/windows" fetch origin main
git -C "/Users/renqiangtang/Documents/黑神话/wechat-macro/windows" worktree add --detach "/Users/renqiangtang/Documents/黑神话/dual-wait-worktree" origin/main
```

Expected: worktree 创建成功；`git -C /Users/renqiangtang/Documents/黑神话/dual-wait-worktree status --short` 无输出。

- [ ] **Step 2: 确认基线测试**

```bash
cd "/Users/renqiangtang/Documents/黑神话/dual-wait-worktree"
PYTHONDONTWRITEBYTECODE=1 ../wechat-macro/.venv/bin/python -m unittest tests.test_routines.TestRoutines tests.test_routines.TestEffectiveTasks -q
```

Expected: 基线测试 `OK`。若失败，先确认 worktree 基于最新 `origin/main`，不得借本功能修改无关失败。

### Task 1: 持久化 waiting_dual 字段及状态确认规则

**Files:**
- Modify: `dual-wait-worktree/wxmacro/scheduler.py`
- Modify: `dual-wait-worktree/tests/test_routines.py`

- [ ] **Step 1: 添加失败测试**

在 `TestRoutines` 中加入：

```python
    def test_waiting_dual_survives_same_phase_and_restart(self):
        now = time.time()
        self._seed_dd("dungeon", 3600, daguai_today=8, hehuan_today=5)
        scheduler._dd_transition(self.state, "dungeon", now, waiting_dual=True)
        scheduler._dd_transition(self.state, "dungeon", now)
        self.assertTrue(self.state.data["dual_dungeon"].get("waiting_dual"))
        reloaded = safety.State(self.cfg)
        self.assertTrue(reloaded.data["dual_dungeon"].get("waiting_dual"))

    def test_waiting_dual_survives_non_dual_drift(self):
        now = time.time()
        self._seed_dd("dual", 3600, daguai_today=8, hehuan_today=5)
        scheduler._dd_transition(self.state, "dual", now - 3600, waiting_dual=True)
        scheduler._dd_sync_observation(
            self.state, {"mode": "dungeon", "minutes": 30}, now)
        dd = self.state.data["dual_dungeon"]
        self.assertEqual(dd["phase"], "dungeon")
        self.assertTrue(dd["waiting_dual"])

    def test_waiting_dual_clears_only_on_game_dual_observation(self):
        now = time.time()
        self._seed_dd("dungeon", 3600, daguai_today=8, hehuan_today=5)
        scheduler._dd_transition(self.state, "dungeon", now - 3600, waiting_dual=True)
        scheduler._dd_sync_observation(
            self.state, {"mode": "dual", "minutes": 30}, now)
        dd = self.state.data["dual_dungeon"]
        self.assertEqual(dd["phase"], "dual")
        self.assertFalse(dd["waiting_dual"])
        self.assertEqual(dd["started_at"], now - 1800)
```

- [ ] **Step 2: 运行并确认失败**

```bash
cd "/Users/renqiangtang/Documents/黑神话/dual-wait-worktree"
PYTHONDONTWRITEBYTECODE=1 ../wechat-macro/.venv/bin/python -m unittest \
  tests.test_routines.TestRoutines.test_waiting_dual_survives_same_phase_and_restart \
  tests.test_routines.TestRoutines.test_waiting_dual_survives_non_dual_drift \
  tests.test_routines.TestRoutines.test_waiting_dual_clears_only_on_game_dual_observation -v
```

Expected: `_dd_transition()` 尚无 `waiting_dual` 参数，测试失败。

- [ ] **Step 3: 扩展状态保存函数**

将 `_dd_transition` 完整签名与字段处理改为：

```python
def _dd_transition(state, phase, started_at, busy_enter=None, busy_dual_tried=None,
                   waiting_dual=None):
    """写状态机；同 phase 默认沿用等待标记，普通换 phase 默认清除。"""
    dd = state.data.get("dual_dungeon") or {}
    prev_phase = dd.get("phase")
    if busy_enter is None:
        busy_enter = bool(dd.get("busy_enter")) if phase == dd.get("phase") else False
    if busy_dual_tried is None:
        busy_dual_tried = (bool(dd.get("busy_dual_tried"))
                           if phase == prev_phase else False)
    if waiting_dual is None:
        waiting_dual = (bool(dd.get("waiting_dual"))
                        if phase == prev_phase else False)
    changed_at = dd.get("changed_at") or 0
    if phase != prev_phase:
        changed_at = time.time()
    state.data["dual_dungeon"] = {
        "phase": phase, "started_at": float(started_at),
        "busy_enter": bool(busy_enter),
        "busy_dual_tried": bool(busy_dual_tried),
        "waiting_dual": bool(waiting_dual),
        "changed_at": float(changed_at),
    }
    state.save()
```

在 `_dd_state` 从旧触发时间构造兜底字典时，保留旧字段：

```python
    waiting_dual = bool(dd.get("waiting_dual"))
    dd = {"phase": phase, "started_at": float(started),
          "waiting_dual": waiting_dual}
    state.data["dual_dungeon"] = dd
    state.save()
    return dd
```

将 `_dd_sync_observation` 改为：

```python
def _dd_sync_observation(state, obs, now_ts):
    """游戏状态纠偏；等待标记仅在游戏明确双修中时清除。"""
    dd = _dd_state(state, now_ts)
    if obs["mode"] in ("dungeon", "dual") and obs["minutes"] is not None:
        started = now_ts - obs["minutes"] * 60
    else:
        started = dd.get("started_at") or now_ts
    drifted = (dd.get("phase") != obs["mode"]
               or abs(started - float(dd.get("started_at") or started)) > 120)
    waiting = bool(dd.get("waiting_dual"))
    if obs["mode"] == "dual":
        if drifted or waiting:
            _dd_transition(state, "dual", started, waiting_dual=False)
    elif drifted:
        _dd_transition(state, obs["mode"], started, waiting_dual=waiting)
    return started, drifted
```

在 `_run_dual_dungeon` 前增加内部使用的持久化 helper：

```python
def _dd_mark_waiting(state, now_ts=None):
    """记录等待双修，但不伪造游戏已确认的双修状态。"""
    dd = _dd_state(state, now_ts or time.time())
    dd["waiting_dual"] = True
    state.data["dual_dungeon"] = dd
    state.save()
```

- [ ] **Step 4: 运行字段测试和日常回归**

```bash
cd "/Users/renqiangtang/Documents/黑神话/dual-wait-worktree"
PYTHONDONTWRITEBYTECODE=1 ../wechat-macro/.venv/bin/python -m unittest tests.test_routines.TestRoutines -q
```

Expected: 新字段测试通过；尚未接入分支的既有行为测试保持通过。

- [ ] **Step 5: 提交到本地 detached HEAD**

```bash
cd "/Users/renqiangtang/Documents/黑神话/dual-wait-worktree"
git add wxmacro/scheduler.py tests/test_routines.py
git commit -m "feat: 持久化等待双修状态"
```

### Task 2: 满额收尾及 waiting_dual 每轮动作

**Files:**
- Modify: `dual-wait-worktree/wxmacro/scheduler.py`
- Modify: `dual-wait-worktree/tests/test_routines.py`

- [ ] **Step 1: 更新旧断言并添加等待分支失败测试**

将 `test_status_none_but_busy_only_duals_when_tasks_done` 改为：

```python
    def test_status_none_but_busy_only_duals_when_tasks_done(self):
        self._seed_dd("dungeon", 1, daguai_today=8, hehuan_today=5)
        out, sent = self._run("dungeon_loop", query_replies=(STATUS_NONE,),
                              peeks=(DD_BUSY_BLOB,))
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(sent, ["双修"])
        self.assertIn("只等双修", out["why"])
        self.assertTrue(self.state.data["dual_dungeon"].get("waiting_dual"))
```

在 `TestRoutines` 中加入：

```python
    def test_waiting_dungeon_only_sends_end_dungeon(self):
        self._seed_dd("dungeon", 3600, daguai_today=8, hehuan_today=5)
        scheduler._dd_mark_waiting(self.state)
        out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_SHORT,))
        self.assertEqual(sent, ["结束副本"])
        self.assertNotIn("开始副本", sent)
        self.assertTrue(self.state.data["dual_dungeon"]["waiting_dual"])
        self.assertIn("等待对方结束副本", out["why"])

    def test_waiting_none_only_sends_dual(self):
        self._seed_dd("dungeon", 3600, daguai_today=8, hehuan_today=5)
        scheduler._dd_mark_waiting(self.state)
        out, sent = self._run("dungeon_close", query_replies=(STATUS_NONE,),
                              peeks=(DD_BUSY_BLOB,))
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(sent, ["双修"])
        self.assertTrue(self.state.data["dual_dungeon"]["waiting_dual"])

    def test_waiting_dual_observation_clears_marker(self):
        self._seed_dd("dungeon", 3600, daguai_today=8, hehuan_today=5)
        scheduler._dd_mark_waiting(self.state)
        out, sent = self._run("dungeon_close", query_replies=(STATUS_DUAL_11H,))
        self.assertEqual(out["status"], "skipped")
        self.assertIn("未满 12 小时", out["why"])
        self.assertEqual(sent, [])
        self.assertFalse(self.state.data["dual_dungeon"]["waiting_dual"])
        self.assertEqual(self.state.data["dual_dungeon"]["phase"], "dual")

    def test_waiting_unreadable_status_sends_nothing(self):
        self._seed_dd("dungeon", 3600, daguai_today=8, hehuan_today=5)
        scheduler._dd_mark_waiting(self.state)
        out, sent = self._run("dungeon_close", query_replies=("",))
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(sent, [])
        self.assertTrue(self.state.data["dual_dungeon"]["waiting_dual"])

    def test_initial_full_dungeon_waits_for_dual_confirmation(self):
        self._seed_dd("dungeon", 3600, daguai_today=8, hehuan_today=5)
        out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_SHORT,))
        self.assertEqual(sent, ["结束副本", "双修"])
        self.assertNotIn("开始副本", sent)
        self.assertTrue(self.state.data["dual_dungeon"]["waiting_dual"])
        self.assertIn("待游戏状态确认", out["why"])
```

同时把 `test_busy_entered_dungeon_only_duals_when_tasks_done` 与 `test_dual_12h_redual_rejected_never_enters_when_tasks_done` 增加：

```python
        self.assertTrue(self.state.data["dual_dungeon"].get("waiting_dual"))
```

- [ ] **Step 2: 运行并确认等待分支缺失**

```bash
cd "/Users/renqiangtang/Documents/黑神话/dual-wait-worktree"
PYTHONDONTWRITEBYTECODE=1 ../wechat-macro/.venv/bin/python -m unittest tests.test_routines.TestRoutines -q
```

Expected: 新测试因仍发送旧指令或未写等待标记而失败。

- [ ] **Step 3: 插入等待分支**

在 `_run_dual_dungeon` 计算 `tasks_done` 后、通用 `mode == "none"` 分支前插入：

```python
    waiting = bool((state.data.get("dual_dungeon") or {}).get("waiting_dual"))
    if waiting and mode != "dual":
        if mode == "dungeon":
            steps = [_send_plain(cfg, win, scale, "结束副本")]
            return {"status": "sent", "phase": "dungeon", "waiting_dual": True,
                    "steps": steps,
                    "why": "本号任务已完成，仍在副本；只结束本号副本，等待对方结束副本后双修"}
        mark = _reply_mark(cfg, win)
        steps = [_send_plain(cfg, win, scale, "双修")]
        if parse_dd_busy(_peek_reply(cfg, win, mark)):
            return {"status": "skipped", "phase": "waiting_dual", "steps": steps,
                    "why": "本号已退出副本，等待对方结束副本；双修仍被占用"}
        return {"status": "sent", "phase": "waiting_dual", "steps": steps,
                "why": "双修已发送，保留等待标记，待下轮游戏状态确认"}
```

- [ ] **Step 4: 修改首次满额收尾的三个出口**

`mode == "none"` 中，将原先发送 `双修` 后的处理改成：本号 `tasks_done` 时不再追加 `结束副本/开始副本`，统一标记等待：

```python
        if tasks_done:
            _dd_mark_waiting(state, now_ts)
            if parse_dd_busy(_peek_reply(cfg, win, mark)):
                return {"status": "skipped", "phase": "waiting_dual", "steps": steps,
                        "why": "打怪/合欢当天都做完，只等双修；双修仍被占用，等待对方结束副本"}
            return {"status": "sent", "phase": "waiting_dual", "steps": steps,
                    "why": "打怪/合欢做完，双修已发送，待游戏状态确认"}
        if not parse_dd_busy(_peek_reply(cfg, win, mark)):
            _dd_transition(state, "dual", now_ts, waiting_dual=False)
            return {"status": "sent", "phase": "dual", "steps": steps,
                    "why": "状态显示当前未在副本挂机，开始双修"}
```

随后删除 `mode == "none"` 中旧的 `if tasks_done:` 追加 `结束副本、双修` 整段；任务未完时的原有副本挂机分支保持原样。

在 `mode == "dungeon" and tasks_done` 分支中，将发送 `结束副本、双修` 后的处理统一改为：

```python
            busy = parse_dd_busy(_peek_reply(cfg, win, mark))
            _dd_mark_waiting(state, now_ts)
            if busy:
                return {"status": "skipped", "phase": "waiting_dual", "steps": steps,
                        "why": "打怪/合欢当天都做完，只等双修；双修仍被占用，等待对方结束副本"}
            return {"status": "sent", "phase": "waiting_dual", "steps": steps,
                    "why": "打怪+合欢做完，结束副本并已发送双修，待游戏状态确认" + drift_note}
```

不得调用 `_dd_transition(state, "dual", ...)` 作为未确认成功出口，也不得添加 `开始副本`。

在 `mode == "dual"`、满 12 小时且 `tasks_done` 的重开双修分支中：

```python
    _dd_mark_waiting(state, now_ts)
    if parse_dd_busy(_peek_reply(cfg, win, mark)):
        return {"status": "skipped", "phase": "waiting_dual",
                "why": "打怪/合欢当天都做完，只等双修；双修仍被占用，等待对方结束副本"}
    return {"status": "sent", "phase": "waiting_dual", "steps": steps,
            "why": "双修满 12h 且任务完成，重开双修已发送，待游戏状态确认" + drift_note}
```

满 12 小时但任务未完而进入副本的 `_dd_transition(..., "dungeon", ...)` 显式传 `waiting_dual=False`。普通未等待的双修确认入口也显式传 `waiting_dual=False`。

- [ ] **Step 5: 运行完整日常测试**

```bash
cd "/Users/renqiangtang/Documents/黑神话/dual-wait-worktree"
PYTHONDONTWRITEBYTECODE=1 ../wechat-macro/.venv/bin/python -m unittest tests.test_routines.TestRoutines -q
```

Expected: 全部通过，尤其是无 `开始副本`、等待确认和 12 小时旧路径。

- [ ] **Step 6: 提交**

```bash
cd "/Users/renqiangtang/Documents/黑神话/dual-wait-worktree"
git add wxmacro/scheduler.py tests/test_routines.py
git commit -m "feat: 满额后等待对方结束副本再双修"
```

### Task 3: 本号台账隔离与其他任务继续的表征测试

**Files:**
- Modify: `dual-wait-worktree/tests/test_routines.py`
- 本任务原则上不改生产代码；若测试暴露跨账号判断，只修 `tasks_done` 的本号取值。

- [ ] **Step 1: 添加本号隔离测试**

在 `TestRoutines` 中加入：

```python
    def test_other_account_complete_does_not_finish_own_dungeon(self):
        self._seed_dd("dungeon", 3600, daguai_today=8, hehuan_today=4)
        rows = [{"instance": "另一个号", "task": "hehuan", "value": 5, "cap": 5}]
        with mock.patch.object(scheduler, "counter_instance", return_value="本号"), \
             mock.patch.object(scheduler.ledgerdb, "counters", return_value=rows):
            out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_SHORT,))
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(sent, [])
        self.assertIn("合欢未完", out["why"])

    def test_own_complete_ignores_other_account_incomplete(self):
        self._seed_dd("dungeon", 3600, daguai_today=8, hehuan_today=5)
        rows = [{"instance": "另一个号", "task": "hehuan", "value": 0, "cap": 5}]
        with mock.patch.object(scheduler, "counter_instance", return_value="本号"), \
             mock.patch.object(scheduler.ledgerdb, "counters", return_value=rows):
            out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_SHORT,))
        self.assertEqual(sent, ["结束副本", "双修"])
        self.assertTrue(self.state.data["dual_dungeon"]["waiting_dual"])
```

在 `TestEffectiveTasks` 中加入：

```python
    def test_waiting_dual_does_not_block_other_tasks(self):
        self._disable_all()
        self.state.set_task_cfg("boss_a", {"enabled": True})
        self.state.data["dual_dungeon"] = {
            "phase": "dungeon", "started_at": time.time(),
            "waiting_dual": True,
        }
        self.state.save()
        with mock.patch.object(capture, "find_window", return_value=object()), \
             mock.patch.object(capture, "capture", return_value=object()), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch("wxmacro.scheduler.ocr.recognize", return_value=[]), \
             mock.patch.object(scheduler, "execute_task",
                               return_value={"task": "boss_a", "status": "sent"}) as run:
            scheduler.run_loop(self.cfg, self.state, True, once=True, tick_sec=0)
        self.assertEqual(run.call_count, 1)
```

- [ ] **Step 2: 运行表征测试**

```bash
cd "/Users/renqiangtang/Documents/黑神话/dual-wait-worktree"
PYTHONDONTWRITEBYTECODE=1 ../wechat-macro/.venv/bin/python -m unittest \
  tests.test_routines.TestRoutines.test_other_account_complete_does_not_finish_own_dungeon \
  tests.test_routines.TestRoutines.test_own_complete_ignores_other_account_incomplete \
  tests.test_routines.TestEffectiveTasks.test_waiting_dual_does_not_block_other_tasks -v
```

Expected: 三项均通过，证明无需读取对方台账，也无全局等待锁。若前两项失败，只允许把完成判定改为本机次数及 `counter_instance` 过滤后的本号行。

- [ ] **Step 3: 运行 worktree 回归并提交测试**

```bash
cd "/Users/renqiangtang/Documents/黑神话/dual-wait-worktree"
PYTHONDONTWRITEBYTECODE=1 ../wechat-macro/.venv/bin/python -m unittest \
  tests.test_routines.TestRoutines tests.test_routines.TestEffectiveTasks tests.test_mission -q
git add tests/test_routines.py
git commit -m "test: 验证独立台账与等待期间任务调度"
```

Expected: 测试 `OK`。

### Task 4: 同步运行目录、全量验证并推送

**Files:**
- Patch only: `wxmacro/scheduler.py`、`tests/test_routines.py`
- Mac: `/Users/renqiangtang/Documents/黑神话/wechat-macro`
- Windows: `/Users/renqiangtang/Documents/黑神话/wechat-macro/windows`

- [ ] **Step 1: 生成本功能补丁并干跑检查**

```bash
git -C "/Users/renqiangtang/Documents/黑神话/dual-wait-worktree" fetch origin main
git -C "/Users/renqiangtang/Documents/黑神话/dual-wait-worktree" rebase origin/main
BASE=$(git -C "/Users/renqiangtang/Documents/黑神话/dual-wait-worktree" merge-base HEAD origin/main)
git -C "/Users/renqiangtang/Documents/黑神话/dual-wait-worktree" diff "$BASE"..HEAD \
  -- wxmacro/scheduler.py tests/test_routines.py > /tmp/dual-wait.patch
patch --dry-run -p1 -d "/Users/renqiangtang/Documents/黑神话/wechat-macro" < /tmp/dual-wait.patch
patch --dry-run -p1 -d "/Users/renqiangtang/Documents/黑神话/wechat-macro/windows" < /tmp/dual-wait.patch
```

Expected: 两端 dry-run 成功。若因其他会话已修改相同行而失败，停止补丁应用，只在当前文件中手动合入本计划列出的精确代码块；不得用 worktree 整文件覆盖。

- [ ] **Step 2: 应用补丁**

```bash
patch -p1 -d "/Users/renqiangtang/Documents/黑神话/wechat-macro" < /tmp/dual-wait.patch
patch -p1 -d "/Users/renqiangtang/Documents/黑神话/wechat-macro/windows" < /tmp/dual-wait.patch
```

- [ ] **Step 3: 运行 Mac 全量测试**

```bash
cd "/Users/renqiangtang/Documents/黑神话/wechat-macro"
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m unittest discover -s tests -q
```

Expected: `OK`。

- [ ] **Step 4: 运行 Windows 相关与平台专项测试**

```bash
cd "/Users/renqiangtang/Documents/黑神话/wechat-macro/windows"
PYTHONDONTWRITEBYTECODE=1 ../.venv/bin/python -m unittest \
  tests.test_routines.TestRoutines tests.test_routines.TestEffectiveTasks tests.test_mission -q
PYTHONDONTWRITEBYTECODE=1 ../.venv/bin/python -m unittest tests.test_windows_smoke -q
```

Expected: 相关测试 `OK`。平台专项若因其他会话未提交的 `mission.py` 等差异失败，记录具体文件，不覆盖该改动；本功能 `_dd_*` 代码和测试补丁必须一致。

- [ ] **Step 5: 审查待推送提交并推送 main**

```bash
cd "/Users/renqiangtang/Documents/黑神话/dual-wait-worktree"
git log --oneline --stat HEAD ^origin/main
git diff --check HEAD ^origin/main
git push origin HEAD:main
```

Expected: 仅包含 `scheduler.py`、`test_routines.py` 三个功能/测试提交；无调试插桩、字节码或其他会话文件。

- [ ] **Step 6: 最终状态记录**

记录推送后的提交号、Mac/Windows 测试数量及是否存在其他会话未提交改动。对应端重启后生效；`state.json` 已有 `waiting_dual` 时无需手工迁移。

## 自审清单

- `waiting_dual` 的持久化、非双修漂移保留、游戏双修确认清除：Task 1。
- 满额立即收尾、占用不进副本、等待时按状态只发一条指令、12 小时衔接：Task 2。
- 本号台账隔离、其他任务继续：Task 3。
- 双端同步、全量测试、只推送本功能：Task 4。
- 不修改任务额度、不查询对方状态、不新增配置或 UI。
