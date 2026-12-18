# 九州随机指路任务 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 每周五 20:00-21:00 每 180 秒主动发送一次「九州#1～9」随机指路，并在确认发送后把对应州设为最新九州进攻目标。

**Architecture:** 在现有通用任务发送管线中增加九州随机指令生成和发送成功后的目标写回，不新增发送通道。新增独立 `jiuzhou_directive` 配置任务，与每 150 秒执行的 `jiuzhou_battle` 共用按日九州状态，但分别计数、分别调度。

**Tech Stack:** Python 3、PyYAML、unittest、unittest.mock、四端同构配置。

---

## 文件结构

- `wxmacro/scheduler.py`：生成随机指令、初始化当日九州状态、发送成功后写回目标。
- `config.yaml`：声明独立的周五随机指路任务。
- `tests/test_routines.py`：覆盖随机范围、重复随机、调度间隔、成功写回和未确认不写回。
- `windows/tests/test_windows_smoke.py`、`windows-lite/tests/test_windows_smoke.py`：验证 Windows 配置及主目录纯逻辑同步。
- `mac-lite/`、`windows/`、`windows-lite/`：同步同一套纯逻辑代码、测试和任务配置。
- `windows/docs/superpowers/specs/2026-12-18-jiuzhou-random-directive-design.md`：追加实施与验证记录。

### Task 1: 随机指令生成

**Files:**
- Modify: `tests/test_routines.py` 的 `TestJiuzhouRoutine`
- Modify: `wxmacro/scheduler.py:1818-1826`

- [ ] **Step 1: 写随机生成失败测试**

在 `TestJiuzhouRoutine` 中加入：

```python
    def test_random_directive_command_regenerates_in_range(self):
        task = {"command": "九州#1", "jiuzhou_random": True}
        with mock.patch.object(scheduler.random, "randint", side_effect=[1, 9, 5]) as rnd:
            commands = [scheduler.task_command(self.cfg, task, self.state) for _ in range(3)]
        self.assertEqual(commands, ["九州#1", "九州#9", "九州#5"])
        self.assertEqual(rnd.call_args_list, [mock.call(1, 9)] * 3)
```

- [ ] **Step 2: 运行测试并确认旧代码失败**

Run: `.venv/bin/python -m unittest tests.test_routines.TestJiuzhouRoutine.test_random_directive_command_regenerates_in_range -v`

Expected: FAIL，实际值一直是配置占位指令「九州#1」，且 `random.randint` 未被调用。

- [ ] **Step 3: 实现最小随机指令生成**

在 `task_command` 的六界分支之前加入：

```python
    if task.get("jiuzhou_random"):
        return "九州#%d" % random.randint(1, len(JIUZHOU_STATES))
```

`JIUZHOU_STATES` 虽在文件后方定义，但模块加载完成后才执行 `task_command`，运行时可正常读取；其长度固定为 9。

- [ ] **Step 4: 重跑测试并确认通过**

Run: `.venv/bin/python -m unittest tests.test_routines.TestJiuzhouRoutine.test_random_directive_command_regenerates_in_range -v`

Expected: PASS，三次分别生成 1、9、5，证明每次执行都重新随机且范围参数为 1～9。

### Task 2: 确认发送后更新当天目标

**Files:**
- Modify: `tests/test_routines.py` 的 `TestJiuzhouRoutine`
- Modify: `wxmacro/scheduler.py` 的九州状态初始化、`_run_jiuzhou` 和普通任务发送成功分支

- [ ] **Step 1: 写发送成功与未确认两种回归测试**

在 `TestJiuzhouRoutine` 中加入以下测试辅助方法和两个用例：

```python
    def _execute_random_directive(self, confirm_ok):
        from wxmacro import act
        task = {
            "name": "jiuzhou_directive", "command": "九州#1",
            "jiuzhou_random": True, "interval_sec": 180,
            "window": ["20:00-21:00"], "weekdays": [4], "daily_max": 20,
        }
        fixed = datetime(2026, 12, 18, 20, 0, 0)
        with mock.patch.object(scheduler.random, "randint", return_value=5), \
                mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
                mock.patch("wxmacro.scheduler.safety.verify_target",
                           return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
                mock.patch.object(act, "type_into_composer",
                                  return_value={"verified": "ocr"}) as typed, \
                mock.patch.object(act, "confirm_sent", return_value={"ok": confirm_ok}), \
                mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True, now=fixed)
        return out, typed

    def test_random_directive_success_updates_today_target(self):
        self.state.data["jiuzhou"] = {
            "day": "2000-01-01", "mode": "defend", "target": "雍州",
            "halt_day": "2000-01-01", "halt_why": "旧停发标记",
        }
        out, typed = self._execute_random_directive(confirm_ok=True)
        self.assertEqual(out["status"], "sent")
        self.assertEqual(typed.call_args[0][3], "九州#5")
        data = self.state.data["jiuzhou"]
        self.assertEqual(data["day"], "2026-12-18")
        self.assertEqual(data["target"], "冀州")
        self.assertIsNone(data["mode"])
        self.assertIsNone(data["halt_day"])
        self.assertEqual(data["travel_at"], 0)

    def test_random_directive_unconfirmed_keeps_target(self):
        self.state.data["jiuzhou"] = {"day": "2026-12-18", "target": "雍州"}
        out, _ = self._execute_random_directive(confirm_ok=False)
        self.assertEqual(out["status"], "sent-unconfirmed")
        self.assertEqual(self.state.data["jiuzhou"]["target"], "雍州")
```

