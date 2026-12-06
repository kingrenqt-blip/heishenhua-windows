import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wxmacro import safety, webui
from wxmacro.config import Config

YAML = """
window: {owner: 微信}
target: {title_contains: ["部落4~15本①群"]}
regions:
  title: {x0: 0.19, y0: 0.0, x1: 0.8, y1: 0.06}
  messages: {x0: 0.19, y0: 0.06, x1: 1.0, y1: 0.81}
  composer: {x0: 0.2, y0: 0.82, x1: 0.97, y1: 0.95}
limits:
  per_day_max: 200
  min_interval_sec: 40
  jitter_pct: 0.2
  quiet_hours: ["01:00-08:00"]
liujie:
  faction: 妖族
  amount: 1000000
zhenfa:
  upgrade_slots: [9, 10, 1]
zhenling:
  slots: [10, 3]
  count: 10
  min_stock: 20
  max_progress: 65
  awaken_cmd: "一键觉醒阵灵#{slot}#{count}"
tasks:
  - {name: boss_a, command: boss#a, interval_sec: 1800, daily_max: 3}
  - {name: daily_sign, command: 签到, at: ["08:05"], label: 每日签到}
  - {name: liujie_support, command: 兜底, liujie_action: support, at: ["09:00"]}
  - {name: zhengba_a, command: 争霸#a, interval_sec: 400, daily_max: 12}
  - {name: off_task, command: 我的阵法, at: ["08:20"], enabled: false}
  - {name: zhenfa_upgrade, command: 升级阵法#9/10/1, at: ["08:35"], routine: zhenfa}
  - {name: zhenling_auto, command: 背包 阵灵→装备→一键觉醒, at: ["08:30"], routine: zhenling_auto}
"""


class TestLogScroll(unittest.TestCase):
    """2026-11-22：/api/logs 是「新的在前」，旧前端却把滚动条钉在底部（最旧），
    每 2 秒重绘还会把手动翻历史的位置拽回，导致看不到最新日志。"""

    def test_logs_follow_newest_at_top_and_keep_manual_scroll(self):
        self.assertIn("function paintLog(", webui.PAGE)
        # 2026-11-24：日志先存进 LOG_ROWS 再按筛选渲染，仍走同一个 paintLog。
        self.assertIn("LOG_ROWS = d.logs || [];", webui.PAGE)
        self.assertIn("paintLog(log, rows.map(fmtLogRow).join", webui.PAGE)
        self.assertIn("newestAtTop ? 0 : el.scrollHeight", webui.PAGE)
        self.assertIn("paintLog(log, m.logs.join", webui.PAGE)
        self.assertNotIn("log.scrollTop = log.scrollHeight;", webui.PAGE)
        self.assertIn("最新在最上面", webui.PAGE)


class TestTaskRows(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="webui_test_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _row(self, name):
        return next(r for r in webui.task_rows(self.cfg, self.state) if r["name"] == name)

    def test_plan_and_cap(self):
        r = self._row("boss_a")
        self.assertEqual(r["plan"], "每30分钟")
        self.assertEqual(r["cap"], 3)
        self.assertEqual(r["command"], "boss#a")
        self.assertIsNone(r["last"])

    def test_at_plan(self):
        r = self._row("daily_sign")
        self.assertEqual(r["plan"], "每天 08:05")
        self.assertIsNone(r["cap"])

    def test_label_display(self):
        self.assertEqual(self._row("daily_sign")["label"], "每日签到")
        self.assertEqual(self._row("boss_a")["label"], "boss_a")

    def test_liujie_command_derived(self):
        # 2026-11-22：首场应援固定 1000 万（判输才降到 100 万）
        self.assertEqual(self._row("liujie_support")["command"], "应援妖族#10000000")

    def test_interval_task_due_first_time(self):
        self.assertTrue(self._row("boss_a")["due"])

    def test_today_counts(self):
        self.state.mark_fired("boss_a")
        r = self._row("boss_a")
        self.assertEqual(r["today"], 1)
        self.assertIsNotNone(r["last"])

    def test_enabled_field(self):
        self.assertTrue(self._row("boss_a")["enabled"])
        self.assertFalse(self._row("off_task")["enabled"])

    def test_at_override(self):
        self.assertEqual(self._row("daily_sign")["at"], ["08:05"])
        self.assertFalse(self._row("daily_sign")["at_override"])
        self.state.set_task_cfg("daily_sign", {"at": ["10:00", "12:00"]})
        r = self._row("daily_sign")
        self.assertTrue(r["at_override"])
        self.assertEqual(r["at"], ["10:00", "12:00"])
        self.assertIn("覆盖 10:00 12:00", r["plan"])
        self.assertEqual(self._row("boss_a")["plan"], "每30分钟")

    def test_zhenfa_slots_default_and_override(self):
        r = self._row("zhenfa_upgrade")
        self.assertEqual(r["slots"], [9, 10, 1])
        self.assertEqual(r["slots_default"], [9, 10, 1])
        self.assertEqual(r["command"], "升级阵法#9/10/1")
        self.state.set_task_cfg("zhenfa_upgrade", {"slots": [10, 3]})
        r = self._row("zhenfa_upgrade")
        self.assertEqual(r["slots"], [10, 3])
        self.assertEqual(r["command"], "升级阵法#10/3")
        self.state.set_task_cfg("zhenfa_upgrade", {"slots": None})
        r = self._row("zhenfa_upgrade")
        self.assertEqual(r["slots"], [9, 10, 1])

    def test_clean_slots(self):
        self.assertEqual(webui.clean_slots(["10", "3", "10", "x", 0, 11, " 5 "]), [10, 3, 5])
        self.assertEqual(webui.clean_slots([]), [])
        self.assertEqual(webui.clean_slots(["abc"]), [])


class TestControl(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="webui_control_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.control = webui.Control(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_set_task_cfg_and_rows(self):
        out = self.control.set_task_cfg("daily_sign", {"enabled": False, "at": ["09:30"]})
        self.assertEqual(out, {"enabled": False, "at": ["09:30"]})
        state = safety.State(self.cfg)
        r = next(x for x in webui.task_rows(self.cfg, state) if x["name"] == "daily_sign")
        self.assertFalse(r["enabled"])
        self.assertEqual(r["at"], ["09:30"])

    def test_set_task_cfg_unknown(self):
        self.assertIsNone(self.control.set_task_cfg("nope", {"enabled": False}))

    def test_run_task_manual(self):
        from unittest import mock

        from wxmacro import scheduler

        with mock.patch.object(scheduler, "execute_task", return_value={"task": "boss_a", "status": "sent"}) as boom:
            out = self.control.run_task("boss_a", True)
        self.assertEqual(out["status"], "sent")
        self.assertTrue(boom.called)
        self.assertIsNone(self.control.run_task("nope", True))
        rows = webui._tail_logs(self.cfg, lines=10)
        self.assertTrue(any(r.get("event") == "ui" and r.get("action") == "run" for r in rows))

    def test_tail_logs_returns_recent_rows_newest_first(self):
        from wxmacro import scheduler

        for i in range(5):
            scheduler.record(self.cfg, "task_fire", task="boss_a", status="sent", why=None)
        rows = webui._tail_logs(self.cfg, lines=3)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["task"], "boss_a")
        self.assertEqual(rows[0]["event"], "task_fire")

    def test_reload_cfg_updates_mission_without_restart(self):
        # 秘境线程正在跑时改白名单，只换 cfg，不重建 Mission（进度不丢）
        mission, old_cfg = self.control.mission, self.control.cfg
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML.replace('target: {title_contains: ["部落4~15本①群"]}',
                                  'target: {title_contains: ["部落4~15本①群", "部落常驻"]}'))
        self.assertTrue(self.control.reload_cfg())
        self.assertIs(self.control.mission, mission)
        self.assertIsNot(self.control.cfg, old_cfg)
        self.assertIs(self.control.mission.cfg, self.control.cfg)
        self.assertIn("部落常驻", self.control.mission.cfg.target["title_contains"])

    def test_reload_cfg_bad_yaml_keeps_old_cfg(self):
        old_cfg = self.control.cfg
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write("target: {}\n")
        self.assertFalse(self.control.reload_cfg())
        self.assertIs(self.control.cfg, old_cfg)
        self.assertIs(self.control.mission.cfg, old_cfg)


