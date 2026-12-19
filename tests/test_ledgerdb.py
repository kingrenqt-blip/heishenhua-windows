"""本地台账（2026-12-13 起不再连 PostgreSQL）的读写行为。"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wxmacro import ledgerdb
from wxmacro.config import Config

BASE = """
window: {owner: 微信}
target: {title_contains: ["部落4~15本①群"]}
regions:
  title: {x0: 0.19, y0: 0.0, x1: 0.8, y1: 0.06}
  messages: {x0: 0.19, y0: 0.06, x1: 1.0, y1: 0.81}
  composer: {x0: 0.2, y0: 0.82, x1: 0.97, y1: 0.95}
limits: {per_day_max: 3, min_interval_sec: 40, jitter_pct: 0.2, quiet_hours: ["01:00-08:00"]}
tasks:
  - {name: boss_attack, command: a, interval_sec: 300}
"""


def make_cfg(extra="", state_dir=None):
    d = state_dir or tempfile.mkdtemp(prefix="wxmacro-local-")
    path = os.path.join(d, "config.yaml")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(BASE + extra)
    return Config.load(path)


class TestRowKey(unittest.TestCase):
    def test_same_row_same_key(self):
        a = {"ts": "2026-11-26T09:00:00", "event": "fire", "x": 1}
        b = {"event": "fire", "x": 1, "ts": "2026-11-26T09:00:00"}
        self.assertEqual(ledgerdb.row_key("liujie", a), ledgerdb.row_key("liujie", b))

    def test_different_content_different_key(self):
        a = {"ts": "2026-11-26T09:00:00", "event": "fire"}
        b = {"ts": "2026-11-26T09:00:01", "event": "fire"}
        self.assertNotEqual(ledgerdb.row_key("liujie", a), ledgerdb.row_key("liujie", b))

    def test_day_of(self):
        self.assertEqual(ledgerdb._day_of("2026-11-26T09:00:00"), "2026-11-26")
        # 解析不出日期时回退到当天，不能抛
        self.assertEqual(len(ledgerdb._day_of("bad")), 10)


class TestNoDatabase(unittest.TestCase):
    def test_available_is_always_false(self):
        cfg = make_cfg()
        self.assertFalse(ledgerdb.available(cfg))
        self.assertEqual(ledgerdb.last_error(), "")


class TestInstanceName(unittest.TestCase):
    def test_config_instance_wins(self):
        # 同机双开靠顶层 instance 区分两份本机台账（原 ledger_db.instance）
        cfg = make_cfg("instance: mac2\n")
        self.assertEqual(ledgerdb.instance_name(cfg), "mac2")


class TestCountersLocal(unittest.TestCase):
    def setUp(self):
        self.cfg = make_cfg()

    def test_roundtrip(self):
        ok = ledgerdb.set_counter(self.cfg, "daguai", 8, cap=8,
                                  day="2000-01-01", instance="ut")
        self.assertTrue(ok)
        path = os.path.join(self.cfg.state_dir, "task_counter.jsonl")
        self.assertTrue(os.path.exists(path))
        rows = ledgerdb.counters(self.cfg, "2000-01-01")
        self.assertEqual([(r["task"], r["value"], r["cap"], r["instance"]) for r in rows],
                         [("daguai", 8, 8, "ut")])

    def test_never_regresses(self):
        for val in (1, 3, 2):
            ledgerdb.set_counter(self.cfg, "daguai", val, cap=8,
                                 day="2000-01-01", instance="ut")
        rows = ledgerdb.counters(self.cfg, "2000-01-01", task="daguai")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["value"], 3)

    def test_authoritative_counter_can_regress(self):
        # 本地发送 8 次不代表游戏完成 8 次；真实回执 2/8 时必须能向下校准。
        ledgerdb.set_counter(self.cfg, "daguai", 8, cap=8,
                             day="2000-01-01", instance="ut")
        ledgerdb.set_counter(self.cfg, "daguai", 2, cap=8, authoritative=True,
                             day="2000-01-01", instance="ut")
        rows = ledgerdb.counters(self.cfg, "2000-01-01", task="daguai")
        self.assertEqual(rows[0]["value"], 2)
        # 校准后普通写入仍保持只增不减。
        ledgerdb.set_counter(self.cfg, "daguai", 1, cap=8,
                             day="2000-01-01", instance="ut")
        self.assertEqual(ledgerdb.counters(
            self.cfg, "2000-01-01", task="daguai")[0]["value"], 2)

    def test_cap_kept_when_later_write_omits_it(self):
        ledgerdb.set_counter(self.cfg, "worldboss_summon", 1, cap=6,
                             day="2000-01-01", instance="ut")
        ledgerdb.set_counter(self.cfg, "worldboss_summon", 2,
                             day="2000-01-01", instance="ut")
        rows = ledgerdb.counters(self.cfg, "2000-01-01", task="worldboss_summon")
        self.assertEqual((rows[0]["value"], rows[0]["cap"]), (2, 6))

    def test_instances_are_separate_rows(self):
        ledgerdb.set_counter(self.cfg, "daguai", 3, cap=8, day="2000-01-01", instance="A")
        ledgerdb.set_counter(self.cfg, "daguai", 5, cap=8, day="2000-01-01", instance="B")
        rows = ledgerdb.counters(self.cfg, "2000-01-01", task="daguai")
        self.assertEqual([(r["instance"], r["value"]) for r in rows], [("A", 3), ("B", 5)])

    def test_bad_lines_are_ignored(self):
        path = os.path.join(self.cfg.state_dir, "task_counter.jsonl")
        os.makedirs(self.cfg.state_dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("not-json\n")
            fh.write(json.dumps({"day": "2000-01-01", "instance": "ut",
                                 "task": "daguai", "value": 4, "cap": 8}) + "\n")
        rows = ledgerdb.counters(self.cfg, "2000-01-01")
        self.assertEqual(rows[0]["value"], 4)


class TestTaskNotesLocal(unittest.TestCase):
    def setUp(self):
        self.cfg = make_cfg()

    def test_append_then_fetch_and_recent(self):
        ledgerdb.append(self.cfg, "task", {"ts": "2000-01-01T10:00:00", "task": "daguai",
                                           "status": "sent", "why": ""}, instance="ut")
        ledgerdb.append(self.cfg, "task", {"ts": "2000-01-01T10:10:00", "task": "boss_a",
                                           "status": "skipped", "why": "窗口外"}, instance="ut")
        rows = ledgerdb.fetch(self.cfg, "task", day="2000-01-01")
        self.assertEqual([r["task"] for r in rows], ["daguai", "boss_a"])
        recent = ledgerdb.recent_tasks(self.cfg, limit=1)
        self.assertEqual(recent[0]["task"], "boss_a")
        self.assertEqual(recent[0]["why"], "窗口外")

    def test_other_ledgers_are_noop(self):
        # 本地 jsonl 由 record_ledger 自己写，这里不再重复落盘
        self.assertFalse(ledgerdb.append(self.cfg, "liujie", {"ts": "2000-01-01T10:00:00"}))
        self.assertEqual(ledgerdb.fetch(self.cfg, "liujie"), [])


class TestLiujieLocal(unittest.TestCase):
    def setUp(self):
        self.cfg = make_cfg()

    def test_tier_last_write_wins(self):
        self.assertTrue(ledgerdb.liujie_set_tier(
            self.cfg, 1, at="2000-01-01T10:00:00", by="A"))
        self.assertFalse(ledgerdb.liujie_set_tier(
            self.cfg, 2, at="2000-01-01T09:00:00", by="B"))
        self.assertEqual(ledgerdb.liujie_tier(self.cfg)["tier"], 1)
        self.assertTrue(ledgerdb.liujie_set_tier(
            self.cfg, 2, at="2000-01-01T11:00:00", by="B"))
        self.assertEqual(ledgerdb.liujie_tier(self.cfg)["tier"], 2)

    def test_board_settled_only_once(self):
        first = ledgerdb.liujie_settle(
            self.cfg, "2000-01-01", "sig-1", "win",
            next_tier=lambda cur: 1 if cur is None else min(cur + 1, 2))
        self.assertTrue(first["claimed"])
        second = ledgerdb.liujie_settle(
            self.cfg, "2000-01-01", "sig-1", "win",
            next_tier=lambda cur: 9)
        self.assertFalse(second["claimed"])
        self.assertEqual(ledgerdb.liujie_tier(self.cfg)["tier"], 1)

    def test_bets_roundtrip_and_exclude_self(self):
        ledgerdb.liujie_record_bet(self.cfg, "2000-01-01", "1", "妖族", 1000000, instance="A")
        ledgerdb.liujie_record_bet(self.cfg, "2000-01-01", "2", "佛教", 5000000, instance="B")
        # 同实例同 slot 覆盖，不累加
        ledgerdb.liujie_record_bet(self.cfg, "2000-01-01", "1", "妖族", 2000000, instance="A")
        all_rows = ledgerdb.liujie_bets(self.cfg, "2000-01-01")
        self.assertEqual(sorted((r["slot"], r["amount"]) for r in all_rows),
                         [("1", 2000000), ("2", 5000000)])
        other = ledgerdb.liujie_bets(self.cfg, "2000-01-01", exclude_instance="A")
        self.assertEqual([r["side"] for r in other], ["B"])


class TestStats(unittest.TestCase):
    def test_stats_reports_local_counts(self):
        cfg = make_cfg()
        ledgerdb.set_counter(cfg, "daguai", 2, cap=8, day="2000-01-01", instance="ut")
        ledgerdb.append(cfg, "task", {"ts": "2000-01-01T10:00:00", "task": "daguai"}, instance="ut")
        info = ledgerdb.stats(cfg)
        self.assertTrue(str(info["db"]).startswith("local:"))
        self.assertEqual(info["ledgers"]["task"], 1)
        self.assertEqual(info["counters"], 1)


class TestCountersWithUpload(unittest.TestCase):
    """控制台要能看到别台随日志上传的当日次数快照。"""

    def setUp(self):
        self.cfg = make_cfg()
        self.day = "2000-01-01"

    def _write_upload(self, instance, rows):
        folder = os.path.join(self.cfg.state_dir, "log-upload", instance)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "task_counter_today.jsonl"), "w",
                  encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def test_upload_rows_merged_only_when_requested(self):
        ledgerdb.set_counter(self.cfg, "daguai", 8, cap=8, day=self.day, instance="龙霸天")
        self._write_upload("sky", [
            {"day": self.day, "instance": "sky", "task": "daguai", "value": 8,
             "cap": 8, "updated_at": self.day + "T10:00:00"},
            {"day": self.day, "instance": "sky", "task": "hehuan", "value": 5,
             "cap": 5, "updated_at": self.day + "T10:00:01"},
        ])
        local = ledgerdb.counters(self.cfg, self.day)
        self.assertEqual([r["instance"] for r in local], ["龙霸天"])
        merged = ledgerdb.counters(self.cfg, self.day, with_upload=True)
        got = {(r["instance"], r["task"]): (r["value"], r["cap"]) for r in merged}
        self.assertEqual(got[("sky", "daguai")], (8, 8))
        self.assertEqual(got[("sky", "hehuan")], (5, 5))
        self.assertEqual(got[("龙霸天", "daguai")], (8, 8))

    def test_upload_snapshot_other_day_ignored(self):
        self._write_upload("sky", [{"day": "1999-12-31", "instance": "sky",
                                    "task": "daguai", "value": 8, "cap": 8}])
        self.assertEqual(ledgerdb.counters(self.cfg, self.day, with_upload=True), [])

    def test_concat_alias_instance_merges_into_one(self):
        # 2026-12-19：旧配置把同号两个群昵称连写成「飞龙在天2@飞龙在天」，
        # 控制台/日志上传不应显示成两个微信号；与本机同名行的新数据合并。
        ledgerdb.set_counter(self.cfg, "daguai", 3, cap=8, day=self.day, instance="飞龙在天2")
        self._write_upload("飞龙在天2@飞龙在天", [
            {"day": self.day, "instance": "飞龙在天2@飞龙在天", "task": "daguai",
             "value": 8, "cap": 8, "updated_at": "2999-01-01T00:00:00"},
        ])
        rows = ledgerdb.counters(self.cfg, self.day, with_upload=True)
        got = {(r["instance"], r["task"]): r["value"] for r in rows}
        self.assertEqual(got, {("飞龙在天2", "daguai"): 8})


if __name__ == "__main__":
    unittest.main(verbosity=2)
