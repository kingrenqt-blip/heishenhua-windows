import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime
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
        self.assertEqual(rel, ["20261205/20261205.jsonl", "mission.log"])
        for src, _ in out:
            self.assertTrue(os.path.isfile(src))

    def test_counter_snapshot_only_today_latest(self):
        today = datetime.now().strftime("%Y-%m-%d")
        os.makedirs(self.cfg.state_dir, exist_ok=True)
        path = os.path.join(self.cfg.state_dir, "task_counter.jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"day": "2000-01-01", "instance": "ut",
                                 "task": "hehuan", "value": 1, "cap": 5}) + "\n")
            fh.write(json.dumps({"day": today, "instance": "ut",
                                 "task": "daguai", "value": 3, "cap": 8}) + "\n")
            fh.write(json.dumps({"day": today, "instance": "ut",
                                 "task": "daguai", "value": 8, "cap": 8}) + "\n")
        out = dict((rel, src) for src, rel in logsync.source_files(self.cfg))
        self.assertIn("task_counter_today.jsonl", out)
        with open(out["task_counter_today.jsonl"], encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual([(r["task"], r["value"]) for r in rows], [("daguai", 8)])

    def test_git_env_has_identity_defaults(self):
        env = logsync._git_env()
        self.assertEqual(env["GIT_COMMITTER_EMAIL"], "wxmacro-log-uploader@localhost")
        self.assertEqual(env["GIT_AUTHOR_NAME"], "wxmacro-log-uploader")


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
        with open(os.path.join(checkout, "龙霸天", "20261205", "20261205.jsonl"),
                  encoding="utf-8") as fh:
            self.assertIn("task_fire", fh.read())
        with open(os.path.join(checkout, "龙霸天", "mission.log"), encoding="utf-8") as fh:
            self.assertIn("秘境日志", fh.read())
        self.assertFalse(os.path.exists(
            os.path.join(checkout, "龙霸天", "20261205", "notes.txt")))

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

    def test_remote_truncated_same_folder_keeps_local_snapshot(self):
        """远端把同一个号的文件截短后，再同步必须成功且以本机整份快照为准。

        2026-12-17 事故：另一处写入把 龙霸天 当天 jsonl 压成 2 行，之后每轮
        pull --rebase 都撞同一个冲突，日志上传卡死一上午。
        """
        self.assertEqual(logsync.sync_once(self.cfg, "龙霸天")["status"], "sent")
        other = os.path.join(self.dir, "other")
        subprocess.run(["git", "clone", self.remote, other],
                       check=True, capture_output=True)
        folder = os.path.join(other, "龙霸天")
        with open(os.path.join(folder, "20261205", "20261205.jsonl"), "w",
                  encoding="utf-8") as fh:
            fh.write("{}\n")
        with open(os.path.join(folder, "mission.log"), "w", encoding="utf-8") as fh:
            fh.write("截断\n")
        subprocess.run(["git", "-c", "user.name=other", "-c", "user.email=other@localhost",
                        "commit", "-am", "truncated"], cwd=other, check=True,
                       capture_output=True)
        subprocess.run(["git", "push", "origin", "HEAD:main"], cwd=other, check=True,
                       capture_output=True)

        with open(os.path.join(self.cfg.state_dir, "mission.log"), "a", encoding="utf-8") as fh:
            fh.write("新增一行\n")
        out = logsync.sync_once(self.cfg, "龙霸天")
        self.assertEqual(out["status"], "sent", out)
        checkout = os.path.join(self.dir, "after")
        subprocess.run(["git", "clone", self.remote, checkout],
                       check=True, capture_output=True)
        with open(os.path.join(checkout, "龙霸天", "mission.log"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("秘境日志", text)
        self.assertIn("新增一行", text)
        self.assertNotIn("截断", text)

    def test_counter_snapshot_pushed_without_git_identity(self):
        """机器没配 git 身份时也要能提交/合并（VM 现状），并带上当日次数快照。"""
        today = datetime.now().strftime("%Y-%m-%d")
        with open(os.path.join(self.cfg.state_dir, "task_counter.jsonl"), "w",
                  encoding="utf-8") as fh:
            fh.write(json.dumps({"day": today, "instance": "龙霸天", "task": "daguai",
                                 "value": 8, "cap": 8,
                                 "updated_at": today + "T10:00:00"}) + "\n")
        env = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
               "HOME": self.dir, "USERPROFILE": self.dir}
        with mock.patch.dict(os.environ, env):
            for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
                        "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
                os.environ.pop(key, None)
            out = logsync.sync_once(self.cfg, "龙霸天")
        self.assertEqual(out["status"], "sent", out)
        checkout = os.path.join(self.dir, "snap")
        subprocess.run(["git", "clone", self.remote, checkout],
                       check=True, capture_output=True)
        with open(os.path.join(checkout, "龙霸天", "task_counter_today.jsonl"),
                  encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual([(r["task"], r["value"], r["cap"]) for r in rows],
                         [("daguai", 8, 8)])

    def test_bad_remote_and_disabled_config_do_not_raise(self):
        bad = make_cfg(os.path.join(self.dir, "bad"), os.path.join(self.dir, "missing.git"))
        add_sources(bad)
        out = logsync.sync_once(bad, "龙霸天")
        self.assertEqual(out["status"], "failed")
        self.assertTrue(out["why"])
        off = make_cfg(os.path.join(self.dir, "off"), self.remote, enabled=False)
        add_sources(off)
        self.assertEqual(logsync.sync_once(off, "龙霸天")["status"], "skipped")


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


if __name__ == "__main__":
    unittest.main()