class TestAutoUpdateTime(unittest.TestCase):
    """控制台软件自动更新：按天/周/月或指定时间单次执行。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="webui_update_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_default_and_legacy_time_override(self):
        expected = {"frequency": "daily", "time": "04:00", "weekday": 1,
                    "month_day": 1, "once_at": ""}
        self.assertEqual(webui.auto_update_schedule(self.cfg), expected)
        self.assertEqual(webui.save_auto_update_time(self.cfg, "5:30"), "05:30")
        self.assertEqual(webui.auto_update_time(self.cfg), "05:30")
        # 旧时间文件仍用于迁移，且放 .wxmacro，拉取代码时不会被覆盖。
        self.assertTrue(os.path.exists(
            os.path.join(self.cfg.state_dir, webui.AUTO_UPDATE_TIME_FILE)))

    def test_config_default_used_without_override(self):
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML + "\nauto_update: {frequency: weekly, time: '06:15', weekday: 6}\n")
        cfg = Config.load(self.cfg_path)
        self.assertEqual(webui.auto_update_schedule(cfg)["frequency"], "weekly")
        self.assertEqual(webui.auto_update_schedule(cfg)["weekday"], 6)
        self.assertEqual(webui.auto_update_time(cfg), "06:15")

    def test_save_all_schedule_modes(self):
        cases = [
            ({"frequency": "daily", "time": "5:30"}, "daily", "05:30"),
            ({"frequency": "weekly", "time": "06:00", "weekday": 7}, "weekly", "06:00"),
            ({"frequency": "monthly", "time": "07:00", "month_day": 31}, "monthly", "07:00"),
            ({"frequency": "once", "once_at": "2099-01-02 03:04"}, "once", "03:04"),
        ]
        for raw, frequency, at in cases:
            with self.subTest(frequency=frequency):
                out = webui.save_auto_update_schedule(self.cfg, raw)
                self.assertEqual(out["frequency"], frequency)
                self.assertEqual(out["time"], at)
                self.assertEqual(webui.auto_update_schedule(self.cfg), out)
                with open(os.path.join(self.cfg.state_dir,
                                       webui.AUTO_UPDATE_SCHEDULE_FILE), encoding="utf-8") as fh:
                    self.assertEqual(json.load(fh), out)

    def test_invalid_schedule_rejected(self):
        for bad in ("", "25:00", "12:60", "abc", "12", None):
            with self.assertRaises(ValueError):
                webui.save_auto_update_time(self.cfg, bad)
        schedules = [
            "daily",
            {"frequency": "hourly"},
            {"frequency": "weekly", "weekday": 0},
            {"frequency": "weekly", "weekday": 8},
            {"frequency": "monthly", "month_day": 0},
            {"frequency": "monthly", "month_day": 32},
            {"frequency": "once", "once_at": "not-a-date"},
            {"frequency": "once", "once_at": "2000-01-01T00:00"},
        ]
        for raw in schedules:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                webui.save_auto_update_schedule(self.cfg, raw)

    def test_set_auto_update_applies_and_logs(self):
        from unittest import mock
        with mock.patch.object(webui, "apply_auto_update_schedule",
                               return_value={"applied": True, "why": ""}) as ap:
            out = webui.Control(self.cfg).set_auto_update(
                {"frequency": "weekly", "time": "4:30", "weekday": 5})
        self.assertTrue(out["ok"])
        self.assertTrue(out["applied"])
        self.assertEqual(out["time"], "04:30")
        self.assertEqual(out["schedule"]["frequency"], "weekly")
        ap.assert_called_once()
        rows = webui._tail_logs(self.cfg, lines=10)
        self.assertTrue(any(r.get("action") == "auto_update" for r in rows))

    def test_apply_always_rebuilds_and_queries_in_installer(self):
        from unittest import mock
        script = os.path.join(self.dir, "install_daily_update.bat")
        with open(script, "w", encoding="ascii") as fh:
            fh.write("@echo off\n")
        proc = mock.Mock(returncode=0, stdout="registered and queried", stderr="")
        with mock.patch.object(webui.os, "name", "nt"), \
                mock.patch.object(webui.subprocess, "run", return_value=proc) as run:
            out = webui.apply_auto_update_schedule(self.cfg, webui.auto_update_schedule(self.cfg))
        self.assertTrue(out["applied"])
        self.assertEqual(run.call_args.args[0][:3], ["cmd", "/c", script])
        self.assertEqual(run.call_args.args[0][3], "--quiet")

    def test_page_has_auto_update_card(self):
        p = webui.PAGE
        self.assertIn("软件自动更新", p)
        for element_id in ("au-frequency", "au-time", "au-weekday", "au-month-day", "au-once-at"):
            self.assertIn('id="%s"' % element_id, p)
        self.assertIn("function loadAutoUpdate()", p)
        self.assertIn("function saveAutoUpdate()", p)
        self.assertIn("/api/update", p)


class TestBatchRun(unittest.TestCase):
    """用户 2026-11-22：网页勾选多个任务，按 2 秒间隔轮流发。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="webui_batch_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.control = webui.Control(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_page_has_batch_controls_and_target_editor(self):
        p = webui.PAGE
        self.assertIn("批量操作", p)
        self.assertIn("batch-check", p)
        self.assertIn('id="pick-all"', p)       # 表头全选（含半选态）
        self.assertIn("function pickAll(", p)
        self.assertIn("function pickInvert()", p)
        self.assertIn('id="batch-gap"', p)
        self.assertIn("function batchRun()", p)
        self.assertIn("function batchSetEnabled(", p)
        # 目标群改成勾选 + 单选默认群 + 自动切群开关
        self.assertIn("function saveTarget()", p)
        self.assertIn("tg-name", p)
        self.assertIn("tg-default-box", p)
        self.assertIn('id="tg-auto"', p)
        # 启动时间改成时/分下拉
        self.assertIn("at-h", p)
        self.assertIn("at-m", p)
        self.assertIn("function addAtRow()", p)
        # 阵法槽位改成勾选（带顺序角标）
        self.assertIn("function toggleSlot(", p)
        self.assertIn("class=\"slot", p)

    def test_page_inline_js_is_parseable(self):
        """页面内嵌 JS 必须可解析：字符串里的换行要写成 \\n。
        真实换行会让整段 <script> 解析失败，表现为「控制台页面什么都没有」。"""
        import re as _re
        import shutil as _shutil
        import subprocess as _sp

        m = _re.search(r'<script>(.*?)</script>', webui.PAGE, _re.S)
        self.assertIsNotNone(m)
        js = m.group(1)
        # paintBatch 里的缩进换行必须是转义序列，不能是真实换行
        self.assertIn(r"s += '\n  ' + r.name", js)
        self.assertNotIn("s += '\n", js)
        node = _shutil.which('node')
        if node:
            fd, path = tempfile.mkstemp(suffix='.js')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                    fh.write(js)
                r = _sp.run([node, '--check', path], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
            finally:
                os.unlink(path)

    def test_batch_run_validates_names_and_rejects_empty(self):
        from unittest import mock
        with mock.patch("threading.Thread") as th:
            out = self.control.batch_run([])
            self.assertFalse(out["ok"])
            out = self.control.batch_run(["boss_a", "不存在"])
            self.assertFalse(out["ok"])
            self.assertIn("不存在", out["why"])
            self.assertFalse(th.called)
            out = self.control.batch_run(["boss_a", "daily_sign"], gap=2)
            self.assertTrue(out["ok"])
            self.assertEqual(out["total"], 2)
            self.assertEqual(out["gap"], 2.0)
            self.assertTrue(th.called)  # 后台线程启动，不卡 HTTP

    def test_batch_worker_runs_in_order_with_gap(self):
        from unittest import mock
        calls = []
        def fake_run(name, execute):
            calls.append(name)
            return {"status": "sent"}
        with mock.patch.object(self.control, "run_task", side_effect=fake_run), \
             mock.patch.object(webui, "_batch_sleep") as sleeper:
            self.control._batch_worker(["boss_a", "daily_sign", "zhengba_a"], True, 2.0)
        self.assertEqual(calls, ["boss_a", "daily_sign", "zhengba_a"])
        self.assertEqual(sleeper.call_count, 2)  # 间隔只在任务之间，不是每个都睡
        sleeper.assert_called_with(2.0)
        snap = self.control.batch_status()
        self.assertFalse(snap["running"])
        self.assertEqual(snap["index"], 3)
        self.assertEqual([r["name"] for r in snap["results"]], calls)

    def test_batch_worker_records_error_and_keeps_going(self):
        from unittest import mock
        def fake_run(name, execute):
            if name == "boss_a":
                raise RuntimeError("boom")
            return {"status": "sent"}
        with mock.patch.object(self.control, "run_task", side_effect=fake_run), \
             mock.patch.object(webui, "_batch_sleep"):
            self.control._batch_worker(["boss_a", "daily_sign"], True, 0)
        snap = self.control.batch_status()
        self.assertEqual(len(snap["results"]), 2)
        self.assertEqual(snap["results"][0]["status"], "error")
        self.assertEqual(snap["results"][1]["status"], "sent")

    def test_status_exposes_batch_and_target(self):
        s = self.control.status()
        self.assertIn("batch", s)
        self.assertIn("target", s)
        self.assertTrue(s["batch"]["running"] is False)

    def test_cannot_start_two_batches(self):
        from unittest import mock
        with mock.patch("threading.Thread"):
            self.assertTrue(self.control.batch_run(["boss_a"])["ok"])
            out = self.control.batch_run(["daily_sign"])
            self.assertFalse(out["ok"])
            self.assertIn("还在执行", out["why"])

    def test_batch_status_get_route(self):
        # /api/batch/status 是 GET 查询（曾误挂在 POST 上导致 404）
        src = open(webui.__file__, encoding="utf-8").read()
        get_block = src.split("def do_GET(self):", 1)[1].split("def do_POST(self):", 1)[0]
        post_block = src.split("def do_POST(self):", 1)[1]
        self.assertIn('"/api/batch/status"', get_block)
        self.assertNotIn('"/api/batch/status"', post_block.split("# /api/tasks/<name>", 1)[0])


class TestZhenlingAwakenConfig(unittest.TestCase):
    """2026-11-28：一键觉醒阵灵专属配置页与网页覆盖。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="webui_awaken_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)
        self.control = webui.Control(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_task_row_exposes_defaults_and_overrides(self):
        row = next(r for r in webui.task_rows(self.cfg, self.state)
                   if r["name"] == "zhenling_auto")
        self.assertEqual(row["awaken_slots_default"], [10, 3])
        self.assertEqual(row["awaken_slots"], [10, 3])
        self.assertEqual((row["awaken_count"], row["awaken_min_stock"],
                          row["awaken_max_progress"]), (10, 20, 65))
        self.assertEqual(row["command"], "一键觉醒阵灵#{slot}#{count}")

        self.control.set_task_cfg("zhenling_auto", {
            "awaken_slots": [1, 2], "awaken_count": 5,
            "awaken_min_stock": 30, "awaken_max_progress": 60})
        self.state.refresh_task_cfg()   # 页面另开 State 写盘，长驻 State 每轮刷新
        row = next(r for r in webui.task_rows(self.cfg, self.state)
                   if r["name"] == "zhenling_auto")
        self.assertEqual(row["awaken_slots"], [1, 2])
        self.assertEqual(row["awaken_slots_default"], [10, 3])
        self.assertEqual((row["awaken_count"], row["awaken_min_stock"],
                          row["awaken_max_progress"]), (5, 30, 60))

    def test_page_has_awaken_controls(self):
        for needle in ("一键觉醒阵灵配置", "id=\"t-awaken-slots\"",
                       "id=\"t-awaken-count\"", "id=\"t-awaken-min-stock\"",
                       "id=\"t-awaken-max-progress\"", "body.awaken_slots"):
            self.assertIn(needle, webui.PAGE)


class TestCardHome(unittest.TestCase):
    """2026-11-23：大卡片宫格首页 —— 点分组卡片进任务列表，再点进详情。"""

    def setUp(self):
        with open(webui.__file__, encoding="utf-8") as fh:
            self.src = fh.read()

    def _group_tasks(self):
        """从页面 JS 里解析 CARD_GROUPS 的 tasks 数组，核对任务覆盖。"""
        import re as _re
        block = self.src.split("const CARD_GROUPS = [", 1)[1].split("];", 1)[0]
        names = []
        for m in _re.finditer(r"tasks:\[([^\]]*)\]", block):
            names += _re.findall(r"'([^']+)'", m.group(1))
        return names

    def test_all_tasks_covered_exactly_once(self):
        grouped = self._group_tasks()
        cfg = Config.load(os.path.join(os.path.dirname(webui.__file__), "..", "config.yaml"))
        real = [t["name"] for t in cfg.tasks]
        self.assertEqual(len(grouped), len(set(grouped)), "任务被重复分到多个分组")
        self.assertEqual(sorted(grouped), sorted(real), "分组任务与 config.yaml 不一致（遗漏或多出）")

    def test_home_grid_and_navigation(self):
        self.assertIn("let TASKS = [], CUR = 'home'", self.src)
        self.assertIn("CARD_GROUPS = [", self.src)
        self.assertIn("function homeHtml(){", self.src)
        self.assertIn("function groupHtml(gid){", self.src)
        self.assertIn("class=\"home-card\"", self.src)
        self.assertIn('onclick="switchTab(\'${g.id}\')"', self.src)
        self.assertIn("← 返回首页", self.src)
        self.assertIn("← 返回分组", self.src)
        # 顶部不再把 37 个任务堆成小标签
        self.assertNotIn("for (const t of TASKS) items.push", self.src)
        self.assertIn("['home','首页']", self.src)

    def test_group_status_polling(self):
        # 分组卡片上的任务状态随 2 秒轮询刷新
        self.assertIn("if (isGroup(CUR)){", self.src)
        self.assertIn("set('gt-due-'+n,", self.src)


class TestAnimeTheme(unittest.TestCase):
    """2026-11-23：控制台动漫卡片主题 + tab 立绘静态资源路由。"""

    def setUp(self):
        with open(webui.__file__, encoding="utf-8") as fh:
            self.src = fh.read()

    def test_asset_route_whitelists_only_tab_images(self):
        self.assertIn("def _asset(self, name):", self.src)
        get_block = self.src.split("def do_GET(self):", 1)[1].split("def do_POST(self):", 1)[0]
        self.assertIn('self.path.startswith("/assets/")', get_block)
        for n in ("overview.png", "logs.png", "liujie.png", "mission.png"):
            self.assertIn('"%s"' % n, self.src)

    def test_tabs_bind_avatar_images(self):
        self.assertIn("const TAB_AVATARS = {", self.src)
        for n in ("overview", "logs", "liujie", "mission"):
            self.assertIn("/assets/%s.png" % n, self.src)
        self.assertIn('<img src="${TAB_AVATARS[k]}"', self.src)

    def test_anime_theme_css_present(self):
        # 主题关键字：渐变标题、玻璃拟态、tab 头像圆角、渐变按钮
        for kw in ("linear-gradient(100deg,#ff6fa5", "backdrop-filter:blur",
                   ".tab img{", "border-radius:16px"):
            self.assertIn(kw, self.src)

    def test_assets_exist_on_disk(self):
        asset_dir = os.path.join(os.path.dirname(webui.__file__), "assets")
        for n in ("overview", "logs", "liujie", "mission"):
            self.assertTrue(os.path.exists(os.path.join(asset_dir, n + ".png")), n)

    def test_page_disables_browser_cache(self):
        # 2026-11-23：页面改版后用户截图仍是旧深色表格页 —— Chrome 缓存了首页。
        # 双保险：HTTP 响应头 + HTML meta，刷新即拿新版主题。
        self.assertIn('self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")', self.src)
        self.assertIn('self.send_header("Pragma", "no-cache")', self.src)
        self.assertIn('self.send_header("Expires", "0")', self.src)
        self.assertIn('<meta http-equiv="Cache-Control" content="no-store, no-cache, must-revalidate">', webui.PAGE)
        self.assertIn('<meta http-equiv="Pragma" content="no-cache">', webui.PAGE)


class TestZhenhunCheckboxPicker(unittest.TestCase):
    """2026-11-23：挑战镇魂编号从手输文本改为 1~10 可视化勾选。"""

    def setUp(self):
        with open(webui.__file__, encoding="utf-8") as fh:
            self.src = fh.read()

    def test_form_renders_ten_checkbox_chips(self):
        # 生成 1~10 个勾选芯片，容器 id 仍为 zh-targets（API 契约不变）
        self.assertIn('id="zh-targets">${Array.from({length:10}', self.src)
        self.assertIn('zhSlotHtml(i+1)', self.src)
        self.assertIn("id=\"zh-slot-${n}\"", self.src)

    def test_no_more_free_text_input(self):
        # 旧的「例如 1 3 6」文本框应被移除，避免两套输入并存
        self.assertNotIn('placeholder="例如 1 3 6"', self.src)
        self.assertNotIn('raw.split(', self.src)

    def test_save_reads_checked_boxes(self):
        self.assertIn("box.querySelectorAll('input:checked')", self.src)
        self.assertIn(".map(x => Number(x.value))", self.src)
        # 空数组 = 撤销覆盖（后端语义保持）
        self.assertIn("targets: targets,   // 空 = 撤销覆盖", self.src)

    def test_polling_syncs_checkbox_state(self):
        self.assertIn("function setZhTargets(targets){", self.src)
        self.assertIn("setZhTargets(m.zhenhun.targets)", self.src)
        self.assertNotIn("zi.value = m.zhenhun.targets", self.src)


class TestTargetOverride(unittest.TestCase):
    """用户 2026-11-22：群名可在网页配置，写 .wxmacro 覆盖文件，不被同步冲掉。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="webui_target_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_override_file_name_and_location(self):
        import os as _os
        self.assertEqual(safety.TARGET_OVERRIDE_FILE, "target_override.json")
        state = safety.State(self.cfg)
        self.assertTrue(_os.path.abspath(state.cfg.state_dir).endswith(".wxmacro"))

    def test_set_and_get_target(self):
        control = webui.Control(self.cfg)
        out = control.set_target(["星辰备用群", "部落常驻"])
        self.assertTrue(out["ok"])
        self.assertEqual(out["title_contains"], ["星辰备用群", "部落常驻"])
        got = control.get_target()
        self.assertEqual(got["title_contains"], ["星辰备用群", "部落常驻"])
        self.assertEqual(got["source"], "web")

    def test_verify_target_uses_override(self):
        from unittest import mock
        from wxmacro import ocr
        control = webui.Control(self.cfg)
        control.set_target(["我的新群"])
        fake_lines = [type("L", (), {"text": "我的新群(20)", "x": 0.3, "w": 0.3})()]
        with mock.patch.object(ocr, "recognize", return_value=fake_lines):
            info = safety.verify_target(self.cfg, [object()])
        self.assertEqual(info["matched"], "我的新群")

    def test_empty_override_rejected(self):
        control = webui.Control(self.cfg)
        out = control.set_target([])
        self.assertFalse(out["ok"])
        self.assertIn("不能为空", out["why"])

    def test_bad_override_file_falls_back_to_config(self):
        import json as _json
        import os as _os
        safety.State(self.cfg)  # 触发 .wxmacro 目录创建
        path = _os.path.join(self.cfg.state_dir, safety.TARGET_OVERRIDE_FILE)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("not json {")
        self.assertEqual(safety.target_needles(self.cfg), ["部落4~15本①群"])


class TestLiujieConsole(unittest.TestCase):
    """用户 2026-11-22：控制台新增「争霸榜首」页，可查每一场第 1 名。"""

    BOARD_FO = ("六界榜单 神话-凌阙 @sky ==i六界实时积分ial== "
                "佛教:27.07亿 妖族:24.93亿 道教:24.87亿 巫教:24.87亿 神族:24.47亿 龙族:24.20亿 "
                "==路六界已结算密==")
    BOARD_YAO = ("六界榜单 ==i六界实时积分il== "
                 "妖族:23.20亿 佛教:22.53亿 道教:21.87亿 巫教:21.40亿 神族:20.27亿 龙族:20.27亿 "
                 "==路六界已结算密==")

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="webui_liujie_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML.replace(
                "  amount: 1000000\n",
                "  amount: 1000000\n  skip_last_winner: true\n  skip_winner_on_append: true\n"))
        self.cfg = Config.load(self.cfg_path)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _write_rounds(self, rows):
        import json

        os.makedirs(self.cfg.state_dir, exist_ok=True)
        with open(os.path.join(self.cfg.state_dir, "liujie.jsonl"), "w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def test_page_has_tab_table_and_api(self):
        self.assertIn("['liujie','争霸榜首']", webui.PAGE)
        self.assertIn("/api/liujie/rounds", webui.PAGE)
        self.assertIn("function liujieHtml()", webui.PAGE)
        self.assertIn("function fetchLiujie()", webui.PAGE)
        self.assertIn("lj-rounds", webui.PAGE)
        self.assertIn("liujie_first:'六界榜首'", webui.PAGE)

    def test_payload_has_prediction_and_amount_policy(self):
        d = webui.liujie_rounds_payload(self.cfg)
        p = d["prediction"]
        self.assertIn(p["faction"], ("神", "佛", "道", "巫", "妖", "龙"))
        self.assertEqual(p["amount"], 10000000)   # 首场 1000 万
        self.assertEqual(d["bet_default"], 10000000)
        self.assertEqual(d["bet_win_min"], 5000000)   # 三档中档（2026-11-23）
        self.assertEqual(d["bet_after_loss"], 1000000)
        self.assertTrue(d["use_prediction"])
        self.assertIn("wins", d["stats"])
        self.assertIn("lj-predict", webui.PAGE)
        self.assertIn("lj-amount", webui.PAGE)
        self.assertIn("我押阵营 / 金额", webui.PAGE)

    def test_page_shows_peer_faction_line(self):
        """2026-11-23：争霸页要能看出对家（VM）为啥让本机换了阵营。
        2026-11-24：两台 VM 各写一份台账，页面逐台列出（peerParts）。"""
        self.assertIn('id="lj-peer"', webui.PAGE)
        self.assertIn("set('lj-peer'", webui.PAGE)
        self.assertIn("对家已押", webui.PAGE)
        self.assertIn("读不到共享文件", webui.PAGE)
        self.assertIn("pr.peers", webui.PAGE)   # 两台 VM 逐台展示
        self.assertIn("peerParts", webui.PAGE)
        d = webui.liujie_rounds_payload(self.cfg)
        self.assertIn("avoid_peer", d)          # 本机没开就显示「未开启」
        self.assertIn("peer", d)

    def test_strategy_switch_follow_winner(self):
        """2026-11-23 用户选 A：控制台可切「跟随上一场榜首」，下一场立即生效。"""
        self.assertIn('id="lj-strategy"', webui.PAGE)
        self.assertIn("saveLjStrategy(", webui.PAGE)
        self.assertIn("/api/liujie/strategy", webui.PAGE)
        self.assertIn("跟随上一场榜首", webui.PAGE)
        self._write_rounds([
            {"ts": "2026-11-23T17:50:12", "event": "round",
             "ranked": [{"faction": "佛", "score": 2607000000}],
             "first": {"faction": "佛", "name": "佛教", "score": 2607000000},
             "blob": self.BOARD_FO, "scored": None},
        ])
        before = webui.liujie_rounds_payload(self.cfg)
        self.assertEqual(before["strategy"], "avoid")
        self.assertNotEqual(before["prediction"]["faction"], "佛")

        control = webui.Control(self.cfg)
        out = control.set_liujie_strategy("follow")
        self.assertTrue(out["ok"])
        self.assertEqual(out["strategy"], "follow")
        self.assertTrue(out["override"])

        after = webui.liujie_rounds_payload(self.cfg)
        self.assertEqual(after["strategy"], "follow")
        self.assertTrue(after["strategy_override"])
        self.assertEqual(after["prediction"]["faction"], "佛")
        self.assertEqual(after["prediction"]["follow_winner"], "佛教")

        # 空值 = 撤销覆盖，回退 config.yaml（这里没写 strategy → 旧规则 avoid）
        back = control.set_liujie_strategy("")
        self.assertEqual(back["strategy"], "avoid")
        self.assertFalse(back["override"])

    def test_strategy_switch_rejects_bad_value(self):
        control = webui.Control(self.cfg)
        out = control.set_liujie_strategy("allin")
        self.assertFalse(out["ok"])
        self.assertIn("allin", out["why"])
        self.assertEqual(webui.liujie_rounds_payload(self.cfg)["strategy"], "avoid")

    def test_payload_prediction_excludes_last_winner(self):
        self._write_rounds([
            {"ts": "2026-11-22T11:50:12", "event": "round",
             "ranked": [{"faction": "佛", "score": 2707000000}],
             "first": {"faction": "佛", "name": "佛教", "score": 2707000000},
             "blob": self.BOARD_FO, "scored": "lose"},
        ])
        d = webui.liujie_rounds_payload(self.cfg)
        self.assertNotEqual(d["prediction"]["faction"], "佛")
        self.assertEqual(d["prediction"]["exclude"], "佛")
        self.assertEqual(d["rounds"][0]["bet"], {})
        self.assertIn("排除上场榜首佛教", d["prediction"]["reason"])

    def test_payload_empty_ledger(self):
        d = webui.liujie_rounds_payload(self.cfg)
        self.assertEqual(d["rounds"], [])
        self.assertEqual(d["round_count"], 0)
        self.assertEqual(d["valid_count"], 0)
        self.assertIsNone(d["latest_valid"])
        self.assertEqual(d["exclude"]["name"], "—")
        self.assertTrue(d["skip_last_winner"])
        self.assertTrue(d["skip_winner_on_append"])

    def test_payload_recovers_history_and_excludes_last_winner(self):
        self._write_rounds([
            {"ts": "2026-11-20T11:50:38", "event": "round", "ranked": [],
             "blob": self.BOARD_YAO, "scored": None},
            {"ts": "2026-11-21T13:50:58", "event": "round", "ranked": [],
             "blob": self.BOARD_FO, "scored": "lose"},
        ])
        d = webui.liujie_rounds_payload(self.cfg)
        self.assertEqual(d["round_count"], 2)
        self.assertEqual(d["valid_count"], 2)
        self.assertEqual(d["latest_valid"]["first"], "佛教")
        self.assertEqual(d["rounds"][0]["first"], "佛教")
        self.assertTrue(d["rounds"][0]["recovered"])
        self.assertEqual(len(d["rounds"][0]["ranked"]), 6)
        self.assertEqual(d["rounds"][0]["scored"], "lose")
        self.assertEqual(d["rounds"][1]["first"], "妖族")
        self.assertEqual(d["exclude"]["name"], "佛教")  # 下一场应援排除最近榜首

    def test_payload_keeps_new_first_field(self):
        self._write_rounds([
            {"ts": "2026-11-22T11:50:12", "event": "round",
             "ranked": [{"faction": "巫", "score": 2547000000}],
             "first": {"faction": "巫", "name": "巫教", "score": 2547000000},
             "blob": self.BOARD_FO, "scored": None},
        ])
        d = webui.liujie_rounds_payload(self.cfg)
        self.assertEqual(d["rounds"][0]["first"], "巫教")
        self.assertFalse(d["rounds"][0]["recovered"])
        self.assertEqual(d["exclude"]["name"], "巫教")

    def test_payload_normalizes_legacy_faction_name(self):
        # 旧台账行里存的是「巫族」，不改历史文件，展示时统一成官方「巫教」
        self._write_rounds([
            {"ts": "2026-11-21T11:50:59", "event": "round",
             "ranked": [{"faction": "巫", "score": 2547000000}],
             "first": {"faction": "巫", "name": "巫族", "score": 2547000000},
             "blob": self.BOARD_FO, "scored": None},
        ])
        d = webui.liujie_rounds_payload(self.cfg)
        self.assertEqual(d["rounds"][0]["first"], "巫教")
        self.assertEqual(d["exclude"]["name"], "巫教")

    def test_unreadable_round_does_not_hide_last_valid_winner(self):
        self._write_rounds([
            {"ts": "2026-11-21T13:50:58", "event": "round", "ranked": [],
             "blob": self.BOARD_FO, "scored": "lose"},
            {"ts": "2026-11-21T15:50:42", "event": "round", "ranked": [],
             "blob": "正在路上,途中不能探索 技能 六界榜单", "scored": None},
        ])
        d = webui.liujie_rounds_payload(self.cfg)
        self.assertEqual(d["round_count"], 2)
        self.assertEqual(d["valid_count"], 1)
        self.assertFalse(d["rounds"][0]["has_first"])
        self.assertEqual(d["latest_valid"]["first"], "佛教")
        self.assertEqual(d["exclude"]["name"], "佛教")

    def test_control_backfills_winner_and_status_exposes_it(self):
        self._write_rounds([
            {"ts": "2026-11-21T13:50:58", "event": "round", "ranked": [],
             "blob": self.BOARD_FO, "scored": "lose"},
        ])
        control = webui.Control(self.cfg)
        saved = safety.State(self.cfg).data["liujie_last_winner"]
        self.assertEqual(saved["name"], "佛教")
        self.assertEqual(saved["source"], "ledger")
        self.assertEqual(control.status()["liujie_exclude"], "佛教")

    def test_payload_reports_disabled_skip_switch(self):
        self.cfg.liujie["skip_last_winner"] = False
        self.cfg.liujie["skip_winner_on_append"] = False
        d = webui.liujie_rounds_payload(self.cfg)
        self.assertFalse(d["skip_last_winner"])
        self.assertFalse(d["skip_winner_on_append"])


class TestRealLabels(unittest.TestCase):
    """真实 config.yaml 的每条任务都要有中文显示名。"""

    @classmethod
    def setUpClass(cls):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.yaml")
        cls.cfg = Config.load(path)

    def test_every_task_has_chinese_label(self):
        import re

        for task in self.cfg.tasks:
            label = task.get("label") or ""
            self.assertTrue(re.search(r"[\u4e00-\u9fff]", label), task["name"])


class TestControlParallel(unittest.TestCase):
    """秘境与定时循环可并行（用户 2026-11-20：两个 24 小时任务一起跑）。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="webui_ctl_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_start_scheduler_does_not_stop_mission(self):
        from unittest import mock
        from wxmacro import scheduler

        c = webui.Control(self.cfg)
        with mock.patch.object(scheduler, "run_loop", return_value=None), \
             mock.patch.object(c.mission, "stop") as stop:
            self.assertTrue(c.start_scheduler())
            stop.assert_not_called()

    def test_start_mission_while_scheduler_running(self):
        from unittest import mock
        from wxmacro import scheduler

        c = webui.Control(self.cfg)
        with mock.patch.object(scheduler, "run_loop", return_value=None):
            c.start_scheduler()
        with mock.patch.object(c.mission, "start", return_value=True):
            self.assertTrue(c.start_mission())


class TestConsoleStartup(unittest.TestCase):
    """启动时自动打开控制台页面：真实端口落盘 + 打开动作本身不能拖垮服务。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="webui_start_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def read_port(self):
        with open(webui.port_file_path(self.cfg), "r", encoding="utf-8") as fh:
            return fh.read().strip()

    def test_port_file_roundtrip_and_only_removes_own_port(self):
        webui.write_port_file(self.cfg, 8799)
        self.assertEqual(self.read_port(), "8799")
        webui.remove_port_file(self.cfg, 8800)
        self.assertEqual(self.read_port(), "8799")  # 别的实例写的端口不能被误删
        webui.remove_port_file(self.cfg, 8799)
        self.assertFalse(os.path.exists(webui.port_file_path(self.cfg)))

    def test_open_console_uses_native_open_on_macos(self):
        from unittest import mock

        url = "http://127.0.0.1:8765/"
        with mock.patch.object(webui.sys, "platform", "darwin"), \
             mock.patch.object(webui.subprocess, "Popen") as popen, \
             mock.patch.object(webui.webbrowser, "open") as wb:
            self.assertTrue(webui.open_console(url))
        self.assertEqual(popen.call_args[0][0], ["open", url])
        wb.assert_not_called()

    def test_open_console_falls_back_to_webbrowser(self):
        from unittest import mock

        url = "http://127.0.0.1:8766/"
        with mock.patch.object(webui.sys, "platform", "linux"), \
             mock.patch.object(webui.subprocess, "Popen", side_effect=OSError), \
             mock.patch.object(webui.webbrowser, "open", return_value=True) as wb:
            self.assertTrue(webui.open_console(url))
        wb.assert_called_once_with(url)

    def test_open_console_failure_never_raises(self):
        from unittest import mock

        with mock.patch.object(webui.sys, "platform", "linux"), \
             mock.patch.object(webui.webbrowser, "open", side_effect=RuntimeError("no browser")):
            self.assertFalse(webui.open_console("http://127.0.0.1:8765/"))

    def test_serve_writes_actual_port_and_schedules_browser_open(self):
        from unittest import mock

        httpd = mock.MagicMock()
        httpd.server_address = ("127.0.0.1", 8799)
        httpd.serve_forever.return_value = None
        timer = mock.MagicMock()
        with mock.patch.object(webui, "ThreadingHTTPServer", return_value=httpd), \
             mock.patch.object(webui.threading, "Timer", return_value=timer) as mk_timer, \
             mock.patch.object(webui, "remove_port_file") as rm:
            self.assertEqual(webui.serve(self.cfg, port=8799, open_browser=True), 0)
        self.assertEqual(self.read_port(), "8799")
        self.assertEqual(mk_timer.call_args.args[0], 0.3)
        self.assertIs(mk_timer.call_args.args[1], webui.open_console)
        self.assertEqual(mk_timer.call_args.kwargs["args"], ("http://127.0.0.1:8799/",))
        timer.start.assert_called_once_with()
        httpd.server_close.assert_called_once_with()
        rm.assert_called_once_with(self.cfg, 8799)

    def test_serve_no_browser_does_not_schedule_open(self):
        from unittest import mock

        httpd = mock.MagicMock()
        httpd.server_address = ("127.0.0.1", 8799)
        httpd.serve_forever.return_value = None
        with mock.patch.object(webui, "ThreadingHTTPServer", return_value=httpd), \
             mock.patch.object(webui.threading, "Timer") as mk_timer, \
             mock.patch.object(webui, "remove_port_file"):
            webui.serve(self.cfg, port=8799, open_browser=False)
        mk_timer.assert_not_called()

    def _serve_capture_threads(self, cfg):
        """跑一次 serve，返回被创建的 threading.Thread 实例列表（不真的启动）。"""
        from unittest import mock

        httpd = mock.MagicMock()
        httpd.server_address = ("127.0.0.1", 8799)
        httpd.serve_forever.return_value = None
        made = []
        def fake_thread(*a, **kw):
            t = mock.MagicMock()
            t.kwargs = kw
            made.append(t)
            return t
        with mock.patch.object(webui, "ThreadingHTTPServer", return_value=httpd), \
             mock.patch.object(webui.threading, "Timer"), \
             mock.patch.object(webui.threading, "Thread", side_effect=fake_thread), \
             mock.patch.object(webui, "remove_port_file"):
            webui.serve(cfg, port=8799, open_browser=False)
        return made

    def test_serve_autostarts_scheduler_when_enabled(self):
        # 2026-11-23：webui.autostart_scheduler=true → 服务启动即拉起定时循环，
        # 不再依赖脚本 curl / 手动点网页按钮。
        self.cfg.raw["webui"] = {"autostart_scheduler": True}
        made = self._serve_capture_threads(self.cfg)
        auto = [t for t in made if t.kwargs.get("name") == "scheduler-autostart"]
        self.assertEqual(len(auto), 1)
        self.assertTrue(auto[0].kwargs.get("daemon"))
        auto[0].start.assert_called_once_with()

    def test_serve_does_not_autostart_by_default(self):
        # 精简配置没有 webui 段 → 不误起线程（单测/回退安全）。
        self.cfg.raw.pop("webui", None)
        made = self._serve_capture_threads(self.cfg)
        self.assertFalse([t for t in made if t.kwargs.get("name") == "scheduler-autostart"])

    def test_serve_does_not_autostart_when_disabled(self):
        self.cfg.raw["webui"] = {"autostart_scheduler": False}
        made = self._serve_capture_threads(self.cfg)
        self.assertFalse([t for t in made if t.kwargs.get("name") == "scheduler-autostart"])


class TestMissionFollowsScheduler(unittest.TestCase):
    """用户 2026-11-22：秘境任务不需要单独启动，跟定时循环一起起。"""

    FOLLOW = "mission: {follow_scheduler: true}\n"

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="webui_follow_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML + "\n" + self.FOLLOW)
        self.cfg = Config.load(self.cfg_path)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_start_scheduler_auto_starts_mission(self):
        from unittest import mock

        from wxmacro import scheduler

        c = webui.Control(self.cfg)
        with mock.patch.object(scheduler, "run_loop", return_value=None), \
             mock.patch.object(c.mission, "start", return_value=True) as start:
            self.assertTrue(c.start_scheduler())
        start.assert_called_once_with()
        self.assertTrue(any(
            r.get("event") == "ui" and "随定时循环自动启动秘境任务" in str(r.get("detail"))
            for r in webui._tail_logs(self.cfg, lines=20)
        ))

    def test_stop_scheduler_stops_mission_when_follow(self):
        """2026-11-23 用户：停止按钮不起作用。

        秘境随 follow_scheduler 自动起，停止必须一起停，否则页面上按了停止、
        微信还在被操作。改成与启动对称：一起起、一起停。
        """
        from unittest import mock

        c = webui.Control(self.cfg)
        with mock.patch.object(c.mission, "stop", return_value=True) as stop:
            out = c.stop_scheduler()
        stop.assert_called_once_with()
        self.assertTrue(out["ok"])
        self.assertTrue(out["mission_stopped"])
        self.assertTrue(any(
            "停止定时循环并停秘境" in str(r.get("detail"))
            for r in webui._tail_logs(self.cfg, lines=20)
        ))

    def test_stop_scheduler_broadcasts_global_stop_to_disk(self):
        """2026-11-26 用户：两端点停止都不起作用。

        旧版只置进程内 Event，同机残留实例/后台线程读不到；停止必须落盘广播。
        """
        from unittest import mock

        from wxmacro import scheduler

        c = webui.Control(self.cfg)
        before = scheduler.current_stop_epoch(self.cfg)
        with mock.patch.object(c.mission, "stop", return_value=True):
            out = c.stop_scheduler()
        sig = scheduler.read_stop_signal(self.cfg)
        self.assertTrue(sig["active"])
        self.assertEqual(sig["epoch"], before + 1)
        self.assertEqual(out["stop_epoch"], before + 1)
        # 任何在停止前启动的线程都应被拦住
        self.assertTrue(scheduler.global_stopped(self.cfg, before))
        # 停止后启动的新线程不被上一轮标志挡住
        self.assertFalse(scheduler.global_stopped(self.cfg, before + 1))

    def test_mission_send_wait_respects_another_instances_stop(self):
        """另一个实例点停止后，本实例的秘境线程不能再发指令。"""
        from unittest import mock

        from wxmacro import scheduler

        c = webui.Control(self.cfg)
        m = c.mission
        # 本线程在 epoch=N 启动；另一个实例随后把 epoch 推到 N+1
        m._stop_epoch = scheduler.current_stop_epoch(self.cfg)
        scheduler.request_global_stop(self.cfg, by="other-instance")
        with mock.patch.object(m, "_type") as typ:
            self.assertEqual(m.send_wait("秘境", timeout=0.1), "")
        typ.assert_not_called()

    def test_mission_send_wait_releases_send_lock_while_waiting(self):
        """2026-12-06 用户：秘境等回复时不能一直占着全局发送锁，否则世界boss/
        争霸等定时任务会被堵在门外。锁只包住「读 pre + 打字发出」，等回复时让出。"""
        from unittest import mock

        from wxmacro import act

        c = webui.Control(self.cfg)
        m = c.mission

        class FakeLock:
            def __init__(self):
                self.depth = 0

            def acquire(self, *a, **k):
                self.depth += 1
                return True

            def release(self):
                self.depth -= 1

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *e):
                self.release()
                return False

        lock = FakeLock()
        depths = []

        def fake_reply():
            depths.append(lock.depth)
            return ""

        with mock.patch.object(act, "SEND_LOCK", lock), \
                mock.patch.object(m, "_type"), \
                mock.patch.object(m, "reply_blob", side_effect=fake_reply):
            self.assertEqual(
                m.send_wait("秘境地图", timeout=0.1,
                            accept=lambda b: "地图" in b), "")
        # 第一次读 pre 在锁内；之后等回复的轮询全部在锁外（depth==0）
        self.assertEqual(depths[0], 1)
        self.assertTrue(all(d == 0 for d in depths[1:]))
        self.assertEqual(lock.depth, 0)

    def test_stop_scheduler_leaves_mission_alone_without_follow(self):
        """follow_scheduler=false 回退旧行为：只停调度，不动秘境。"""
        from unittest import mock

        cfg = Config.load(self.cfg_path)
        cfg.raw["mission"] = {"follow_scheduler": False}
        c = webui.Control(cfg)
        with mock.patch.object(c.mission, "stop") as stop:
            out = c.stop_scheduler()
        stop.assert_not_called()
        self.assertIsNone(out["mission_stopped"])

    def test_without_flag_keeps_manual_start(self):
        """不配 follow_scheduler = 安全回退到手动启动，单测不会误起真实秘境线程。"""
        from unittest import mock

        from wxmacro import scheduler

        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        c = webui.Control(Config.load(self.cfg_path))
        with mock.patch.object(scheduler, "run_loop", return_value=None), \
             mock.patch.object(c.mission, "start") as start:
            c.start_scheduler()
        start.assert_not_called()

    def test_finished_mission_is_not_auto_restarted(self):
        """今日跑完/异常停机后再点启动，不能把「秘境」重新刷一遍。"""
        from unittest import mock

        from wxmacro import scheduler

        c = webui.Control(self.cfg)
        c.mission._finished = True
        with mock.patch.object(scheduler, "run_loop", return_value=None), \
             mock.patch.object(c.mission, "start") as start:
            c.start_scheduler()
        start.assert_not_called()
        self.assertTrue(any(
            "秘境已停机" in str(r.get("detail")) for r in webui._tail_logs(self.cfg, lines=20)
        ))

    def test_second_start_recovers_mission_and_revives_scheduler(self):
        """循环在跑时再点启动可带回被应急停掉的秘境；「停止→立刻启动」不留空壳。"""
        import threading
        from unittest import mock

        from wxmacro import scheduler

        c = webui.Control(self.cfg)
        gate = threading.Event()
        with mock.patch.object(scheduler, "run_loop", side_effect=lambda *a, **k: gate.wait(5)), \
             mock.patch.object(c.mission, "start", return_value=True) as start:
            try:
                self.assertTrue(c.start_scheduler())
                c.stop_scheduler()
                self.assertTrue(c.sched_stop.is_set())
                self.assertTrue(c.start_scheduler())
                self.assertFalse(c.sched_stop.is_set())  # 旧循环继续跑，不会悄悄退场
                self.assertTrue(c.start_scheduler())     # 秘境没在跑 → 再带一次
                self.assertEqual(start.call_count, 3)
            finally:
                gate.set()

    def test_console_has_no_manual_mission_start_button(self):
        self.assertNotIn(">启动秘境任务<", webui.PAGE)
        self.assertIn("启动定时循环（自动带起秘境）", webui.PAGE)
        self.assertIn("停止秘境（应急）", webui.PAGE)
        self.assertIn("/api/mission/stop", webui.PAGE)

    def test_console_shows_whose_reply_is_read(self):
        # 2026-11-23 17:20：页面显示「只认 @ 我」的昵称，两台机器配错能一眼看出来
        self.assertIn('id="replywho"', webui.PAGE)
        self.assertIn("回复识别：只认 @ 我（", webui.PAGE)

    def test_mac_start_scripts_no_longer_post_mission_start(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        # 2026-11-23：两个 .command 合并为单一入口「重启控制台.command」
        self.assertFalse(os.path.exists(os.path.join(root, "启动.command")),
                         "旧「启动.command」应已合并删除")
        name = "重启控制台.command"
        with open(os.path.join(root, name), encoding="utf-8") as fh:
            src = fh.read()
        # 注释里可以提旧接口，实际执行的命令行不能再有单独启动秘境
        code = "\n".join(ln for ln in src.splitlines()
                         if not ln.lstrip().startswith("#"))
        self.assertNotIn("/api/mission/start", code, name)
        self.assertIn("/api/scheduler/start", code, name)

    def test_mac_restart_script_stops_by_process_not_port(self):
        """端口顺延到 8766+ 后必须仍能停掉旧服务：按进程名匹配，不写死 8765。"""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "重启控制台.command"), encoding="utf-8") as fh:
            src = fh.read()
        code = "\n".join(ln for ln in src.splitlines()
                         if not ln.lstrip().startswith("#"))
        # 停旧服务用 pgrep 按进程名，而不是 lsof -ti tcp:8765
        self.assertIn("pgrep -f", code)
        self.assertNotIn("lsof -ti tcp:8765", code)
        # 用 detach_start.py 拉起（脱离会话 + 保辅助功能授权）
        self.assertIn("detach_start.py", code)
        # 从端口文件读真实端口并打开浏览器（解决「控制台打不开」）
        self.assertIn('PORT_FILE=".wxmacro/webui.port"', code)
        self.assertIn('open "$API/"', code)