- [ ] **Step 2: 运行两个测试并确认旧代码失败**

Run: `.venv/bin/python -m unittest tests.test_routines.TestJiuzhouRoutine.test_random_directive_success_updates_today_target tests.test_routines.TestJiuzhouRoutine.test_random_directive_unconfirmed_keeps_target -v`

Expected: 成功用例 FAIL，旧代码不会写 `state.jiuzhou.target`，也不会清理跨日状态；未确认用例用于固定不得误写目标的边界。

- [ ] **Step 3: 提取共用按日状态初始化**

在九州常量之后新增：

```python
def _jiuzhou_day_state(state, day=None):
    day = day or time.strftime("%Y-%m-%d")
    data = state.data.setdefault("jiuzhou", {})
    if data.get("day") != day:
        data.update(day=day, mode=None, halt=None, probes=0,
                    halt_day=None, halt_why=None, target=None, travel_at=0)
        state.save()
    return data
```

把 `_run_jiuzhou` 原来的按日初始化块替换为：

```python
    data = _jiuzhou_day_state(state)
```

- [ ] **Step 4: 在普通任务确认发送后写回目标**

在 `act.confirm_sent(...)` 之后、`state.mark_fired(name)` 之前加入：

```python
        if task.get("jiuzhou_random") and result.get("ok"):
            target = parse_jiuzhou_target(text)
            if target:
                data = _jiuzhou_day_state(state, now.strftime("%Y-%m-%d"))
                if target != data.get("target"):
                    data["travel_at"] = 0
                data["target"] = target
                state.save()
                record_ledger(cfg, "jiuzhou", event="directive", cmd=text, target=target)
```

这样只有确认发送才改目标；目标发生变化时清零赶路节流，让下一轮九州进攻能立即按最新目标处理。

- [ ] **Step 5: 重跑状态与原有九州测试**

Run: `.venv/bin/python -m unittest tests.test_routines.TestJiuzhouRoutine -v`

Expected: 新增用例及原有九州探路、赶路、重伤复活、人工指路、未开放停发用例全部 PASS。

### Task 3: 独立三分钟任务与四端同步

**Files:**
- Modify: `config.yaml`
- Modify: `mac-lite/config.yaml`
- Modify: `windows/config.yaml`
- Modify: `windows-lite/config.yaml`
- Modify: `windows/tests/test_windows_smoke.py`
- Modify: `windows-lite/tests/test_windows_smoke.py`
- Sync: `wxmacro/scheduler.py` 与 `tests/test_routines.py` 到另外三端

- [ ] **Step 1: 写配置与调度失败测试**

在两份 Windows smoke 的 `test_xiezu_feisheng_jiuzhou_tasks_configured` 任务存在列表中加入 `jiuzhou_directive`，并加入：

```python
            "assert by['jiuzhou_directive']['jiuzhou_random'] is True\n"
            "assert by['jiuzhou_directive']['interval_sec'] == 180\n"
            "assert by['jiuzhou_directive']['window'] == ['20:00-21:00']\n"
            "assert by['jiuzhou_directive']['weekdays'] == [4]\n"
            "assert by['jiuzhou_directive']['daily_max'] == 20\n"
            "assert by['jiuzhou_battle']['interval_sec'] == 150\n"
```

在 `TestJiuzhouRoutine` 中加入真实间隔门禁用例：

```python
    def test_random_directive_due_every_three_minutes_on_friday(self):
        task = {
            "name": "jiuzhou_directive", "command": "九州#1",
            "jiuzhou_random": True, "interval_sec": 180,
            "window": ["20:00-21:00"], "weekdays": [4], "daily_max": 20,
        }
        start = datetime(2026, 12, 18, 20, 0, 0).timestamp()
        self.assertTrue(self.state.due(task, self.cfg, now=start)[0])
        self.state.mark_fired(task["name"], when=start)
        self.assertFalse(self.state.due(task, self.cfg, now=start + 179)[0])
        self.assertTrue(self.state.due(task, self.cfg, now=start + 180)[0])
        saturday = datetime(2026, 12, 19, 20, 3, 0).timestamp()
        self.assertFalse(self.state.due(task, self.cfg, now=saturday)[0])
```

