# GitHub 日志定时上传 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Mac 与 Windows 每 30 分钟将每日调度 JSONL 和 `mission.log` 上传到私有 `heishenhua-logs`，按微信号昵称分目录，且上传不阻塞自动化任务。

**Architecture:** 新增独立的 `wxmacro/logsync.py` 负责源日志筛选、昵称目录清洗、Git 克隆/提交/推送和后台节流；`scheduler.run_loop` 只负责每轮调用并记录结果。真实仓库使用 GitHub 私有仓库，测试使用本地临时 bare 仓库，不在单元测试中访问 GitHub。

**Tech Stack:** Python 标准库（`subprocess`、`threading`、`shutil`）、PyYAML、Git、unittest。

---

## 文件结构

- 新建 Mac：`/Users/renqiangtang/Documents/黑神话/wechat-macro/wxmacro/logsync.py`，日志同步实现。
- 新建 Mac 测试：`/Users/renqiangtang/Documents/黑神话/wechat-macro/tests/test_logsync.py`。
- 修改双端：`wxmacro/scheduler.py`，在非阻塞后台线程中触发上传并写 `log_upload` 结果。
- 修改双端实际配置：`config.yaml`，增加 `log_upload` 段；配置段缺失时功能保持关闭。
- 修改说明：`windows/使用说明.txt`，记录仓库、凭据、频率和目录结构。
- 每个 Mac 文件通过 `cp` 原字复制到 Windows 对应路径，禁止分别手工改写。

### Task 1: 日志源筛选与微信号目录清洗

**Files:**
- Create: `/Users/renqiangtang/Documents/黑神话/wechat-macro/wxmacro/logsync.py`
- Create: `/Users/renqiangtang/Documents/黑神话/wechat-macro/tests/test_logsync.py`
- Sync: `/Users/renqiangtang/Documents/黑神话/wechat-macro/windows/wxmacro/logsync.py`
- Sync: `/Users/renqiangtang/Documents/黑神话/wechat-macro/windows/tests/test_logsync.py`

- [ ] **Step 1: 写入失败的辅助函数测试**

创建 `tests/test_logsync.py`：

```python
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wxmacro import logsync
from wxmacro.config import Config


def make_cfg(root, remote=None, enabled=True):
    os.makedirs(root, exist_ok=True)
    raw = {
        "window": {"owner": "微信"},
        "target": {"title_contains": ["测试群"]},
        "regions": {
            "title": {"x0": 0.19, "y0": 0.0, "x1": 0.8, "y1": 0.06},
            "messages": {"x0": 0.19, "y0": 0.06, "x1": 1.0, "y1": 0.81},
            "composer": {"x0": 0.2, "y0": 0.82, "x1": 0.97, "y1": 0.95},
        },
        "log_upload": {
            "enabled": enabled,
            "repo": str(remote or ""),
            "interval_sec": 1800,
        },
    }
    path = os.path.join(root, "config.yaml")
    with open(path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(raw, fh, allow_unicode=True)
    return Config.load(path)


def add_sources(cfg):
    logs = os.path.join(cfg.state_dir, "logs")
    os.makedirs(logs, exist_ok=True)
    with open(os.path.join(logs, "20261205.jsonl"), "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"event": "task_fire"}, ensure_ascii=False) + "\n")
    with open(os.path.join(cfg.state_dir, "mission.log"), "w", encoding="utf-8") as fh:
        fh.write("秘境日志\n")
    with open(os.path.join(logs, "notes.txt"), "w", encoding="utf-8") as fh:
        fh.write("不上传\n")
    with open(os.path.join(logs, "20261205.jsonl.tmp"), "w", encoding="utf-8") as fh:
        fh.write("不上传\n")


class TestLogSources(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="logsync_sources_")
        self.cfg = make_cfg(self.dir)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_safe_instance(self):
        self.assertEqual(logsync.safe_instance(" 龙/霸天 "), "龙_霸天")
        self.assertEqual(logsync.safe_instance('a:b*c?'), "a_b_c_")
        self.assertEqual(logsync.safe_instance(".."), "unknown")
        self.assertEqual(logsync.safe_instance(""), "unknown")

    def test_source_files_are_whitelisted(self):
        add_sources(self.cfg)
        out = logsync.source_files(self.cfg)
        rel = sorted(rel for _, rel in out)
        self.assertEqual(rel, ["logs/20261205.jsonl", "mission.log"])
        for src, _ in out:
            self.assertTrue(os.path.isfile(src))


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: 运行测试并确认因模块不存在而失败**

Run: `cd /Users/renqiangtang/Documents/黑神话/wechat-macro && .venv/bin/python -m unittest tests.test_logsync -v`

Expected: `ModuleNotFoundError: No module named 'wxmacro.logsync'`。

- [ ] **Step 3: 实现最小辅助模块**

创建 `wxmacro/logsync.py`：

```python
"""定时把运行日志同步到独立私有 Git 仓库，不影响微信任务。"""
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime

DEFAULT_INTERVAL_SEC = 1800
CLONE_DIR = "log-upload"


def _settings(cfg):
    raw = cfg.raw.get("log_upload") or {}
    if raw.get("enabled") is not True or not str(raw.get("repo") or "").strip():
        return None
    try:
        interval = max(60, int(raw.get("interval_sec", DEFAULT_INTERVAL_SEC)))
    except (TypeError, ValueError):
        interval = DEFAULT_INTERVAL_SEC
    return {"repo": str(raw["repo"]).strip(), "interval": interval}


def safe_instance(value):
    """微信号作为一级目录；过滤路径分隔符和 Windows 非法文件名字符。"""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value or "").strip())
    name = name.strip(" .")[:64]
    return name or "unknown"


def source_files(cfg):
    """只返回每日 JSONL 与 mission.log，其他状态、截图和配置一律不带入。"""
    out = []
    log_dir = os.path.join(cfg.state_dir, "logs")
    try:
        names = os.listdir(log_dir)
    except OSError:
        names = []
    for name in sorted(names):
        if re.fullmatch(r"\d{8}\.jsonl", name):
            src = os.path.join(log_dir, name)
            if os.path.isfile(src):
                out.append((src, "logs/" + name))
    mission = os.path.join(cfg.state_dir, "mission.log")
    if os.path.isfile(mission):
        out.append((mission, "mission.log"))
    return out
