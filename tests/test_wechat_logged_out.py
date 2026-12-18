"""微信退出登录/停在登录窗口的识别与降级（2026-12-19 飞龙在天2、好运气两台 Windows 全天被拒复盘）。

登录窗标题也叫「微信」，find_window 会一直把它当主窗口返回，标题区校验必然对不上；
旧逻辑把它当「切错群」去自动切群并刷几百条 guard_wrong_chat/天。这里锁定：
  1) 标题校验失败时先 OCR 判登录窗特征词，命中就抛 WeChatLoggedOut（GuardError 子类）；
  2) 不再走 auto_switch/记录「找不到群」；
  3) wechat_logged_out 限频记录并挂起调度等待重新登录。
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wxmacro import safety, scheduler


class TestLoggedOutDetection(unittest.TestCase):
    def test_login_window_hit(self):
        self.assertEqual(safety.login_window_hit("微信 仅传输文件"), "仅传输文件")
        self.assertEqual(safety.login_window_hit("请使用手机微信扫码登录"), "扫码登录")
        self.assertEqual(safety.login_window_hit("部落常驻详情公告 今日挑战"), "")

    def test_login_window_hit_empty(self):
        self.assertEqual(safety.login_window_hit(""), "")
        self.assertEqual(safety.login_window_hit(None), "")

    def test_looks_logged_out_hits_on_first_pass(self):
        lines = [mock.Mock(text="仅传输文件", confidence=0.9)]
        with mock.patch.object(safety.ocr, "recognize", return_value=lines):
            self.assertEqual(safety.looks_logged_out(object()), "仅传输文件")

    def test_looks_logged_out_miss_on_ocr_error(self):
        with mock.patch.object(safety.ocr, "recognize", side_effect=RuntimeError("boom")):
            self.assertEqual(safety.looks_logged_out(object()), "")

    def test_logged_out_is_guard_error_subclass(self):
        self.assertTrue(issubclass(safety.WeChatLoggedOut, safety.GuardError))


class TestEnsureChatLoggedOut(unittest.TestCase):
    def setUp(self):
        scheduler._LOGGED_OUT.update(until=0.0, last_log=0.0)
        scheduler._SWITCH_BACKOFF.update(target="", until=0.0)
        scheduler._SWITCH_DEAD.clear()

    def test_login_window_raises_and_skips_auto_switch(self):
        cfg = mock.Mock()
        records = []
        with mock.patch.object(scheduler.capture, "title_crops", return_value=[object()]), \
             mock.patch.object(safety, "verify_target",
                               side_effect=safety.GuardError("标题区没命中目标会话")), \
             mock.patch.object(safety, "looks_logged_out", return_value="仅传输文件"), \
             mock.patch.object(scheduler, "record",
                               side_effect=lambda c, ev, **kw: records.append((ev, kw))), \
             mock.patch.object(scheduler.act, "switch_chat") as sw:
            with self.assertRaises(safety.WeChatLoggedOut):
                scheduler._ensure_chat(cfg, object(), "zhaixing_tower", object())
            # 10 分钟限频：第二次不再重复记告警，但仍保持挂起
            with self.assertRaises(safety.WeChatLoggedOut):
                scheduler._ensure_chat(cfg, object(), "zhaixing_tower", object())
        sw.assert_not_called()
        self.assertEqual([r[0] for r in records], ["wechat_logged_out"])
        self.assertEqual(records[0][1]["task"], "zhaixing_tower")
        self.assertTrue(scheduler._logged_out_waiting())

    def test_gate_expires_for_reprobe(self):
        scheduler._LOGGED_OUT["until"] = 0.0
        self.assertFalse(scheduler._logged_out_waiting())
        with mock.patch.object(scheduler, "record"):
            scheduler._note_logged_out(mock.Mock(), {"name": "t"}, "微信已退出登录")
        self.assertTrue(scheduler._logged_out_waiting())
        self.assertFalse(scheduler._logged_out_waiting(now=scheduler.time.time() + 999))


if __name__ == "__main__":
    unittest.main(verbosity=2)