class TestZhenhunConsole(unittest.TestCase):
    """秘境页「挑战镇魂」（2026-11-22 23:45 用户：控制台给我自己配的选项）。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="webui_zhenhun_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML.replace(
                "tasks:",
                "mission:\n  targets: [1, 3, 6]\n  zhenhun_all: true\n  targets_only: true\ntasks:"))
        self.cfg = Config.load(self.cfg_path)
        self.control = webui.Control(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_console_has_widgets(self):
        for s in ("zh-targets", "zh-mode", "saveZhenhun()", "/api/mission/zhenhun",
                  "挑战镇魂", "循环重复打（忽略「打过了」）", "每个只打一遍", "再补 2~10"):
            self.assertIn(s, webui.PAGE)

    def test_console_does_not_clobber_typing(self):
        # 2 秒轮询回填时不能踩掉用户正在改的选择：
        # 勾选芯片靠 zhDirty 守卫（改过未保存就不回填），不再用 activeElement 判断。
        self.assertIn("let zhDirty = false", webui.PAGE)
        self.assertIn("if (!zhDirty){", webui.PAGE)
        self.assertIn("setZhTargets(m.zhenhun.targets)", webui.PAGE)

    def test_api_applies_and_reports(self):
        out = self.control.set_zhenhun_cfg([2, 4, 8], "once")
        self.assertTrue(out["ok"])
        self.assertEqual(out["targets"], [2, 4, 8])
        self.assertEqual(out["mode_label"], "每个只打一遍")
        self.assertEqual(self.control.mission.targets, [2, 4, 8])
        self.assertFalse(self.control.mission.zhenhun_all)
        # 有台账：日志里能查到这次改动
        rows = webui._tail_logs(self.cfg, lines=20)
        self.assertTrue(any(r.get("action") == "mission_cfg" for r in rows))

    def test_api_rejects_bad_input_without_change(self):
        out = self.control.set_zhenhun_cfg([0], "all")
        self.assertFalse(out["ok"])
        self.assertIn("1~10", out["why"])
        self.assertEqual(self.control.mission.targets, [1, 3, 6])

    def test_api_empty_reverts_to_config(self):
        self.control.set_zhenhun_cfg([5], "all")
        out = self.control.set_zhenhun_cfg([], None)
        self.assertEqual(out["targets"], [1, 3, 6])
        self.assertEqual(out["targets_source"], "config")

    def test_status_includes_zhenhun(self):
        s = self.control.status()
        self.assertEqual(s["mission"]["zhenhun"]["targets"], [1, 3, 6])
        self.assertEqual(s["mission"]["zhenhun"]["mode"], "all")


class TestReplyNamesConsole(unittest.TestCase):
    """秘境页「回复识别」（2026-11-23 17:50 用户：只认哪个 @ 称呼要能配）。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="webui_reply_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML.replace(
                "tasks:",
                "mission:\n  reply_from: [黑神话]\n  reply_mentions: [\"@龙霸天\"]\ntasks:"))
        self.cfg = Config.load(self.cfg_path)
        self.control = webui.Control(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_console_has_widgets(self):
        for s in ('id="reply-names"', "saveReplyNames(", "/api/mission/reply",
                  "回复识别：只认 @ 我（"):
            self.assertIn(s, webui.PAGE)

    def test_api_applies_and_reports(self):
        out = self.control.set_reply_cfg("好运来")
        self.assertTrue(out["ok"])
        self.assertEqual(out["mentions"], ["@好运来"])
        self.assertEqual(out["source"], "ui")
        self.assertEqual(self.control.mission.reply_mentions, ["@好运来"])
        rows = webui._tail_logs(self.cfg, lines=20)
        self.assertTrue(any(r.get("action") == "mission_cfg" for r in rows))

    def test_api_rejects_bad_input_without_change(self):
        out = self.control.set_reply_cfg("@")
        self.assertFalse(out["ok"])
        self.assertIn("@", out["why"])
        self.assertEqual(self.control.mission.reply_mentions, ["@龙霸天"])

    def test_api_empty_reverts_to_config(self):
        self.control.set_reply_cfg("好运来")
        out = self.control.set_reply_cfg("")
        self.assertEqual(out["mentions"], ["@龙霸天"])
        self.assertEqual(out["source"], "config")

    def test_status_includes_reply(self):
        s = self.control.status()
        self.assertEqual(s["mission"]["reply"]["mentions"], ["@龙霸天"])
        self.assertEqual(s["mission"]["reply"]["from"], ["黑神话"])


class TestGainConsole(unittest.TestCase):
    """秘境页「今日探索程度 / 今日收益」（2026-11-23 用户给的两条查询指令）。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="webui_gain_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.control = webui.Control(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_console_has_widgets(self):
        for s in ("id=\"gain\"", "id=\"today\"", "查今日收益", "查今日探索",
                  "/api/mission/gain", "/api/mission/today",
                  "function gainText", "function todayText"):
            self.assertIn(s, webui.PAGE)

    def test_status_has_gain_and_today(self):
        m = self.control.status()["mission"]
        self.assertIn("gain", m)
        self.assertIn("today", m)
        self.assertIn("points", m["today"])

    def test_read_gain_refuses_when_mission_not_running(self):
        out = self.control.read_gain()
        self.assertFalse(out["ok"])
        self.assertIn("秘境没在跑", out["why"])

    def test_read_gain_starts_when_running(self):
        self.control.mission.snapshot = lambda: {"running": True}
        out = self.control.read_gain()
        self.assertTrue(out["ok"])
        self.assertTrue(out["started"])
        self.assertEqual(out["cmd"], "今日秘境收益")

    def test_read_today_starts_when_running(self):
        self.control.mission.snapshot = lambda: {"running": True}
        self.control.mission.current_realm = lambda: "巫界"
        out = self.control.read_today()
        self.assertTrue(out["ok"])
        # 指令按当前界生成，不是写死的「今日秘境神界」或占位符「今日秘境X」。
        self.assertEqual(out["cmd"], "今日秘境#巫界")

    def test_console_shows_actual_command_not_placeholder(self):
        self.assertIn("'已发送「' + (r.cmd || '今日秘境') + '」", webui.PAGE)
        self.assertNotIn("已发送「今日秘境X」", webui.PAGE)
        with open(webui.__file__, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn('"今日秘境#%s" % self.mission.current_realm()', src)


class TestTargetSettings(unittest.TestCase):
    """2026-11-23：目标群改勾选 + 默认群 + 自动切群开关，以及批量启停。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="webui_tgt_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.control = webui.Control(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_default_and_auto_switch_roundtrip(self):
        out = self.control.set_target(["部落4~15本①群", "部落4~15本2群"],
                                      default="部落4~15本2群", auto_switch=False)
        self.assertTrue(out["ok"], out)
        self.assertEqual(safety.default_target(self.cfg), "部落4~15本2群")
        self.assertFalse(safety.auto_switch_enabled(self.cfg))
        got = self.control.get_target()
        self.assertEqual(got["default"], "部落4~15本2群")
        self.assertFalse(got["auto_switch"])

    def test_default_must_be_in_selected(self):
        out = self.control.set_target(["星辰备用群"], default="别的群")
        self.assertFalse(out["ok"])
        self.assertIn("不在勾选", out["why"])

    def test_fallback_default_is_first_needle(self):
        # 没有覆盖文件时：config 没写 target.default → 回退白名单第一条
        self.assertEqual(safety.default_target(self.cfg), "部落4~15本①群")
        self.assertTrue(safety.auto_switch_enabled(self.cfg))  # 默认开

    def test_candidates_include_config_and_override(self):
        self.control.set_target(["只有我有"])
        cands = safety.target_candidates(self.cfg)
        self.assertIn("只有我有", cands)
        self.assertIn("部落4~15本①群", cands)

    def test_batch_enable_and_disable(self):
        out = self.control.set_tasks_enabled(["boss_a"], False)
        self.assertTrue(out["ok"])
        self.assertEqual(out["count"], 1)
        rows = {r["name"]: r for r in webui.task_rows(self.cfg, safety.State(self.cfg))}
        self.assertFalse(rows["boss_a"]["enabled"])
        self.control.set_tasks_enabled(["boss_a"], True)
        rows = {r["name"]: r for r in webui.task_rows(self.cfg, safety.State(self.cfg))}
        self.assertTrue(rows["boss_a"]["enabled"])

    def test_clean_at_dedup_sort_and_drop_bad(self):
        self.assertEqual(webui.clean_at(["12:00", "8:05", "12:00", "25:00", "abc", "9:5"]),
                         ["08:05", "09:05", "12:00"])

    def test_task_rows_expose_config_default_at(self):
        rows = {r["name"]: r for r in webui.task_rows(self.cfg, safety.State(self.cfg))}
        self.assertIn("at_default", rows["daily_sign"])
        self.assertFalse(rows["daily_sign"]["at_override"])


class TestStatsPageAndLogFilter(unittest.TestCase):
    """2026-11-24：新增「阵灵与材料统计」页 + 日志「只看异常」筛选。"""

    @classmethod
    def setUpClass(cls):
        import re as _re
        with open(webui.__file__, encoding="utf-8") as fh:
            cls.src = fh.read()
        m = _re.search(r'<script>(.*?)</script>', webui.PAGE, _re.S)
        cls.js = m.group(1) if m else ""

    def test_stats_page_is_wired_into_navigation(self):
        for needle in (
            "{id:'stats',",
            "['stats','阵灵与材料']",
            "'mission','stats'].indexOf(h)",
            "else if (CUR === 'stats') p.innerHTML = statsPageHtml();",
            "function statsPageHtml(){",
            "function paintStatsPage(st, m){",
            "if (CUR === 'stats'){ paintStatsPage(s.stats, m); }",
        ):
            self.assertIn(needle, self.src, needle)

    def test_stats_page_renders_all_blocks(self):
        for needle in (
            'id="st-ling-count"', 'id="st-progress-body"', 'id="st-drops-body"',
            'id="st-gain-days"', 'id="st-zhenfa-mats-body"',
            "阵灵觉醒进度", "阵法缺料", "今日秘境收益",
        ):
            self.assertIn(needle, self.js, needle)

    def test_status_exposes_zhenling_progress(self):
        self.assertIn("stats.zhenling_progress(self.cfg.state_dir)", self.src)
        self.assertIn('zl["progress"]', self.src)

    def test_log_filter_controls_and_predicate(self):
        for needle in (
            "let LOG_ROWS = [], LOG_FILTER = 'all';",
            'id="log-filter-error"',
            "function isErrorLog(e){",
            "function setLogFilter(mode){",
            "function renderLogRows(){",
            "LOG_ROWS = d.logs || [];",
        ):
            self.assertIn(needle, self.src, needle)

    def test_error_predicate_catches_screenshot_message(self):
        """截图里的「输入框校验失败」没有独立 event，靠 why 关键词也要命中。"""
        import os as _os
        import re as _re
        import shutil as _shutil
        import subprocess as _sp
        import tempfile as _tf

        node = _shutil.which("node")
        if not node:
            self.skipTest("node 未安装，跳过 JS 行为验证")
        fmt = _re.search(r"function fmtLogRow\(e\)\{.*?\n\}", self.js, _re.S)
        self.assertIsNotNone(fmt)
        start = self.js.find("const LOG_ERROR_EVENTS =")
        end = self.js.find("async function fetchLogs(){", start)
        self.assertGreater(end, start)
        snippet = self.js[start:end]
        harness = (
            "const EV_LABEL = {};\n" + fmt.group(0) + "\n" + snippet + r"""
const cases = [
  [{event:'act_failed', why:'输入框校验失败：期望 今日秘境神界，实际 '}, true],
  [{event:'sched_crash', why:'boom'}, true],
  [{event:'guard_wrong_chat', why:'非目标群'}, true],
  [{event:'sent', why:'今日秘境神界', status:'ok'}, false],
  [{event:'task_fire', task:'daily_sign', status:'sent'}, false]
];
for (const [row, want] of cases){
  if (isErrorLog(row) !== want){
    console.error('mismatch', JSON.stringify(row)); process.exit(1);
  }
}
console.log('OK');
""")
        fd, path = _tf.mkstemp(suffix=".js")
        try:
            with _os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(harness)
            r = _sp.run([node, path], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("OK", r.stdout)
        finally:
            _os.unlink(path)


class TestTaskNotesPayload(unittest.TestCase):
    """控制台「各微信号最近任务结论」：共享库关掉/连不上都要安静降级。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tasknotes_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.cfg = Config.load(self._write(YAML))

    def _write(self, text):
        path = os.path.join(self.dir, "config.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def test_disabled_when_ledger_off(self):
        d = webui.tasknotes_payload(self.cfg)
        self.assertFalse(d["on"])
        self.assertEqual(d["rows"], [])
        self.assertIn("ledger_db", d["why"])

    def test_rows_passthrough_when_enabled(self):
        cfg = Config.load(self._write(YAML + """
ledger_db:
  enabled: true
  host: 127.0.0.1
  port: 5432
  dbname: game
  user: postgres
  password: x
"""))
        rows = [{"instance": "龙霸天", "task": "zhengba_a", "status": "skipped",
                 "why": "争霸技能回复读不出，跳过本轮", "ts": "2026-11-28T15:40:00"}]
        import wxmacro.ledgerdb as db
        old = (db.available, db.recent_tasks, db.last_error)
        try:
            db.available = lambda c: True
            db.recent_tasks = lambda c, limit=60: rows
            db.last_error = lambda: ""
            d = webui.tasknotes_payload(cfg)
        finally:
            db.available, db.recent_tasks, db.last_error = old
        self.assertTrue(d["on"])
        self.assertEqual(d["rows"], rows)


if __name__ == "__main__":
    unittest.main(verbosity=2)