```

- [ ] **Step 4: 运行辅助测试并确认通过**

Run: `cd /Users/renqiangtang/Documents/黑神话/wechat-macro && .venv/bin/python -m unittest tests.test_logsync.TestLogSources -v`

Expected: 2 项测试 `OK`。

- [ ] **Step 5: 同步到 Windows 并提交**

```bash
cd /Users/renqiangtang/Documents/黑神话/wechat-macro
cp wxmacro/logsync.py windows/wxmacro/logsync.py
cp tests/test_logsync.py windows/tests/test_logsync.py
cmp wxmacro/logsync.py windows/wxmacro/logsync.py
cd windows
../.venv/bin/python -m unittest tests.test_logsync -v
```

随后在 `windows` 仓库执行：

```bash
git add wxmacro/logsync.py tests/test_logsync.py
git commit -m "feat: 增加日志源筛选与微信号目录规则"
git push origin HEAD:main
```

### Task 2: 本地 Git 仓库中的完整同步流程

**Files:**
- Modify: `wxmacro/logsync.py`
- Modify: `tests/test_logsync.py`
- Sync: `windows/wxmacro/logsync.py`
- Sync: `windows/tests/test_logsync.py`

- [ ] **Step 1: 添加本地 bare 仓库的失败测试**

在 `tests/test_logsync.py` 的 `TestLogSources` 前加入：

```python
@unittest.skipUnless(shutil.which("git"), "需要本机 git")
class TestGitSync(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="logsync_git_")
        self.remote = os.path.join(self.dir, "remote.git")
        subprocess.run(["git", "init", "--bare", self.remote],
                       check=True, capture_output=True)
        self.cfg = make_cfg(os.path.join(self.dir, "mac"), self.remote)
        add_sources(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _commit_count(self):
        out = subprocess.check_output([
            "git", "--git-dir", self.remote, "rev-list", "--count", "main"])
        return int(out.decode().strip())

    def test_upload_increment_and_no_empty_commit(self):
        first = logsync.sync_once(self.cfg, "龙霸天")
        self.assertEqual(first["status"], "sent", first)
        self.assertTrue(first["committed"])
        self.assertEqual(first["files"], 2)
        self.assertEqual(self._commit_count(), 1)

        checkout = os.path.join(self.dir, "checkout")
        subprocess.run(["git", "clone", self.remote, checkout],
                       check=True, capture_output=True)
        with open(os.path.join(checkout, "龙霸天", "logs", "20261205.jsonl"),
                  encoding="utf-8") as fh:
            self.assertIn("task_fire", fh.read())
        with open(os.path.join(checkout, "龙霸天", "mission.log"), encoding="utf-8") as fh:
            self.assertIn("秘境日志", fh.read())
        self.assertFalse(os.path.exists(os.path.join(checkout, "龙霸天", "logs", "notes.txt")))

        second = logsync.sync_once(self.cfg, "龙霸天")
        self.assertEqual(second["status"], "sent", second)
        self.assertFalse(second["committed"])
        self.assertEqual(self._commit_count(), 1)

        with open(os.path.join(self.cfg.state_dir, "mission.log"), "a", encoding="utf-8") as fh:
            fh.write("新增一行\n")
        third = logsync.sync_once(self.cfg, "龙霸天")
        self.assertTrue(third["committed"])
        self.assertEqual(self._commit_count(), 2)

    def test_two_accounts_keep_both_directories(self):
        self.assertEqual(logsync.sync_once(self.cfg, "龙霸天")["status"], "sent")
        other = make_cfg(os.path.join(self.dir, "vm"), self.remote)
        add_sources(other)
        self.assertEqual(logsync.sync_once(other, "好运气")["status"], "sent")
        checkout = os.path.join(self.dir, "both")
        subprocess.run(["git", "clone", self.remote, checkout],
                       check=True, capture_output=True)
        self.assertTrue(os.path.isdir(os.path.join(checkout, "龙霸天")))
        self.assertTrue(os.path.isdir(os.path.join(checkout, "好运气")))

    def test_bad_remote_and_disabled_config_do_not_raise(self):
        bad = make_cfg(os.path.join(self.dir, "bad"), os.path.join(self.dir, "missing.git"))
        add_sources(bad)
        out = logsync.sync_once(bad, "龙霸天")
        self.assertEqual(out["status"], "failed")
        self.assertTrue(out["why"])
        off = make_cfg(os.path.join(self.dir, "off"), self.remote, enabled=False)
        add_sources(off)
        self.assertEqual(logsync.sync_once(off, "龙霸天")["status"], "skipped")
```

- [ ] **Step 2: 运行测试并确认 `sync_once` 缺失**

Run: `cd /Users/renqiangtang/Documents/黑神话/wechat-macro && .venv/bin/python -m unittest tests.test_logsync.TestGitSync -v`

Expected: `AttributeError` 或 `TypeError`，指出 `logsync` 没有 `sync_once`。

- [ ] **Step 3: 实现同步、提交、rebase 与一次推送重试**

在 `wxmacro/logsync.py` 末尾追加：

```python
class LogSyncError(Exception):
    pass


def find_git():
    exe = shutil.which("git")
    if exe:
        return exe
    portable = os.path.expandvars(r"%LOCALAPPDATA%\wxmacro-git\bin\git.exe")
    if os.path.isfile(portable):
        return portable
    return ""


def _clean_error(text):
    text = str(text or "")
    text = re.sub(r"https?://[^\s/]+:[^\s@]+@", "https://***:***@", text)
    return text.strip()[-1200:]


def _run(cmd, cwd, env, check=True):
    try:
        proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True,
                              text=True, errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise LogSyncError(str(exc))
    if check and proc.returncode != 0:
        raise LogSyncError(_clean_error(proc.stderr or proc.stdout) or
                           "命令退出码 %s" % proc.returncode)
    return proc


def _git_env():
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new"
    return env


def sync_once(cfg, instance):
    """同步执行一次；所有失败都变成结果字典，绝不抛进调度器。"""
    sec = _settings(cfg)
    if sec is None:
        return {"status": "skipped", "why": "未启用日志上传", "instance": instance,
                "files": 0, "committed": False}
    files = source_files(cfg)
    if not files:
        return {"status": "skipped", "why": "没有可上传日志", "instance": instance,
                "files": 0, "committed": False}
    git = find_git()
    if not git:
        return {"status": "failed", "why": "找不到 git", "instance": instance,
                "files": len(files), "committed": False}
    folder = safe_instance(instance)
    root = os.path.join(cfg.state_dir, CLONE_DIR)
    env = _git_env()
    committed = False
    try:
        os.makedirs(cfg.state_dir, exist_ok=True)
        if not os.path.isdir(os.path.join(root, ".git")):
            if os.path.exists(root):
                raise LogSyncError("克隆目录已存在但不是 Git 仓库：%s" % root)
            _run([git, "clone", sec["repo"], root], None, env)
        for src, rel in files:
            dst = os.path.join(root, folder, *rel.split("/"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(src, dst)
        _run([git, "add", "--", folder], root, env)
        diff = _run([git, "diff", "--cached", "--quiet", "--", folder],
                    root, env, check=False)
        if diff.returncode not in (0, 1):
            raise LogSyncError(_clean_error(diff.stderr or diff.stdout))
        if diff.returncode == 1:
            msg = "logs: %s %s" % (folder, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            _run([git, "-c", "user.name=wxmacro-log-uploader",
                  "-c", "user.email=wxmacro-log-uploader@localhost",
                  "commit", "-m", msg, "--", folder], root, env)
            committed = True
        remote = _run([git, "ls-remote", "--heads", "origin", "main"], root, env)
        if remote.stdout.strip():
            _run([git, "pull", "--rebase", "origin", "main"], root, env)
        pushed = _run([git, "push", "origin", "HEAD:main"], root, env, check=False)
        if pushed.returncode != 0:
            _run([git, "pull", "--rebase", "origin", "main"], root, env)
            pushed = _run([git, "push", "origin", "HEAD:main"], root, env, check=False)
        if pushed.returncode != 0:
            raise LogSyncError(_clean_error(pushed.stderr or pushed.stdout))
        return {"status": "sent", "why": "", "instance": folder,
                "files": len(files), "committed": committed}
    except Exception as exc:
        return {"status": "failed", "why": _clean_error(exc), "instance": folder,
                "files": len(files), "committed": committed}
```

- [ ] **Step 4: 运行 Git 同步测试**

Run: `cd /Users/renqiangtang/Documents/黑神话/wechat-macro && .venv/bin/python -m unittest tests.test_logsync.TestGitSync -v`

Expected: 3 项测试 `OK`；远端提交数分别为 1、2，双微信号目录同时存在。

- [ ] **Step 5: 同步 Windows 并提交**

```bash
cd /Users/renqiangtang/Documents/黑神话/wechat-macro
cp wxmacro/logsync.py windows/wxmacro/logsync.py
cp tests/test_logsync.py windows/tests/test_logsync.py
cmp wxmacro/logsync.py windows/wxmacro/logsync.py
cd windows
../.venv/bin/python -m unittest tests.test_logsync -v
```

`../.venv/bin/python` 命令的 cwd 为 `windows`。随后在 `windows` 仓库执行：

```bash
git add wxmacro/logsync.py tests/test_logsync.py
git commit -m "feat: 支持日志增量提交与多微信号同步"
git push origin HEAD:main
```

### Task 3: 30 分钟节流与后台防重入

**Files:**
- Modify: `wxmacro/logsync.py`
- Modify: `tests/test_logsync.py`
- Sync: Windows 对应文件。

- [ ] **Step 1: 添加后台与节流失败测试**

在 `tests/test_logsync.py` 增加：

```python
class TestUploadScheduler(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="logsync_async_")
        self.cfg = make_cfg(self.dir, "/unused")
        logsync._WORKERS.clear()

    def tearDown(self):
        logsync._WORKERS.clear()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_async_throttle_and_single_worker(self):
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        results = []

        def work(cfg, instance):
            started.set()
            release.wait(2)
            return {"status": "sent", "why": "", "instance": instance,
                    "files": 2, "committed": True}

        def done(out):
            results.append(out)
            finished.set()

        with mock.patch.object(logsync, "sync_once", side_effect=work):
            self.assertTrue(logsync.maybe_upload(self.cfg, "龙霸天", done))
            self.assertTrue(started.wait(2))
            self.assertFalse(logsync.maybe_upload(self.cfg, "龙霸天", done))
            release.set()
            self.assertTrue(finished.wait(2))
            self.assertFalse(logsync.maybe_upload(self.cfg, "龙霸天", done))
            key = os.path.abspath(self.cfg.state_dir)
            logsync._WORKERS[key]["last_attempt"] = 0
            finished.clear()
            self.assertTrue(logsync.maybe_upload(self.cfg, "龙霸天", done))
            self.assertTrue(finished.wait(2))
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["status"], "sent")

    def test_disabled_never_starts_thread(self):
        cfg = make_cfg(os.path.join(self.dir, "disabled"), "/unused", enabled=False)
        with mock.patch.object(logsync, "sync_once") as work:
            self.assertFalse(logsync.maybe_upload(cfg, "龙霸天"))
        self.assertFalse(work.called)
```

- [ ] **Step 2: 运行测试并确认 `_WORKERS` / `maybe_upload` 缺失**

Run: `cd /Users/renqiangtang/Documents/黑神话/wechat-macro && .venv/bin/python -m unittest tests.test_logsync.TestUploadScheduler -v`

Expected: `AttributeError`，指出缺少 `_WORKERS` 或 `maybe_upload`。

- [ ] **Step 3: 实现后台调度**

在 `wxmacro/logsync.py` 的 `sync_once` 后追加：

```python
_WORKERS_LOCK = threading.Lock()
_WORKERS = {}


def maybe_upload(cfg, instance, on_result=None):
    """首轮立即执行；之后按 interval 节流，同一实例不并发。"""
    sec = _settings(cfg)
    if sec is None:
        return False
    key = os.path.abspath(cfg.state_dir)
    now = time.time()
    with _WORKERS_LOCK:
        rec = _WORKERS.setdefault(key, {"last_attempt": 0.0, "thread": None})
        thread = rec.get("thread")
        if thread is not None and thread.is_alive():
            return False
        if now - rec["last_attempt"] < sec["interval"]:
            return False
        rec["last_attempt"] = now

        def worker():
            try:
                out = sync_once(cfg, instance)
            except Exception as exc:
                out = {"status": "failed", "why": _clean_error(exc),
                       "instance": instance, "files": 0, "committed": False}
            if on_result is not None:
                try:
                    on_result(out)
                except Exception:
                    pass

        thread = threading.Thread(target=worker, name="log-upload", daemon=True)
        rec["thread"] = thread
        thread.start()
        return True
```

- [ ] **Step 4: 运行完整 logsync 测试**

Run: `cd /Users/renqiangtang/Documents/黑神话/wechat-macro && .venv/bin/python -m unittest tests.test_logsync -v`

Expected: 所有辅助、Git、后台测试 `OK`。

- [ ] **Step 5: 同步 Windows 并提交**

```bash
cd /Users/renqiangtang/Documents/黑神话/wechat-macro
cp wxmacro/logsync.py windows/wxmacro/logsync.py
cp tests/test_logsync.py windows/tests/test_logsync.py
cmp wxmacro/logsync.py windows/wxmacro/logsync.py
cd windows
../.venv/bin/python -m unittest tests.test_logsync -v
```

在 `windows` 仓库执行：

```bash
git add wxmacro/logsync.py tests/test_logsync.py
git commit -m "feat: 日志上传改为30分钟后台节流"
git push origin HEAD:main
```

### Task 4: 接入 scheduler.run_loop 并记录结果

**Files:**
- Modify: `wxmacro/scheduler.py:19`（导入区）
- Modify: `wxmacro/scheduler.py:7408`（`run_loop`）
- Modify: `tests/test_logsync.py`
- Sync: `windows/wxmacro/scheduler.py`、`windows/tests/test_logsync.py`。

- [ ] **Step 1: 添加调度入口失败测试**

在 `tests/test_logsync.py` 增加：

```python
class TestSchedulerIntegration(unittest.TestCase):
    def test_upload_is_offered_before_capture_and_result_recorded(self):
        from wxmacro import scheduler

        root = tempfile.mkdtemp(prefix="logsync_sched_")
        try:
            cfg = make_cfg(root, "/unused")
            state = mock.Mock()
            with mock.patch.object(scheduler.logsync, "maybe_upload") as maybe, \
                 mock.patch.object(scheduler, "counter_instance", return_value="龙霸天"), \
                 mock.patch.object(scheduler.capture, "find_window",
                                   side_effect=scheduler.capture.WindowNotFound("测试")), \
                 mock.patch.object(scheduler, "record") as record:
                scheduler.run_loop(cfg, state, False, once=True)
                self.assertTrue(maybe.called)
                callback = maybe.call_args.kwargs["on_result"]
                callback({"status": "failed", "why": "断网", "instance": "龙霸天",
                          "files": 2, "committed": True})
            events = [c.kwargs for c in record.call_args_list]
            self.assertTrue(any(x.get("status") == "failed" and x.get("instance") == "龙霸天"
                                for x in events))
        finally:
            shutil.rmtree(root, ignore_errors=True)
```

- [ ] **Step 2: 运行测试并确认导入缺失**

Run: `cd /Users/renqiangtang/Documents/黑神话/wechat-macro && .venv/bin/python -m unittest tests.test_logsync.TestSchedulerIntegration -v`

Expected: `AttributeError`，`scheduler` 尚无 `logsync`。

- [ ] **Step 3: 修改 scheduler**

将 `wxmacro/scheduler.py` 第 11 行：

```python
from . import act, capture, ledgerdb, ocr, safety, zhaixing
```

改为：

```python
from . import act, capture, ledgerdb, logsync, ocr, safety, zhaixing
```

在 `run_loop` 之前加入：

```python
def _record_log_upload(cfg, out):
    record(cfg, "log_upload", status=out.get("status"), why=out.get("why"),
           instance=out.get("instance"), files=out.get("files"),
           committed=out.get("committed"))
```

在 `run_loop` 的每轮 `try:` 后、`state.refresh_task_cfg()` 前加入：

```python
                logsync.maybe_upload(
                    cfg, counter_instance(cfg),
                    on_result=lambda out: _record_log_upload(cfg, out))
```

- [ ] **Step 4: 运行调度与 logsync 测试**

Run: `cd /Users/renqiangtang/Documents/黑神话/wechat-macro && .venv/bin/python -m unittest tests.test_logsync tests.test_safety -v`

Expected: `OK`，且窗口查找前已调用上传入口。

- [ ] **Step 5: 同步 Windows 并提交**

```bash
cd /Users/renqiangtang/Documents/黑神话/wechat-macro
cp wxmacro/logsync.py windows/wxmacro/logsync.py
cp wxmacro/scheduler.py windows/wxmacro/scheduler.py
cp tests/test_logsync.py windows/tests/test_logsync.py
cmp wxmacro/logsync.py windows/wxmacro/logsync.py
cmp wxmacro/scheduler.py windows/wxmacro/scheduler.py
cd windows
../.venv/bin/python -m unittest tests.test_logsync -v
```

在 `windows` 仓库执行：

```bash
git add wxmacro/logsync.py wxmacro/scheduler.py tests/test_logsync.py
git commit -m "feat: 调度循环定时上传运行日志"
git push origin HEAD:main
```

### Task 5: 启用真实私有仓库、文档与验收

**Files:**
- Modify: `config.yaml`
- Modify: `windows/config.yaml`
- Modify: `windows/使用说明.txt`
- Sync: 双端 `logsync.py` 与 `scheduler.py` 必须继续逐字一致。

- [ ] **Step 1: 预检真实私有仓库**

Run: `git ls-remote git@github.com:kingrenqt-blip/heishenhua-logs.git`

Expected: 命令退出码 0；空仓库没有引用也属成功。

若返回 `Repository not found`：暂停启用，不修改实际配置为开启；请用户在 GitHub 创建空的**私有**仓库 `kingrenqt-blip/heishenhua-logs`，然后重新执行本步骤。不得改用公开仓库。

- [ ] **Step 2: 双端实际配置增加相同配置段**

在两端 `config.yaml` 的 `webui` 段后增加：

```yaml
# 定时上传运行日志到独立私有仓库，按微信号昵称分目录；不影响微信任务。
# 缺失或 enabled=false 时完全关闭；失败只写 log_upload 日志，下轮重试。
log_upload:
  enabled: true
  repo: git@github.com:kingrenqt-blip/heishenhua-logs.git
  interval_sec: 1800
```

- [ ] **Step 3: 更新 Windows 使用说明**

在 `windows/使用说明.txt` 末尾追加：

```text
七、运行日志自动上传（2026-12-05 新增）
    控制台定时循环运行时，每 30 分钟在后台上传一次：
      .wxmacro\logs\YYYYmmdd.jsonl
      .wxmacro\mission.log
    目标为私有 GitHub 仓库 heishenhua-logs，按微信号昵称分目录保存。
    本机克隆位于 .wxmacro\log-upload，不参与代码更新。
    截图、配置、状态、数据库与凭据不上传；失败只写 log_upload 日志，
    30 分钟后重试，不影响微信任务。Windows 首次使用需配置仅允许读写
    heishenhua-logs 的 Deploy Key，私钥留在本机 .wxmacro。
```

- [ ] **Step 4: 运行双端全量测试**

```bash
cd /Users/renqiangtang/Documents/黑神话/wechat-macro
.venv/bin/python -m unittest discover -s tests -q
cmp wxmacro/logsync.py windows/wxmacro/logsync.py
cmp wxmacro/scheduler.py windows/wxmacro/scheduler.py
```

Expected: `OK`，`cmp` 无输出。

```bash
cd /Users/renqiangtang/Documents/黑神话/wechat-macro/windows
../.venv/bin/python -m unittest discover -s tests -q
```

Expected: `OK`。

- [ ] **Step 5: Mac 实机执行一次并验证目录**

```bash
cd /Users/renqiangtang/Documents/黑神话/wechat-macro
.venv/bin/python - <<'PY'
import json
from wxmacro.config import Config
from wxmacro import logsync, scheduler
cfg = Config.load('config.yaml')
out = logsync.sync_once(cfg, scheduler.counter_instance(cfg))
print(json.dumps(out, ensure_ascii=False))
assert out['status'] == 'sent', out
PY
```

Expected: 输出 `status: sent`，私有仓库出现 `<微信号>/logs/YYYYmmdd.jsonl` 和 `<微信号>/mission.log`。

- [ ] **Step 6: 提交配置与说明并推送**

在 `windows` 仓库执行：

```bash
git add config.yaml 使用说明.txt wxmacro/logsync.py wxmacro/scheduler.py tests/test_logsync.py
git commit -m "feat: 启用私有 GitHub 日志定时上传"
git push origin HEAD:main
git status --short
```

Expected: 工作区无本次相关未提交文件。Windows 配置 Deploy Key 后，由其现有调度自动上传；无需新增 schtasks 或 launchd 项。

## 最终自审

- 规格中的日志范围、昵称目录、30 分钟、后台防重入、空仓库、rebase、一次重试、失败隔离、凭据不落地提交、双端一致与测试均对应 Task 1~5。
- 实际配置只有在真实私有仓库可访问后才启用；仓库不可访问时不得以公开仓库替代。
- 不增加控制台按钮、第二套系统调度或日志分析功能。
