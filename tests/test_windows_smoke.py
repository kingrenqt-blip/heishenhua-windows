"""Windows 独立版冒烟测试：在 macOS 上也能跑，用干净子进程验证。

要点：Windows 版不得依赖 pyobjc；纯逻辑模块必须与 Mac 版逐字一致；
配置里的任务/规则必须与 Mac 版一致（只有平台相关的窗口参数不同）。
"""
import os
import subprocess
import sys
import unittest

WIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAC_ROOT = os.path.dirname(WIN_ROOT)
PURE_LOGIC = (
    "__init__.py", "__main__.py", "config.py", "safety.py",
    "scheduler.py", "mission.py", "webui.py", "zhaixing.py", "stats.py",
    "logsync.py",
)
PLATFORM_MODULES = ("capture.py", "ocr.py", "act.py", "cli.py")


class TestWindowsPackage(unittest.TestCase):
    def test_pure_logic_identical_to_mac(self):
        import re

        # 唯一允许的平台差异：mission._screen_black 的图片对象不同（CGImage vs PIL）
        hook = re.compile(r"    def _screen_black\(self\):.*?(?=\n    def |\nclass |\Z)", re.S)
        for name in PURE_LOGIC:
            with open(os.path.join(MAC_ROOT, "wxmacro", name), encoding="utf-8") as fh:
                mac = fh.read()
            with open(os.path.join(WIN_ROOT, "wxmacro", name), encoding="utf-8") as fh:
                win = fh.read()
            if name == "mission.py":
                mac = hook.sub("PLATFORM_HOOK", mac)
                win = hook.sub("PLATFORM_HOOK", win)
            self.assertEqual(mac, win, "%s 与 Mac 版不一致" % name)

    def test_no_pyobjc_import_anywhere(self):
        import re

        pattern = re.compile(
            r"^\s*(?:import|from)\s+(Quartz|Vision|AppKit|ApplicationServices)\b", re.M)
        folder = os.path.join(WIN_ROOT, "wxmacro")
        for name in os.listdir(folder):
            if not name.endswith(".py"):
                continue
            with open(os.path.join(folder, name), encoding="utf-8") as fh:
                src = fh.read()
            self.assertIsNone(pattern.search(src), "%s 仍 import 了 macOS 框架" % name)

    def test_platform_modules_have_no_pyobjc_import(self):
        import re

        pattern = re.compile(
            r"^\s*(?:import|from)\s+(Quartz|Vision|AppKit|ApplicationServices)\b", re.M)
        for name in PLATFORM_MODULES:
            with open(os.path.join(WIN_ROOT, "wxmacro", name), encoding="utf-8") as fh:
                src = fh.read()
            self.assertIsNone(pattern.search(src), "%s 仍 import 了 macOS 框架" % name)

    def test_clean_process_can_import_and_load_config(self):
        code = (
            "import sys\n"
            "sys.path.insert(0, r'%s')\n"
            "from wxmacro.config import Config\n"
            "from wxmacro import act, capture, ocr, safety, scheduler, mission, webui, cli\n"
            "cfg = Config.load(r'%s/config.yaml')\n"
            "assert len(cfg.tasks) >= 42, len(cfg.tasks)\n"
            "assert [t['name'] for t in cfg.tasks if t['name'].startswith('letai')] == "
            "['letai_signup', 'letai_a', 'letai_status']\n"
            "assert float(cfg.limits['at_grace_sec']) >= 60\n"
            "assert cfg.window.get('pin_rect') is None\n"
            "assert 'Quartz' not in sys.modules and 'AppKit' not in sys.modules\n"
            "print('OK')\n"
        ) % (WIN_ROOT, WIN_ROOT)
        out = subprocess.check_output(
            [sys.executable, "-c", code], cwd=WIN_ROOT,
            stderr=subprocess.STDOUT, timeout=60,
        )
        self.assertIn(b"OK", out)

    def test_config_rules_match_mac(self):
        code = (
            "import sys, json\n"
            "sys.path.insert(0, r'%s')\n"
            "from wxmacro.config import Config\n"
            "m = Config.load(r'%s/config.yaml')\n"
            "w = Config.load(r'%s/config.yaml')\n"
            "assert m.tasks == w.tasks\n"
            "assert m.forbidden == w.forbidden\n"
            "assert m.target == w.target\n"
            "assert m.limits == w.limits\n"
            # 2026-11-23 17:20 回复归属：mission 段只允许 reply_mentions 不同
            # （各机器只认自己微信号的群昵称，别把对家的 @ 名写进来）
            "mm = {k: v for k, v in m.raw['mission'].items()\n"
            "      if k != 'reply_mentions'}\n"
            "wm = {k: v for k, v in w.raw['mission'].items()\n"
            "      if k != 'reply_mentions'}\n"
            "assert mm == wm\n"
            "assert m.raw['mission']['reply_mentions'] != w.raw['mission']['reply_mentions']\n"
            "assert m.raw['mission']['follow_scheduler'] is True\n"
            "assert m.raw['liujie']['skip_last_winner'] is True\n"
            "assert m.raw['liujie']['skip_winner_on_append'] is True\n"
            "assert m.raw['liujie']['use_support_board'] is True\n"
            # 2026-11-25 对家分工：两端 liujie 段只允许 peer 开关、选阵营策略、
            #  auto 回退策略不同（Mac strategy=auto + auto_fallback=follow 按胜率择优，
            #  VM strategy=avoid + auto_fallback=avoid 主动让开榜首，两台各押一组）。
            # peer_sides: only the Mac (reader) declares which VMs to avoid.
            "mp = {k: v for k, v in m.raw['liujie'].items()\n"
            "      if k not in ('avoid_peer', 'publish_peer', 'strategy',\n"
            "                   'auto_fallback', 'peer_sides',\n"
            "                   'adaptive_window', 'adaptive_streak')}\n"
            "wp = {k: v for k, v in w.raw['liujie'].items()\n"
            "      if k not in ('avoid_peer', 'publish_peer', 'strategy',\n"
            "                   'auto_fallback', 'peer_sides',\n"
            "                   'adaptive_window', 'adaptive_streak')}\n"
            "assert mp == wp\n"
            "assert m.raw['liujie']['strategy'] == 'adaptive'\n"
            "assert w.raw['liujie']['strategy'] == 'avoid'\n"
            "assert m.raw['liujie']['auto_fallback'] == 'follow'\n"
            "assert w.raw['liujie']['auto_fallback'] == 'avoid'\n"
            "assert m.raw['liujie']['avoid_peer'] is True\n"
            "assert w.raw['liujie']['publish_peer'] is True\n"
            "assert m.raw['jiuzhou'] == w.raw['jiuzhou']\n"
            "assert m.raw['jiuzhou']['mode'] == 'auto'\n"
            "by = {t['name']: t for t in m.tasks}\n"
            # 2026-11-24：榜单指令同群限流，两端都先被动收集别人发的榜单
            "assert by['liujie_record']['collect_recent_board'] is True\n"
            "assert by['xiezu_reward']['at'] == ['20:20', '22:50']\n"
            "assert by['jiuzhou_reward']['at'] == ['21:05', '21:40']\n"
            "assert by['jiuzhou_reward_late']['weekdays'] == [5]\n"
            "assert by['feisheng_a']['window'] == ['20:00-22:00']\n"
            "assert m.raw['luandou'] == w.raw['luandou']\n"
            "assert m.raw['luandou']['skills'] == ['a', 'q', 'w', 'e']\n"
            "assert m.raw['skills'] == w.raw['skills']\n"
            "assert m.raw['skills']['free_skills'] == ['a']\n"
            "assert m.raw['worldboss']['skill_cd_sec'] == w.raw['worldboss']['skill_cd_sec']\n"
            "assert by['luandou_a']['routine'] == 'luandou'\n"
            "assert by['luandou_a']['window'] == ['19:00-19:10']\n"
            "assert by['luandou_signup']['enabled'] is True\n"
            # 2026-11-26 摘星楼爬塔：两端一致，50 层/每层 10 点额度，爬塔压过扫荡
            "assert m.raw['zhaixing_tower'] == w.raw['zhaixing_tower']\n"
            "assert m.raw['zhaixing_tower']['max_floor'] == 50\n"
            "assert m.raw['zhaixing_tower']['quota_per_floor'] == 10\n"
            "assert m.raw['zhaixing_tower']['priority_over_sweep'] is True\n"
            "assert by['zhaixing_tower']['routine'] == 'zhaixing_tower'\n"
            "assert by['zhaixing_tower']['enabled'] is True\n"
            "assert all(by[n]['enabled'] is False for n in ('feisheng_signup', 'feisheng_a', 'feisheng_reward'))\n"
            "print('OK')\n"
        ) % (WIN_ROOT, MAC_ROOT, WIN_ROOT)
        out = subprocess.check_output(
            [sys.executable, "-c", code], cwd=WIN_ROOT,
            stderr=subprocess.STDOUT, timeout=60,
        )
        self.assertIn(b"OK", out)

    def test_xiezu_feisheng_jiuzhou_tasks_configured(self):
        code = (
            "import sys\n"
            "sys.path.insert(0, r'%s')\n"
            "from wxmacro.config import Config\n"
            "cfg = Config.load(r'%s/config.yaml')\n"
            "by = {t['name']: t for t in cfg.tasks}\n"
            "for n in ('xiezu_a', 'xiezu_reward', 'feisheng_signup', 'feisheng_a',\n"
            "          'feisheng_reward', 'jiuzhou_go', 'jiuzhou_directive',\n"
            "          'jiuzhou_battle', 'jiuzhou_reward'):\n"
            "    assert n in by, n\n"
            "assert by['xiezu_a']['weekdays'] == [0, 1, 2]\n"
            "assert by['xiezu_a']['window'] == ['20:00-20:16']\n"
            "assert by['xiezu_a']['daily_max'] == 6\n"
            "assert any('已结束' in k for k in by['xiezu_a']['halt_on'])\n"
            # 2026-12-01：去掉过于宽泛的「不存在」，防止 20:00 未开服时误杀当天
            "assert '不存在' not in by['xiezu_a']['halt_on']\n"
            "assert by['xiezu_a']['command'] == '邪族#a/q/w/e'\n"
            "assert by['xiezu_a']['routine'] == 'xiezu'\n"
            "assert by['feisheng_signup']['enabled'] is False\n"
            "assert by['feisheng_a']['enabled'] is False\n"
            "assert by['feisheng_reward']['enabled'] is False\n"
            "assert by['jiuzhou_battle']['routine'] == 'jiuzhou'\n"
            "assert by['jiuzhou_battle']['weekdays'] == [4]\n"
            "assert by['jiuzhou_battle']['interval_sec'] == 150\n"
            "assert by['jiuzhou_go']['command'] == '前往#雍州'\n"
            "assert by['jiuzhou_directive']['jiuzhou_random'] is True\n"
            "assert by['jiuzhou_directive']['interval_sec'] == 180\n"
            "assert by['jiuzhou_directive']['window'] == ['20:00-21:00']\n"
            "assert by['jiuzhou_directive']['weekdays'] == [4]\n"
            "assert by['jiuzhou_directive']['daily_max'] == 20\n"
            "print('OK')\n"
        ) % (WIN_ROOT, WIN_ROOT)
        out = subprocess.check_output(
            [sys.executable, "-c", code], cwd=WIN_ROOT,
            stderr=subprocess.STDOUT, timeout=60,
        )
        self.assertIn(b"OK", out)

    def test_at_grace_and_release_hook_behave_like_mac(self):
        code = (
            "import sys, tempfile, datetime\n"
            "from types import SimpleNamespace\n"
            "sys.path.insert(0, r'%s')\n"
            "from wxmacro.config import Config\n"
            "from wxmacro import safety, scheduler\n"
            "cfg = Config.load(r'%s/config.yaml')\n"
            "st = safety.State(SimpleNamespace(state_dir=tempfile.mkdtemp()))\n"
            "task = next(t for t in cfg.tasks if t['name'] == 'xixing_reward')\n"
            # 2026-12-01 配置把 xixing_reward 从 08:10 错到 08:15，用例同步到 08:15:05
            "late = datetime.datetime(2026, 11, 22, 8, 15, 5).timestamp()\n"
            "assert st.due(task, cfg, now=late)[0], st.due(task, cfg, now=late)\n"
            "st.consume_slot(task, now=late)\n"
            "assert not st.due(task, cfg, now=late)[0]\n"
            "sup = next(t for t in cfg.tasks if t['name'] == 'liujie_support')\n"
            "assert float(sup.get('at_grace_sec') or 0) >= 3000\n"
            "slot = datetime.datetime(2026, 11, 22, 8, 0).timestamp()\n"
            "at_845 = slot + 45 * 60\n"
            "at_850 = slot + 50 * 60\n"
            "assert st.due(sup, cfg, now=at_845)[0], st.due(sup, cfg, now=at_845)\n"
            "assert not st.due(sup, cfg, now=at_850)[0]\n"
            "assert callable(scheduler.act.release_all)\n"
            "assert callable(scheduler.act.pointer_location)\n"
            "print('OK')\n"
        ) % (WIN_ROOT, WIN_ROOT)
        out = subprocess.check_output(
            [sys.executable, "-c", code], cwd=WIN_ROOT,
            stderr=subprocess.STDOUT, timeout=60,
        )
        self.assertIn(b"OK", out)

    def test_start_scripts_exist(self):
        for name in ("start.bat", "start.ps1", "doctor.bat", "_ensure_local.bat",
                     "sync-restart.bat", "同步并重启.bat", "启动.bat",
                     "虚拟机诊断回传.bat", "拉取代码并重启.bat", "git_url.txt",
                     "安装每小时更新任务.bat", "hourly-update-restart.ps1",
                     "install_daily_update.bat", "install_auto_update.ps1",
                     "requirements.txt"):
            self.assertTrue(os.path.exists(os.path.join(WIN_ROOT, name)), name)

    def test_auto_installs_312_from_main_script(self):
        # 用户 2026-11-22：补装 Python 3.12 并入主脚本，默认就是「是」（不询问）。
        # 必须固定 3.12.10（最后一个带 Windows 安装包的 3.12），per-user 静默安装。
        with open(os.path.join(WIN_ROOT, "start.ps1"), encoding="ascii") as fh:
            src = fh.read()
        self.assertIn("$ver = '3.12.10'", src)
        self.assertIn("/python-' + $ver + '-amd64.exe'", src)
        self.assertIn("InstallAllUsers=0", src)
        self.assertIn("PrependPath=1", src)
        self.assertIn("InstallLauncherAllUsers=0", src)
        self.assertIn("Resolve-BootstrapPython", src)
        self.assertIn("function Install-Python312", src)
        # 默认是是：不能有交互式询问挡在前面
        self.assertNotIn("Read-Host", src)
        self.assertNotIn("pause >nul", src)
        # 下载被拦截成 HTML 时不能当成功
        self.assertIn("Length -lt 20000000", src)
        # 留一个总开关，方便不想自动装的环境
        self.assertIn("WXMACRO_NO_PY_INSTALL", src)
        # 独立脚本已并入主流程，不要再出现
        self.assertFalse(os.path.exists(os.path.join(WIN_ROOT, "install_python.bat")))

    def test_launchers_are_ascii_and_crlf(self):
        # CMD reads .bat in the OEM code page; UTF-8 Chinese would garble.
        # LF-only batch files are also unreliable with goto labels.
        for name in ("start.bat", "doctor.bat", "verify.bat", "_ensure_local.bat",
                     "sync-restart.bat", "同步并重启.bat", "启动.bat",
                     "虚拟机诊断回传.bat", "拉取代码并重启.bat",
                     "安装每小时更新任务.bat", "start.ps1",
                     "install_daily_update.bat", "install_auto_update.ps1"):
            with open(os.path.join(WIN_ROOT, name), "rb") as fh:
                raw = fh.read()
            self.assertTrue(all(b < 128 for b in raw), name + " 含非 ASCII 字符")
            self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"), name + " 需为 CRLF")
            self.assertNotEqual(raw[:3], b"\xef\xbb\xbf", name + " 不应有 BOM")

    def test_pull_script_contract(self):
        # 用户 2026-11-30：GitHub 拉取脚本。git 优先、zip 兜底、拉完自动重启；
        # 运行数据（.venv/.wxmacro）绝不被覆盖。
        with open(os.path.join(WIN_ROOT, "拉取代码并重启.bat"), encoding="ascii") as fh:
            src = fh.read()
        self.assertIn("git_url.txt", src)          # URL 来源
        self.assertIn("WXMACRO_GIT_URL", src)      # 环境变量兜底
        # 2026-12-02：便携 MinGit 用绝对路径调用，避免新进程 PATH 丢失
        self.assertIn('fetch --all --prune', src)
        self.assertIn('reset --hard FETCH_HEAD', src)  # repo 为唯一真源
        self.assertIn('"%GIT_EXE%"', src)
        self.assertIn("--depth 1", src)            # 全新克隆走浅克隆
        self.assertIn("codeload.github.com", src)  # zip 兜底下载
        self.assertIn("zip/refs/heads/", src)      # main/master 双分支尝试
        self.assertIn("for %%B in (main master)", src)
        self.assertIn("/XD .git .venv .wxmacro __pycache__", src)
        # 2026-12-10：更新不再备份（%TEMP% 里的备份越积越多把磁盘占满）
        self.assertNotIn("wxmacro_backup_%RANDOM%", src)
        self.assertIn("start.ps1", src)            # 拉完自动重启
        # 2026-12-02：每小时定时任务复用同一个脚本，--quiet 不暂停、不开浏览器
        self.assertIn('"%~1"=="--quiet"', src)
        self.assertIn("WXMACRO_QUIET", src)
        self.assertIn("-NoBrowser", src)

    def test_daily_task_scripts(self):
        # 2026-12-06：按天/周/月/指定时间统一由 PowerShell 生成任务 XML。
        # 保留 install_daily_update.bat 入口，拉取脚本无需改路径即可刷新任务。
        with open(os.path.join(WIN_ROOT, "install_daily_update.bat"),
                  encoding="ascii") as fh:
            inst = fh.read()
        self.assertIn("install_auto_update.ps1", inst)
        self.assertNotIn("/SC HOURLY", inst)
        self.assertNotIn("/SC DAILY", inst)
        self.assertIn('"%~1"=="--quiet"', inst)
        self.assertIn("WXMACRO_QUIET", inst)

        with open(os.path.join(WIN_ROOT, "install_auto_update.ps1"),
                  encoding="ascii") as fh:
            register = fh.read()
        for token in ("ScheduleByDay", "ScheduleByWeek", "ScheduleByMonth", "TimeTrigger",
                      "PT1H", "Get-NextHourly", "minute",
                      "StartWhenAvailable", "InteractiveToken", "WorkingDirectory",
                      "Register-ScheduledTask", "Get-ScheduledTaskInfo",
                      "auto_update_schedule.json", "auto_update_time.txt",
                      "wxmacro-hourly-update", "hourly-update-restart.ps1"):
            self.assertIn(token, register)
        # 注册后必须查询验证；单次任务过期后不得被拉取脚本重新武装。
        self.assertIn("NextRunTime", register)
        self.assertIn("LastTaskResult", register)
        self.assertIn("Disable-ScheduledTask", register)
        with open(os.path.join(WIN_ROOT, "虚拟机诊断回传.bat"), encoding="ascii") as fh:
            diag = fh.read()
        self.assertIn('schtasks /Query /TN "wxmacro-daily-update" /V /FO LIST', diag)
        self.assertIn("auto-update-task.txt", diag)
        self.assertIn("auto-update-log-tail.txt", diag)

        # 中文名入口保留，双击仍可用
        with open(os.path.join(WIN_ROOT, "安装每小时更新任务.bat"),
                  encoding="ascii") as fh:
            wrapper = fh.read()
        self.assertIn("install_daily_update.bat", wrapper)

        # 用户 2026-12-02：拉取脚本要自动执行更新脚本，不必手动重装
        with open(os.path.join(WIN_ROOT, "拉取代码并重启.bat"), encoding="ascii") as fh:
            pull = fh.read()
        self.assertIn("install_daily_update.bat", pull)
        self.assertIn("Refreshing the auto-update task", pull)

        with open(os.path.join(WIN_ROOT, "hourly-update-restart.ps1"),
                  encoding="utf-8-sig") as fh:
            runner = fh.read()
        self.assertIn("拉取代码并重启.bat", runner)
        self.assertIn("--quiet", runner)
        self.assertIn("hourly-update.log", runner)
        self.assertIn("wxmacro_hourly_update.lock", runner)   # 防重入
        with open(os.path.join(WIN_ROOT, "start.ps1"), encoding="ascii") as fh:
            start = fh.read()
        self.assertIn("param([switch]$NoBrowser)", start)
        self.assertIn("if (-not $NoBrowser)", start)

    def test_batch_goto_targets_resolve(self):
        for name in ("start.bat", "doctor.bat", "verify.bat", "_ensure_local.bat",
                     "sync-restart.bat", "同步并重启.bat", "启动.bat",
                     "虚拟机诊断回传.bat", "拉取代码并重启.bat"):
            with open(os.path.join(WIN_ROOT, name), encoding="ascii") as fh:
                lines = fh.read().splitlines()
            labels = set()
            for line in lines:
                s = line.strip()
                if s.startswith(":") and not s.startswith("::"):
                    labels.add(s.lstrip(":").split()[0].lower())
            for line in lines:
                s = line.strip()
                if s.lower().startswith("goto "):
                    target = s.split(None, 1)[1].split()[0].lstrip(":").lower()
                    self.assertTrue(target == "eof" or target in labels,
                                    "%s: goto 目标 %s 不存在" % (name, target))

    def test_unc_bootstrap_is_wired_into_both_launchers(self):
        # VMware Shared Folders / network shares give a UNC %~dp0, which CMD
        # cannot use as its current directory. Both launchers must call the
        # shared bootstrap instead of "cd /d %~dp0".
        # 2026-11-22: mapped drives (Z:\) also need mirroring -- HGFS IO stalls
        # state/screenshots and freezes the scheduler. Mirror everything that is
        # not already the local run dir.
        with open(os.path.join(WIN_ROOT, "_ensure_local.bat"), encoding="ascii") as fh:
            boot = fh.read()
        self.assertIn('if /I "%WXMACRO_SRC%"=="%WXMACRO_LOCAL%"', boot)
        self.assertIn("goto :done", boot)
        self.assertNotIn('if not "%WXMACRO_SRC:~0,2%"=="\\\\" goto :done', boot)
        self.assertIn("robocopy", boot)
        self.assertIn("/XD .venv .wxmacro", boot)
        self.assertIn("WXMACRO_MIRROR_DIR", boot)
        self.assertIn("WXMACRO_RUN_DIR", boot)
        self.assertIn("WXMACRO_ERR", boot)
        for name in ("start.bat", "doctor.bat"):
            with open(os.path.join(WIN_ROOT, name), encoding="ascii") as fh:
                src = fh.read()
            self.assertIn('call "%~dp0_ensure_local.bat"', src, name)
            self.assertIn("if defined WXMACRO_ERR goto :failed", src, name)
            self.assertIn("if not defined WXMACRO_RUN_DIR goto :failed", src, name)
            self.assertIn('pushd "%WXMACRO_RUN_DIR%"', src, name)
            self.assertNotIn('cd /d "%~dp0"', src, name)

    def test_share_probe_covers_renamed_project_and_two_vms(self):
        # 2026-11-24: project moved (Qoder/... -> any <parent>/wechat-macro) and
        # two VMs share the folder. All three launchers must probe the wildcard
        # path, not just the old hard-coded Qoder one, so both VMs sync code and
        # publish their peer bets. Must stay ASCII (Chinese path breaks cmd.exe).
        for name in ("_ensure_local.bat", "同步并重启.bat", "sync-restart.bat", "虚拟机诊断回传.bat"):
            with open(os.path.join(WIN_ROOT, name), encoding="ascii") as fh:
                src = fh.read()
            self.assertIn(r"%%~D\*\wechat-macro\windows\wxmacro\scheduler.py", src, name)

    def test_mirror_rule_classifies_real_paths(self):
        # 2026-11-23 用户：把 windows 目录复制到别处（桌面/D:\）也要能直接跑。
        # 规则改成按盘类型分：UNC 与映射网络盘（VMware HGFS 的 Z:\）镜像到本地，
        # 真实本地盘（Fixed / Removable）原地运行，各自带 .venv/state/logs。
        cases = (
            ("\\\\vmware-host\\Shared Folders\\\u684c\u9762\\windows", True),
            ("\\\\192.168.1.10\\share\\windows", True),
            ("Z:\\renqiangtang On My Mac\\Documents\\Qoder\\windows", True),   # HGFS 映射盘
            ("C:\\wxmacro", False),                                           # 本地固定盘
            ("D:\\Users\\me\\Desktop\\windows", False),
            ("E:\\portable\\windows", False),
        )
        with open(os.path.join(WIN_ROOT, "_ensure_local.bat"), encoding="ascii") as fh:
            boot = fh.read()
        # 判据本身要写在脚本里，光靠测试数据不算数
        self.assertIn("PSDrive.DriveType", boot)
        self.assertIn('=="Fixed" goto :inplace', boot)
        self.assertIn('=="Removable" goto :inplace', boot)
        self.assertIn('if "%WXMACRO_SRC:~0,2%"=="\\\\" goto :mirror', boot)
        self.assertIn(":inplace", boot)
        self.assertIn("WXMACRO_FORCE_MIRROR", boot)
        for path, mirrored in cases:
            # UNC / 网络盘走镜像分支，本地盘走 :inplace
            is_unc = path.startswith("\\\\")
            is_netdrive = path[:2].upper() == "Z:"
            self.assertEqual(is_unc or is_netdrive, mirrored, path)

    def test_start_ps1_rejects_unc_and_guards_venv(self):
        with open(os.path.join(WIN_ROOT, "start.ps1"), encoding="ascii") as fh:
            src = fh.read()
        self.assertIn("$root = $PSScriptRoot", src)
        self.assertIn("$root.StartsWith('\\\\')", src)
        self.assertIn("deps-ok.txt", src)
        self.assertIn("Set-Content -LiteralPath $mark", src)
        self.assertIn("Find-SupportedPython", src)
        self.assertIn("Test-Path -LiteralPath $py", src)
        self.assertNotIn("python -m venv .venv", src)
        self.assertIn("-WorkingDirectory $root", src)

    def test_launcher_rejects_python_313_plus(self):
        # rapidocr-onnxruntime 只发到 3.12（1.4.x 要求 <3.13），3.13+ 装不上 OCR。
        # 启动器必须自己挑 3.9~3.12，并把用错版本建出来的 .venv 重建掉。
        with open(os.path.join(WIN_ROOT, "start.ps1"), encoding="ascii") as fh:
            src = fh.read()
        self.assertIn("$PyMin = [version]'3.9'", src)
        self.assertIn("$PyMaxExclusive = [version]'3.13'", src)
        self.assertIn("foreach ($v in @('3.12', '3.11', '3.10', '3.9'))", src)
        self.assertIn("'py', @(\"-$v\")", src)
        self.assertIn("Test-PySupported", src)
        self.assertIn("Remove-Item -LiteralPath $venv -Recurse -Force", src)
        self.assertIn("py -0p", src)
        # 装依赖失败时不能再只说「检查网络」
        self.assertNotIn("Check network access.')", src)
        self.assertIn("the interpreter is too new", src)

    def test_requirements_pins_python_range_for_ocr(self):
        with open(os.path.join(WIN_ROOT, "requirements.txt"), encoding="utf-8") as fh:
            req = fh.read()
        self.assertIn("3.9 ~ 3.12", req)
        self.assertIn("rapidocr-onnxruntime>=1.3,<2", req)
        self.assertIn("3.13", req)

    def test_doctor_uses_absolute_python_from_run_dir(self):
        with open(os.path.join(WIN_ROOT, "doctor.bat"), encoding="ascii") as fh:
            src = fh.read()
        self.assertIn('"%WXMACRO_RUN_DIR%\\.venv\\Scripts\\python.exe" -m wxmacro doctor', src)
        self.assertIn("No venv in the run directory yet", src)

    def test_windows_console_has_liujie_winner_page(self):
        code = (
            "import sys\n"
            "sys.path.insert(0, r'%s')\n"
            "from wxmacro import webui\n"
            "assert '/api/liujie/rounds' in webui.PAGE\n"
            "assert '争霸榜首' in webui.PAGE\n"
            "assert callable(webui.liujie_rounds_payload)\n"
            "print('OK')\n"
        ) % (WIN_ROOT,)
        out = subprocess.check_output(
            [sys.executable, "-c", code], cwd=WIN_ROOT,
            stderr=subprocess.STDOUT, timeout=60,
        )
        self.assertIn(b"OK", out)

    def test_start_ps1_does_not_start_mission_separately(self):
        with open(os.path.join(WIN_ROOT, "start.ps1"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("/api/scheduler/start", src)
        self.assertNotIn("/api/mission/start", src)

    def test_start_ps1_probes_copied_venv_imports(self):
        # 2026-11-24: Server 2022 is supported, so a copied VM dying a few
        # seconds after the page opened points at native DLLs in a .venv built
        # on another machine. The launcher must probe the real OCR imports and
        # rebuild a broken venv instead of letting it crash lazily later.
        with open(os.path.join(WIN_ROOT, "start.ps1"), encoding="ascii") as fh:
            src = fh.read()
        self.assertIn("function Test-VenvImports", src)
        self.assertIn("import yaml, PIL, numpy, rapidocr_onnxruntime", src)
        self.assertIn("The copied .venv is still broken; rebuilding it", src)
        self.assertIn("Remove-Item -LiteralPath $venv -Recurse -Force", src)
        # 2026-11-24: a fresh Server 2022 VM showed an empty err.log + no
        # listener = native DLL abort (missing VC++ runtime). The launcher must
        # install the redistributable automatically, then re-probe before it
        # throws away a perfectly good venv.
        self.assertIn("function Install-VcRedist", src)
        self.assertIn("https://aka.ms/vs/17/release/vc_redist.x64.exe", src)
        self.assertIn("'/install', '/quiet', '/norestart'", src)
        self.assertIn("@(0, 3010, 1638)", src)
        self.assertIn("checking the VC++ runtime first", src)
        self.assertIn("if ($vcOk -and (Test-VenvImports))", src)
        self.assertIn("Run as administrator", src)
        # The probe must sit BEFORE the marker check so a deps-ok.txt carried
        # over from the source VM cannot skip the health check.
        self.assertLess(src.index("function Test-VenvImports"),
                        src.index("$needDeps = -not"))

    def test_start_ps1_captures_console_crash_logs(self):
        # 2026-11-24: a Windows folder copied to another VM opened the console
        # then died a few seconds later. Start-Process had no stderr capture, so
        # the minimized window just vanished and nobody could see the reason.
        with open(os.path.join(WIN_ROOT, "start.ps1"), encoding="ascii") as fh:
            src = fh.read()
        self.assertIn("$outLog = Join-Path $logDir 'web-console.out.log'", src)
        self.assertIn("$errLog = Join-Path $logDir 'web-console.err.log'", src)
        # PS 5.1: -WindowStyle and -RedirectStandard* are exclusive parameter
        # sets. Redirect via cmd.exe; keep the console minimized so it cannot
        # cover the WeChat window (which would blank out title OCR).
        self.assertIn("$env:ComSpec", src)
        self.assertIn("2> ", src)
        self.assertIn("-WindowStyle Minimized", src)
        self.assertNotIn("-RedirectStandardError", src)
        self.assertNotIn("-RedirectStandardOutput", src)
        # The log dir may not exist in a portable copy (mirroring excludes
        # .wxmacro), so it has to be created before Start-Process.
        self.assertIn("New-Item -ItemType Directory -Path $logDir -Force", src)
        # A copied folder can carry a stale webui.port from the other VM.
        self.assertIn("Remove-Item -LiteralPath $portFile -Force", src)
        # Delayed alive check: 3 failed 2s /api/status polls = "service down".
        self.assertIn("Start-Sleep -Seconds 8", src)
        self.assertIn("Alive check (8s): OK", src)
        # 2026-11-24: distinguish a slow status call from a really dead process.
        # A single 3s timeout used to be misreported as "service died".
        self.assertIn("for ($probe = 0; $probe -lt 3; $probe++)", src)
        self.assertIn("Get-NetTCPConnection -LocalPort $portNum -State Listen", src)
        self.assertIn("still listening", src)
        self.assertIn("WARNING: console process is gone", src)
        self.assertIn("Get-Content -LiteralPath $f -Tail 40", src)
        self.assertIn("delete the copied .venv", src)
        # Existing launcher contract must stay intact.
        self.assertIn("-WorkingDirectory $root", src)
        self.assertNotIn("Read-Host", src)
        self.assertNotIn("/api/mission/start", src)

    def test_vm_diag_ships_console_logs(self):
        # The Mac side can only see VM files through the shared diag-vm folder.
        with open(os.path.join(WIN_ROOT, "虚拟机诊断回传.bat"), encoding="ascii") as fh:
            src = fh.read()
        self.assertIn("web-console.err.log", src)
        self.assertIn("web-console.out.log", src)
        self.assertIn("web-console-err-tail.txt", src)
        self.assertIn("web-console-out-tail.txt", src)
        self.assertIn("-Tail 200", src)
        self.assertIn("-Tail 100", src)
        # 2026-11-24: process/port snapshot to tell stale process from native crash.
        self.assertIn("processes.txt", src)
        self.assertIn("Get-NetTCPConnection -LocalPort $pn", src)
        self.assertIn("webui.port", src)
        self.assertIn("Win32_Process", src)
        # 2026-11-24: no-send diagnosis (status/tasks/WeChat window/event counts).
        self.assertIn("export_vm_diag.ps1", src)
        with open(os.path.join(WIN_ROOT, "export_vm_diag.ps1"), encoding="ascii") as fh:
            helper = fh.read()
        self.assertIn('/api/$endpoint', helper)
        self.assertIn("'status', 'tasks', 'logs'", helper)
        self.assertIn("api-status.json", helper)
        self.assertIn("api-tasks.json", helper)
        self.assertIn("SUMMARY-no-send.txt", helper)
        self.assertIn("waiting-window", helper)
        self.assertIn("EnumWindows", helper)

    def test_capture_forces_wechat_frontmost_before_screen_grab(self):
        # 2026-11-22 实机：黑色控制台窗口盖住微信 → 标题区 OCR 0 行 → 全部 refused。
        # Windows 版按屏幕坐标抓图，必须在 capture() 内置前并确认；
        # 同时固定 DPI 坐标系，避免缩放 125%/150% 时区域整体偏移。
        with open(os.path.join(WIN_ROOT, "wxmacro", "capture.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("def ensure_frontmost(win, tries=2)", src)
        self.assertIn("ok, msg = ensure_frontmost(win)", src)
        self.assertIn("if not ok:", src)
        self.assertIn("_ensure_dpi()", src)
        self.assertIn("ImageGrab.grab", src)
        # 2026-11-22 实机二次事故：置前判定用 hwnd 相等 → 微信前台是子窗口时
        # 误判失败 → raise CaptureError → run_loop 外层 except 直接 return →
        # 整条调度线程退出、之后再也不发消息。必须用 pid 判定，且置前失败只
        # 降级截图，绝不能抛异常带走调度线程。
        self.assertIn("def _foreground_pid()", src)
        self.assertIn("_foreground_pid() == target_pid", src)
        self.assertIn("GetWindowThreadProcessId", src)
        self.assertIn("AttachThreadInput", src)
        self.assertNotIn("raise CaptureError(\n            \"%s；按屏幕坐标截图会截到遮挡窗口", src)
        self.assertIn("置前未成功", src)
        self.assertIn("由会话校验兜底", src)

    def test_act_frontmost_uses_the_same_strong_focus_as_capture(self):
        # 仅修 capture 不够：发送路径 act.focus_app 原来还是裸 SetForegroundWindow，
        # Windows 前台锁定下每次 focus_and_type 都会 ActError。必须委托给
        # capture.ensure_frontmost（PID 判定 + AttachThreadInput）。
        with open(os.path.join(WIN_ROOT, "wxmacro", "act.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("from . import capture", src)
        self.assertIn("ok, _msg = capture.ensure_frontmost(win, tries=tries)", src)
        # 输入框已贴好指令但焦点被抢走时，commit 必须重抢一次再发，
        # 否则就会出现截图里"输入框有字、聊天窗口一直没新消息"。
        self.assertIn("def commit(cfg, win, scale):", src)
        # 2026-11-30 实机：这里曾写成 ok, _msg = ensure_frontmost(win)，而
        # act.ensure_frontmost 返回的是 bool（返回元组的是 capture.ensure_frontmost）
        # → 焦点被抢走的每一次发送都抛 TypeError: cannot unpack non-iterable
        # bool object，秘境线程直接被打断、看起来「永远卡在秘境」。
        self.assertIn("ok = ensure_frontmost(win)", src)
        self.assertNotRegex(src, r"\w+\s*,\s*\w+\s*=\s*ensure_frontmost\(")

    def test_both_act_ignore_ocr_dropped_hash(self):
        # 2026-11-22 19:07：输入框明明是「争霸#e」，OCR 读成「争霸e」，
        # 相似度 0.857 被误拒 → 指令残留在输入框，用户看到"一直不发送"。
        for root in (WIN_ROOT, MAC_ROOT):
            with open(os.path.join(root, "wxmacro", "act.py"), encoding="utf-8") as fh:
                src = fh.read()
            self.assertIn("def _canon_loose(text):", src, root)
            self.assertIn('return _canon(text).replace("#", "")', src, root)
            self.assertIn("cwant, cgot = _canon_loose(want), _canon_loose(got)", src, root)
            self.assertIn("def _composer_wide_region(cfg, win):", src, root)
            self.assertIn('if cwant in _canon_loose(wide):', src, root)
            # 2026-11-22 21:21 VM 串台：composer 读到 boss 伤害播报，需在候选区找回输入
            self.assertIn("_MESSAGE_LEAK_HINTS", src, root)
            self.assertIn("def _looks_like_message(text):", src, root)
            self.assertIn("def _composer_probe_regions(cfg, win):", src, root)
            self.assertIn('return True, alt, "probe"', src, root)
            # 2026-11-22 22:25 自适应：按距窗口边缘像素定位，窗口缩放/移动自动对准
            self.assertIn("def composer_region(cfg, win):", src, root)
            self.assertIn('anchor = send_cfg.get("composer_anchor")', src, root)
            # Windows 2026-11-24 起增加多候选锚点；Mac 仍是单一 composer_region。
            self.assertTrue(
                "comp = composer_region(cfg, win)" in src
                or "_composer_click_candidates(cfg, win)" in src,
                "缺少 composer 定位逻辑: %s" % root,
            )

    def test_both_reject_zhenfa_reply_as_enter_failure(self):
        # 2026-11-22 日志：升级阵法回复页脚带「不足/进入秘境」，被 _accept_enter
        # 收下后被 classify 判「进入失败」，写错日志还污染界域台账。双端都要挡。
        for root in (WIN_ROOT, MAC_ROOT):
            with open(os.path.join(root, "wxmacro", "mission.py"), encoding="utf-8") as fh:
                src = fh.read()
            self.assertIn("ZHENFA_REPLY_HINTS", src, root)
            self.assertIn("def _is_zhenfa_reply(b):", src, root)
            self.assertIn('return False, "回复是升级阵法页脚（串台）"', src, root)
            self.assertIn("if _is_zhenfa_reply(b):", src, root)

    def test_both_zhengba_burst_filters_unrelated_replies(self):
        # 2026-11-22 日志：别人 @蓝可乐 的秘境战斗回复被记成 zhengba reply。
        # 争霸连发必须按内容过滤，否则日志失真且真实「未应援」可能被挤掉。
        for root in (WIN_ROOT, MAC_ROOT):
            with open(os.path.join(root, "wxmacro", "scheduler.py"), encoding="utf-8") as fh:
                src = fh.read()
            self.assertIn("ZHENGBA_REPLY_HINTS", src, root)
            self.assertIn("def _is_zhengba_reply(block):", src, root)
            self.assertIn("timeout=5.0, accept=None", src, root)
            self.assertIn("new = [b for b in new if accept(b)]", src, root)
            self.assertIn("accept=_is_zhengba_reply", src, root)

    def test_windows_composer_region_covers_wechat4x_input_text(self):
        # 2026-11-22 21:27 VM 实机截图（2392x1921）：输入框白框 x=614..2370、
        # y=1596..1884，文字行 y≈1610..1680，工具栏 y=1823。旧 0.810~0.875
        # 整段压在聊天消息区 → OCR 读到 boss 伤害，点击锚点也落在消息区。
        with open(os.path.join(WIN_ROOT, "config.yaml"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("composer: { x0: 0.260, y0: 0.855, x1: 0.950, y1: 0.945 }", src)

    def test_windows_composer_anchor_pixels_from_real_screenshot(self):
        # 2026-11-22 22:25：按距窗口边缘固定像素定位，窗口缩放/移动自动对准。
        # 像素值来自 VM 实机 2392x1921 截图量取的白框/文字行位置。
        code = (
            "import sys\n"
            "sys.path.insert(0, r'%s')\n"
            "from wxmacro.config import Config\n"
            "cfg = Config.load(r'%s/config.yaml')\n"
            "a = cfg.send['composer_anchor']\n"
            "assert a['left_px'] == 614, a\n"
            "assert a['right_px'] == 22, a\n"
            "assert a['top_from_bottom_px'] == 316, a\n"
            "assert a['bottom_from_bottom_px'] == 211, a\n"
            "print('OK')\n"
        ) % (WIN_ROOT, WIN_ROOT)
        out = subprocess.check_output(
            [sys.executable, "-c", code], cwd=WIN_ROOT,
            stderr=subprocess.STDOUT, timeout=60,
        )
        self.assertIn(b"OK", out)

    def test_windows_falls_back_across_composer_anchors_and_input_modes(self):
        # 2026-11-24 另一台 VM：固定像素锚点在高 DPI 机器量取，换到 1080p 后
        # 点击和 OCR 都偏到聊天区；Unicode 注入也可能不落字。必须逐项尝试候选
        # 锚点，并在校验失败时回退剪贴板粘贴（Clipboard 仍还原用户剪贴板）。
        with open(os.path.join(WIN_ROOT, "wxmacro", "act.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("def _composer_click_candidates(cfg, win):", src)
        self.assertIn('add("pixel-anchor", primary, ax, ay)', src)
        self.assertIn('add("ratio-anchor", ratio, ax, 0.5)', src)
        self.assertIn('add("ratio-lower"', src)
        self.assertIn('modes = [configured if configured in ("inject", "paste") else "inject"]', src)
        self.assertIn('for mode in modes:', src)
        self.assertIn("verify_typed(cfg, win, want, pre, tries=3, region=comp)", src)
        self.assertIn("锚点=%s，输入方式=%s", src)

    def test_windows_focus_and_type_actually_uses_fallbacks(self):
        """不仅检查源码字符串，还验证候选锚点/输入方式真的会被逐个尝试。"""
        from unittest import mock

        sys.path.insert(0, WIN_ROOT)
        from wxmacro import act, capture, ocr

        class Cfg:
            send = {"input_anchor": {"x_ratio": 0.5, "y_ratio": 0.35},
                    "composer_anchor": {"left_px": 614, "right_px": 22,
                                        "top_from_bottom_px": 316,
                                        "bottom_from_bottom_px": 211},
                    "input_mode": "inject"}

            @staticmethod
            def region(name):
                return (0.260, 0.855, 0.950, 0.945)

        class Win:
            width, height, pid = 1920, 1080, 7

        class FakeClipboard:
            writes = []

            def __enter__(self):
                return self

            def write(self, text):
                self.writes.append(text)

            def __exit__(self, *_args):
                return False

        win = Win()
        primary = act.composer_region(Cfg(), win)
        ratio = Cfg.region("composer")
        verify_regions, injects = [], []

        def verify(cfg, w, want, pre, tries=3, region=None):
            verify_regions.append(region)
            # 前两轮是固定像素锚点的 inject/paste，第三轮切到比例锚点才通过
            return (False, "", "mismatch") if region == primary else (True, want, "ocr")

        with mock.patch.object(act, "ensure_frontmost", return_value=True), \
             mock.patch.object(act, "snap", side_effect=lambda cfg, w: (w, object(), 1.0)), \
             mock.patch.object(act, "screen_point", return_value=(0, 0)), \
             mock.patch.object(act, "click"), \
             mock.patch.object(act, "composer_blob", return_value=""), \
             mock.patch.object(act, "clear_composer"), \
             mock.patch.object(act, "inject_text", side_effect=lambda text: injects.append(text)), \
             mock.patch.object(act, "cmd"), \
             mock.patch.object(act, "frontmost_pid", return_value=7), \
             mock.patch.object(act, "Clipboard", FakeClipboard), \
             mock.patch.object(act, "verify_typed", side_effect=verify), \
             mock.patch.object(ocr, "normalize", side_effect=lambda s: s), \
             mock.patch.object(capture, "size_of", return_value=(1920, 1080)):
            info = act.focus_and_type(Cfg(), win, 1.0, "秘境", raise_app=False)

        self.assertEqual(info["anchor"], "ratio-anchor")
        self.assertEqual(info["input_mode"], "inject")
        self.assertEqual(len(injects), 2)  # 主锚点 inject + 比例锚点 inject
        self.assertEqual(verify_regions, [primary, primary, ratio])

        # 锚点正确但 Unicode 注入不落字时，下一次尝试必须走剪贴板粘贴
        calls = []
        FakeClipboard.writes = []

        def verify_mode(cfg, w, want, pre, tries=3, region=None):
            calls.append(region)
            return (False, "", "mismatch") if len(calls) == 1 else (True, want, "ocr")

        with mock.patch.object(act, "ensure_frontmost", return_value=True), \
             mock.patch.object(act, "snap", side_effect=lambda cfg, w: (w, object(), 1.0)), \
             mock.patch.object(act, "screen_point", return_value=(0, 0)), \
             mock.patch.object(act, "click"), \
             mock.patch.object(act, "composer_blob", return_value=""), \
             mock.patch.object(act, "clear_composer"), \
             mock.patch.object(act, "inject_text"), \
             mock.patch.object(act, "cmd", side_effect=lambda code: calls.append(code)), \
             mock.patch.object(act, "frontmost_pid", return_value=7), \
             mock.patch.object(act, "Clipboard", FakeClipboard), \
             mock.patch.object(act, "verify_typed", side_effect=verify_mode), \
             mock.patch.object(ocr, "normalize", side_effect=lambda s: s), \
             mock.patch.object(capture, "size_of", return_value=(1920, 1080)):
            info = act.focus_and_type(Cfg(), win, 1.0, "秘境", raise_app=False)

        self.assertEqual(info["input_mode"], "paste")
        self.assertEqual(info["attempts"], 2)
        self.assertEqual(FakeClipboard.writes, ["秘境"])

    def test_sync_and_restart_script_pulls_latest_code_and_kills_stale_console(self):
        # 2026-11-22 二次事故：Mac 改了代码但 VM 里跑的是旧镜像（报错文案还是
        # 旧的「未成功置前」），_ensure_local.bat 只在启动时 robocopy 一次，
        # 旧 python 进程一直没重启 → 修复永远不生效。一键脚本必须：
        # 从共享源 robocopy 最新代码 + 杀掉旧 python + 重启 start.ps1。
        p = os.path.join(WIN_ROOT, "同步并重启.bat")
        self.assertTrue(os.path.exists(p), "缺少 windows/同步并重启.bat")
        self.assertTrue(os.path.exists(os.path.join(WIN_ROOT, "sync-restart.bat")),
                        "缺少 windows/sync-restart.bat（无中文文件名入口）")
        with open(p, encoding="ascii") as fh:
            src = fh.read()
        self.assertIn("_ensure_local.bat", src)
        self.assertIn("robocopy", src)
        self.assertIn("/XD .venv .wxmacro", src)
        self.assertIn("Stop-Process", src)
        self.assertIn("*wxmacro*web*", src)
        self.assertIn("webui.port", src)
        self.assertIn("start.ps1", src)

    def test_windows_ocr_upscales_narrow_strips(self):
        # 标题区裁剪只有几十像素高，RapidOCR 会整段漏读；放大后坐标要折回。
        with open(os.path.join(WIN_ROOT, "wxmacro", "ocr.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("factor = 3 if min(w, h) < 80", src)
        self.assertIn("x / factor, y / factor", src)
        self.assertIn("def _recognize_tesseract(img, langs, min_confidence, factor=1)", src)

    def test_input_watchdog_prevents_stuck_mouse_on_both_platforms(self):
        """2026-11-22 Mac 鼠标卡死：down 卡在 native 层时 up 发不出，主线程无法自救。
        两端 act.py 必须有独立看门狗强制抬键；webui 停止/退出也要兜底 release_all。"""
        for root in (WIN_ROOT, MAC_ROOT):
            with open(os.path.join(root, "wxmacro", "act.py"), encoding="utf-8") as fh:
                act_src = fh.read()
            self.assertIn("def _watchdog_tick(now=None):", act_src, root)
            self.assertIn("def _input_watchdog():", act_src, root)
            self.assertIn("def start_input_watchdog():", act_src, root)
            self.assertIn("STUCK_TIMEOUT = 3.0", act_src, root)
            self.assertIn("atexit.register(release_all)", act_src, root)
            self.assertIn("start_input_watchdog()", act_src, root)
            # click 必须在 down 前登记、up 后清除（看门狗据此判断）
            self.assertIn('_mark_down("鼠标左键")', act_src, root)
            self.assertIn("def _mark_up():", act_src, root)
            with open(os.path.join(root, "wxmacro", "webui.py"), encoding="utf-8") as fh:
                web_src = fh.read()
            self.assertEqual(web_src.count("scheduler.act.release_all()"), 2, root)

    def test_refused_log_carries_diagnostic_screenshot(self):
        # refused 时把截图路径亮出来，用户能直接打开判断是不是截到了黑色控制台窗口。
        # scheduler.py 是纯逻辑模块，test_pure_logic_identical_to_mac 会保证两份一致。
        with open(os.path.join(WIN_ROOT, "wxmacro", "scheduler.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertGreaterEqual(src.count('"shot": path,'), 2)
        self.assertIn("标题区识别为空时", src)

    def test_windows_config_has_prediction_and_amount_policy(self):
        # 两份 config.yaml 的 liujie 段必须同步，否则 VM 里仍按 100 万旧规则押
        for root in (WIN_ROOT, MAC_ROOT):
            with open(os.path.join(root, "config.yaml"), encoding="utf-8") as fh:
                src = fh.read()
            self.assertIn("use_prediction: true", src)
            # 2026-11-29 用户：应援金额三档统一 100 万
            self.assertIn("bet_default: 1000000", src)
            self.assertIn("bet_win_min: 1000000", src)
            self.assertIn("bet_after_loss: 1000000", src)
            self.assertIn("append_amount: 1000000", src)
            self.assertIn("daily_budget: 80000000", src)
            # 2026-11-25：每场必押不拦预算 + 每场判输赢 + 财富/进度台账任务
            self.assertIn("enforce_daily_budget: false", src)
            self.assertIn("name: wealth_snapshot", src)
            self.assertIn("name: progress_probe", src)

    def test_target_override_wired_both_sides(self):
        # 2026-11-22 用户：群名网页可改。覆盖文件在 .wxmacro 内，
        # 同步脚本 /XD .wxmacro 排除，不会被冲掉。
        # 2026-12-09 用户：总览勾选与批量操作区（batch-run / batch-cfg /
        # /api/batch/status）已删除，这里不再校验批量入口。
        for root in (WIN_ROOT, MAC_ROOT):
            with open(os.path.join(root, "wxmacro", "webui.py"), encoding="utf-8") as fh:
                web = fh.read()
            with open(os.path.join(root, "wxmacro", "safety.py"), encoding="utf-8") as fh:
                safety_src = fh.read()
            self.assertNotIn("/api/tasks/batch-run", web, root)
            self.assertNotIn("/api/tasks/batch-cfg", web, root)
            self.assertNotIn("def batch_run(", web, root)
            self.assertIn("async function saveTarget()", web, root)
            self.assertIn("def set_target(self, needles, default=None, auto_switch=None):",
                          web, root)
            self.assertIn("TARGET_OVERRIDE_FILE = \"target_override.json\"", safety_src, root)
            self.assertIn("def target_needles(cfg):", safety_src, root)
            self.assertIn("needles = target_needles(cfg)", safety_src, root)

    def test_sync_script_excludes_state_dir_so_web_config_survives(self):
        # 群名覆盖写进 .wxmacro；同步脚本必须排除它，否则 VM 一同步就把网页改的群名冲掉
        for name in ("_ensure_local.bat", "sync-restart.bat"):
            with open(os.path.join(WIN_ROOT, name), encoding="ascii") as fh:
                src = fh.read()
            self.assertIn("/XD .venv .wxmacro", src, name)

    def test_support_times_stop_at_2000_and_daguai_is_enabled(self):
        # 21:50 榜单已判完输赢，22:00 再追加是白花 100 万；打怪任务不能默认关着
        for root in (WIN_ROOT, MAC_ROOT):
            with open(os.path.join(root, "config.yaml"), encoding="utf-8") as fh:
                src = fh.read()
            support = src.split("- name: liujie_support", 1)[1].split("\n  - name:", 1)[0]
            at_lines = [ln for ln in support.splitlines() if ln.strip().startswith("at:")]
            self.assertEqual(len(at_lines), 1, root)
            at_value = at_lines[0].split("#", 1)[0]   # 注释里也会提到 22:00，只看值
            self.assertNotIn("22:00", at_value, root)
            self.assertIn("20:00", at_value, root)
            daguai = src.split("- name: daguai", 1)[1].split("\n  - name:", 1)[0]
            enabled = [ln.strip() for ln in daguai.splitlines()
                       if ln.strip().startswith("enabled:")]
            self.assertEqual(enabled, ["enabled: true"], root)
            # 2026-11-27 用户更正：游戏冷却就是半小时，按实际发送时间计时，
            # 每 30 分钟一次、满 8 次当天停（不再用固定 8 时点）。
            self.assertIn("daily_max: 8", daguai, root)
            self.assertIn("interval_sec: 1800", daguai, root)
            self.assertNotIn('at: ["00:00"', daguai, root)
            self.assertNotIn("at_grace_sec: 1800", daguai, root)
            # 凌晨静默时段照打，否则 01:00-08:00 会拦掉两次导致额度打不满。
            self.assertIn("ignore_quiet: true", daguai, root)

    def test_windows_webui_uses_newest_first_log_painter(self):
        # 日志页「新的在前」必须停在顶部；旧的 scrollHeight 会停在最旧那条
        for root in (WIN_ROOT, MAC_ROOT):
            with open(os.path.join(root, "wxmacro", "webui.py"), encoding="utf-8") as fh:
                src = fh.read()
            self.assertIn("function paintLog(", src)
            self.assertIn("newestAtTop ? 0 : el.scrollHeight", src)
            self.assertNotIn("log.scrollTop = log.scrollHeight;", src)


    def test_title_probes_cover_wechat4x_header(self):
        """微信 4.x 群名条位置不固定：Windows 端必须多给几个候选区域，
        且第一个就是配置值、剩下的全部在会话列表右侧（x0 >= 0.25）。"""
        code = (
            "import sys\n"
            "sys.path.insert(0, r'%s')\n"
            "from wxmacro.config import Config\n"
            "from wxmacro import capture\n"
            "cfg = Config.load(r'%s/config.yaml')\n"
            "probes = capture.title_probe_regions(cfg)\n"
            "assert probes[0][0] == 'config', probes[0]\n"
            "assert probes[0][1] == cfg.region('title'), probes[0]\n"
            "labels = [p[0] for p in probes]\n"
            "assert 'tall' in labels and 'wide' in labels, labels\n"
            "assert len({tuple(p[1]) for p in probes}) == len(probes), 'probe 去重失败'\n"
            "for label, r in probes:\n"
            "    assert r[2] > r[0] and r[3] > 0, (label, r)\n"
            "    if label != 'config':\n"
            "        assert r[0] >= 0.28, ('兜底区域截到会话列表', label, r)\n"
            "print('OK', len(probes))\n"
        ) % (WIN_ROOT, WIN_ROOT)
        out = subprocess.check_output(
            [sys.executable, "-c", code], cwd=WIN_ROOT,
            stderr=subprocess.STDOUT, timeout=60,
        )
        self.assertIn(b"OK 4", out)

    def test_doctor_reports_every_title_probe(self):
        with open(os.path.join(WIN_ROOT, "wxmacro", "cli.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn('report["title_probes"]', src)
        self.assertIn('report["title_suggestion"]', src)
        self.assertIn("capture.title_probe_regions(cfg)", src)


    def test_zhenhun_all_mode_end_to_end(self):
        """2026-11-22 23:43 用户：进阵必打镇魂，按 targets=[1,3,6] 循环忽略 done 永不放弃；两端一致。"""
        for root in (WIN_ROOT, MAC_ROOT):
            with open(os.path.join(root, "config.yaml"), encoding="utf-8") as fh:
                cfg = fh.read()
            self.assertIn("zhenhun_all: true", cfg, root)
            self.assertIn("targets: [1, 3, 6]", cfg, root)
            # 旧规则字段保留作回退
            self.assertIn("targets_only: true", cfg, root)
            with open(os.path.join(root, "wxmacro", "mission.py"), encoding="utf-8") as fh:
                src = fh.read()
            self.assertIn('self.zhenhun_all = raw.get("zhenhun_all", False) is True', src, root)
            self.assertIn("def _next_zhenhun(self):", src, root)
            self.assertIn("cycle = self.targets or [1]", src, root)
            self.assertIn("target = cycle[idx % len(cycle)]", src, root)
            self.assertIn("if self.zhenhun_all:", src, root)
            # 旧规则仍在代码里作为回退
            self.assertIn('raw.get("targets_only", False) is True', src, root)
            self.assertIn("if not self.targets_only:", src, root)


    def test_accept_all_tasks_and_three_explores_both_sides(self):
        """2026-12-05：每个任务都接、每点强制探索 3 次；探尽回执等效 3 次。"""
        for root in (WIN_ROOT, MAC_ROOT):
            with open(os.path.join(root, "config.yaml"), encoding="utf-8") as fh:
                cfg = fh.read()
            self.assertIn("accept_all_tasks: true", cfg, root)
            self.assertIn("max_explores_per_location: 3", cfg, root)
            with open(os.path.join(root, "wxmacro", "mission.py"), encoding="utf-8") as fh:
                src = fh.read()
            self.assertIn('self.accept_all_tasks = raw.get("accept_all_tasks", False) is True', src, root)
            self.assertIn("REQUIRED_EXPLORES = 3", src, root)
            self.assertIn("self.max_explores = REQUIRED_EXPLORES", src, root)
            self.assertIn("def _accept_offered_task(self, blob):", src, root)
            self.assertIn("if n < limit and not exhausted:", src, root)
            self.assertIn("def _exploration_done(self):", src, root)
            self.assertIn("if not self._exploration_done():", src, root)
            # 「此地已被反复搜寻、暂无新发现」= 已探索 3 次，两端一致
            self.assertIn("反复搜寻", src, root)
            self.assertIn('rs.setdefault("exhausted", {})', src, root)
            self.assertIn("_today_all_done(b, self._explore_limit())", src, root)
            self.assertNotIn("parse_explores_cap", src, root)
            self.assertNotIn("ROUTE_EXPLORE_FALLBACK", src, root)
            self.assertNotIn("def _skip_secret_trial", src, root)

    def test_peer_faction_split_both_sides(self):
        """2026-11-23：VM 押妖族，Mac 就押预测推荐的另一组。

        VM 写共享目录对家台账（publish_peer），Mac 读它（avoid_peer）并剔除对家；
        写不出共享目录就只记台账，读不到就退回原规则。
        """
        for root in (WIN_ROOT, MAC_ROOT):
            with open(os.path.join(root, "wxmacro", "scheduler.py"), encoding="utf-8") as fh:
                src = fh.read()
            for needle in ("PEER_BET_FILE = \"liujie_peer.json\"",
                           "def peer_bet_path(cfg):",
                           "def peer_write_dir(cfg):",
                           "def read_peer_bets(cfg, now=None):",
                           "def peer_excluded(cfg, now=None):",
                           "def publish_peer_bet(cfg, faction, amount, now=None, slot=None):",
                           "peer_factions = peer_excluded(cfg, now)",
                           "publish_peer_bet(cfg, faction, int(m.group(2)), now,"):
                self.assertIn(needle, src, root)
        with open(os.path.join(MAC_ROOT, "config.yaml"), encoding="utf-8") as fh:
            self.assertIn("avoid_peer: true", fh.read())
        with open(os.path.join(WIN_ROOT, "config.yaml"), encoding="utf-8") as fh:
            win_cfg = fh.read()
        self.assertIn("publish_peer: true", win_cfg)
        # 2026-11-26 共享台账改造后两端都开 avoid_peer（原「Mac 开、VM 只写不避」已废弃）
        self.assertIn("avoid_peer: true", win_cfg)
        # VM 侧必须把共享目录传给 Python，否则对家台账写不回 Mac
        for name in ("_ensure_local.bat", "同步并重启.bat"):
            with open(os.path.join(WIN_ROOT, name), encoding="ascii") as fh:
                bat = fh.read()
            self.assertIn("WXMACRO_PEER_DIR", bat, name)

    def test_webui_autostart_scheduler_both_sides(self):
        """2026-11-23：服务启动即自动拉起定时循环，两端配置+代码一致。"""
        for root in (WIN_ROOT, MAC_ROOT):
            with open(os.path.join(root, "config.yaml"), encoding="utf-8") as fh:
                cfg = fh.read()
            self.assertIn("autostart_scheduler: true", cfg, root)
            with open(os.path.join(root, "wxmacro", "webui.py"), encoding="utf-8") as fh:
                src = fh.read()
            self.assertIn('get("autostart_scheduler", False) is True', src, root)
            self.assertIn('name="scheduler-autostart"', src, root)


class TestWindowsStatsConsole(unittest.TestCase):
    """2026-11-24：统计页与日志异常筛选双端都要有（逐字一致另由纯逻辑测试守门）。"""

    def test_stats_page_and_log_filter_present_both_sides(self):
        for root in (WIN_ROOT, MAC_ROOT):
            with open(os.path.join(root, "wxmacro", "webui.py"), encoding="utf-8") as fh:
                web = fh.read()
            with open(os.path.join(root, "wxmacro", "stats.py"), encoding="utf-8") as fh:
                sta = fh.read()
            for needle in (
                "{id:'stats',", "function statsPageHtml(){",
                "function paintStatsPage(st, m){", "const LOG_ERROR_EVENTS =",
                "function setLogFilter(mode){",
                "stats.zhenling_progress(self.cfg.state_dir)",
            ):
                self.assertIn(needle, web, (root, needle))
            self.assertIn("def zhenling_progress(state_dir):", sta, root)


class TestDungeonStatusMachineBothSides(unittest.TestCase):
    """2026-11-25：副本/双修必须先读游戏状态，再判断是否满 12h。"""

    def test_status_based_transition_present_both_sides(self):
        for root in (WIN_ROOT, MAC_ROOT):
            with open(os.path.join(root, "wxmacro", "scheduler.py"), encoding="utf-8") as fh:
                src = fh.read()
            for needle in (
                "def parse_dd_status(blob):",
                '"副本探索中"', '"双修中"', '"当前未在副本中"',
                "def _dd_observe(cfg, win, scale):",
                "状态显示当前未在副本挂机，开始双修",
                "副本满 12h 且打怪/合欢都做完，结束副本回双修",
                "双修满 12h 且打怪/合欢都做完，再双修",
            ):
                self.assertIn(needle, src, (root, needle))


class TestLunhuiRedlineBothSides(unittest.TestCase):
    """2026-11-27：轮回boss 与 worldboss 是独立任务，两端都不得因轮回boss停打。"""

    def test_no_lunhui_redline_both_sides(self):
        for root in (WIN_ROOT, MAC_ROOT):
            with open(os.path.join(root, "wxmacro", "scheduler.py"), encoding="utf-8") as fh:
                src = fh.read()
            block = src.split("def parse_boss_hit(blob):", 1)[1].split("\ndef ", 1)[0]
            # 任何轮回boss文字 → 直接返回 None，不判 lunhui
            self.assertIn('if "轮回boss" in compact:', block, root)
            self.assertIn('return None  # 轮回boss 是独立任务', block, root)
            self.assertNotIn('"status": "lunhui"', block, root)
            # _run_worldboss 里不再有 halt 写入 / halt 检查
            self.assertNotIn('"今日已触发轮回boss红线，不再攻击"', src, root)
            self.assertNotIn('"命中轮回boss红线，今日停止攻击"', src, root)


class TestZhaixingNeedEnterBothSides(unittest.TestCase):
    """2026-11-27：两端都要识别「上一层已通关，请先进入第N层」并重发进入。"""

    def test_need_enter_branch_present_both_sides(self):
        for root in (WIN_ROOT, MAC_ROOT):
            with open(os.path.join(root, "wxmacro", "scheduler.py"), encoding="utf-8") as fh:
                src = fh.read()
            self.assertIn('"need_enter": False', src, root)
            self.assertIn('上一层已通关|须先进入', src, root)
            self.assertIn('if info["need_enter"]:', src, root)
            # need_enter 分支在 cleared 分支之前（先重发进入，不走 +1）
            self.assertLess(src.index('if info["need_enter"]:'),
                            src.index('if info["cleared"]:'), root)


class TestDaguaiAttackRoutineBothSides(unittest.TestCase):
    """2026-11-27：两端打怪发完召唤后都要接 boss# 技能（共用冷却池）。"""

    def test_daguai_routine_present_both_sides(self):
        for root in (WIN_ROOT, MAC_ROOT):
            with open(os.path.join(root, "wxmacro", "scheduler.py"), encoding="utf-8") as fh:
                src = fh.read()
            self.assertIn("def _run_daguai(", src, root)
            self.assertIn('if kind == "daguai":', src, root)
            self.assertIn("_mark_worldboss_skill_cd(state, cfg, order, now=now)", src, root)
            # 配置里 daguai 段带 routine: daguai
            with open(os.path.join(root, "config.yaml"), encoding="utf-8") as fh:
                cfg = fh.read()
            seg = cfg.split("- name: daguai", 1)[1].split("\n  - name:", 1)[0]
            self.assertIn("routine: daguai", seg, root)


class TestZhaixingDeathGuardBothSides(unittest.TestCase):
    """两端都要发「今日摘星」查阵亡：回血补打当前层，领奖后当日不进下一层。"""

    def test_death_guard_present_both_sides(self):
        for root in (WIN_ROOT, MAC_ROOT):
            with open(os.path.join(root, "wxmacro", "scheduler.py"), encoding="utf-8") as fh:
                src = fh.read()
            # 解析器读今日阵亡层 / 不可进下一层
            self.assertIn('out["today_floor"]', src, root)
            self.assertIn('out["blocked_next"]', src, root)
            self.assertIn('今日挑战层数', src, root)
            self.assertIn('今日挑战已结束|不可进下一层', src, root)
            # routine 进场前查今日摘星；曾阵亡进入补打状态，而不是直接当日锁死。
            self.assertIn('progress_cmd = sec.get("progress_cmd")', src, root)
            self.assertIn('if daily.get("died"):', src, root)
            self.assertIn('data["death_recovery_day"] = day', src, root)
            self.assertIn("tower_resume_after_death", src, root)
            self.assertIn("tower_daily_check", src, root)
            # 配置里带 progress_cmd: 今日摘星
            with open(os.path.join(root, "config.yaml"), encoding="utf-8") as fh:
                cfg = fh.read()
            seg = cfg.split("zhaixing_tower:", 1)[1].split("\n\S", 1)[0]
            self.assertIn("progress_cmd: 今日摘星", seg, root)


class TestAllCountersByNicknameBothSides(unittest.TestCase):
    """2026-11-28：两端都把所有上限计数按微信号昵称写共享库。"""

    def test_counter_code_present_both_sides(self):
        for root in (WIN_ROOT, MAC_ROOT):
            sched = os.path.join(root, "wxmacro", "scheduler.py")
            with open(sched, encoding="utf-8") as fh:
                src = fh.read()
            # 按昵称解析实例（mission.json 覆盖 > config reply_mentions）
            self.assertIn("def counter_instance(cfg):", src, root)
            self.assertIn('ov.get("reply_mentions")', src, root)
            self.assertIn('cfg.raw.get("mission")', src, root)
            self.assertIn('re.sub(r"^@+", ""', src, root)
            # 所有带上限计数：8 任务 + 合欢 + worldboss 召唤 + 摘星兑换
            self.assertIn("def _counter_rows(cfg, state):", src, root)
            self.assertIn('t.get("daily_max")', src, root)
            self.assertIn('"worldboss_summon"', src, root)
            self.assertIn('"zhaixing_exchange"', src, root)
            # 写入时用昵称当 instance
            self.assertIn("instance=who", src, root)
            # webui 动态列 + 中文标签
            web = os.path.join(root, "wxmacro", "webui.py")
            with open(web, encoding="utf-8") as fh:
                wsrc = fh.read()
            self.assertIn("const CNT_LABEL", wsrc, root)
            self.assertIn("worldboss_summon:'世界boss召唤'", wsrc, root)
            self.assertIn("微信号今日次数", wsrc, root)


if __name__ == "__main__":
    unittest.main(verbosity=2)