Run: `cd windows && python -m unittest tests.test_windows_smoke.TestWindowsPackage.test_xiezu_feisheng_jiuzhou_tasks_configured -v`

Expected: FAIL，配置中不存在 `jiuzhou_directive`。

- [ ] **Step 2: 在四份配置的 `jiuzhou_go` 后、`jiuzhou_battle` 前插入同一任务**

```yaml
  - name: jiuzhou_directive
    label: 九州随机指路
    command: "九州#1"       # 占位；实际每次由 jiuzhou_random 重新生成 1～9
    jiuzhou_random: true
    interval_sec: 180
    window: ["20:00-21:00"]
    weekdays: [4]
    daily_max: 20
```

同时把九州任务注释补为：随机指路每 180 秒独立执行，进攻仍每 150 秒执行，确认发送后写回最新目标。

- [ ] **Step 3: 同步纯逻辑代码和测试**

Run:

```bash
cp wxmacro/scheduler.py mac-lite/wxmacro/scheduler.py
cp wxmacro/scheduler.py windows/wxmacro/scheduler.py
cp wxmacro/scheduler.py windows-lite/wxmacro/scheduler.py
cp tests/test_routines.py mac-lite/tests/test_routines.py
cp tests/test_routines.py windows/tests/test_routines.py
cp tests/test_routines.py windows-lite/tests/test_routines.py
```

Expected: 四端调度代码和九州单元测试一致；平台特有的 `act.py`、`capture.py`、`ocr.py` 不做改动。

- [ ] **Step 4: 运行配置、同步与调度测试**

Run:

```bash
.venv/bin/python -m unittest tests.test_routines.TestJiuzhouRoutine -v
cd windows && python -m unittest tests.test_windows_smoke.TestWindowsPackage.test_pure_logic_identical_to_mac tests.test_windows_smoke.TestWindowsPackage.test_config_rules_match_mac tests.test_windows_smoke.TestWindowsPackage.test_xiezu_feisheng_jiuzhou_tasks_configured -v
cd ../windows-lite && python -m unittest tests.test_windows_smoke.TestWindowsPackage.test_pure_logic_identical_to_mac tests.test_windows_smoke.TestWindowsPackage.test_config_rules_match_mac tests.test_windows_smoke.TestWindowsPackage.test_xiezu_feisheng_jiuzhou_tasks_configured -v
```

Expected: 全部 PASS；`jiuzhou_directive` 为 180 秒，`jiuzhou_battle` 仍为 150 秒。

- [ ] **Step 5: 提交已验证的实现**

在 `windows/` 仓库只暂存本次源码、配置和测试，不包含已有 `__pycache__` 变化：

```bash
git add wxmacro/scheduler.py config.yaml tests/test_routines.py tests/test_windows_smoke.py
git commit -m "fix(jiuzhou): 每3分钟发送随机指路并同步最新进攻目标"
```

Expected: 创建实现提交，工作区原有缓存文件修改保持未暂存。

### Task 4: 完整验证与变更记录

**Files:**
- Modify: `windows/docs/superpowers/specs/2026-12-18-jiuzhou-random-directive-design.md`

- [ ] **Step 1: 运行完整相关测试和四端编译**

Run:

```bash
.venv/bin/python -m unittest tests.test_routines -v
.venv/bin/python -m py_compile wxmacro/scheduler.py mac-lite/wxmacro/scheduler.py windows/wxmacro/scheduler.py windows-lite/wxmacro/scheduler.py
.venv/bin/python -c "from wxmacro.config import Config; [Config.load(p + '/config.yaml') for p in ('.', 'mac-lite', 'windows', 'windows-lite')]; print('四端配置 OK')"
cmp wxmacro/scheduler.py mac-lite/wxmacro/scheduler.py
cmp wxmacro/scheduler.py windows/wxmacro/scheduler.py
cmp wxmacro/scheduler.py windows-lite/wxmacro/scheduler.py
```

Expected: 九州相关测试全部 PASS，四份调度代码编译成功、配置均可加载，`cmp` 无输出。若完整测试出现失败，先与未改代码基线对比，只有确认与本次无关才记录为预存问题，不得把新增失败算作通过。

- [ ] **Step 2: 追加实际变更记录**

在设计文档追加“实施结果”一节，写明：独立任务名称、180/150 秒双节奏、确认后目标写回、四端同步文件、实际测试命令与结果、提交哈希；不得写未经执行的验证结论。

- [ ] **Step 3: 提交变更记录**

```bash
cd windows
git add docs/superpowers/specs/2026-12-18-jiuzhou-random-directive-design.md
git commit -m "docs(jiuzhou): 记录随机指路实施与验证结果"
```

Expected: 文档提交只包含实际完成内容，最终向用户报告两个实现相关提交及测试结果。
