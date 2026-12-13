import os
import sys
import tempfile
import unittest
from unittest import mock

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
    d = state_dir or tempfile.mkdtemp(prefix="wxmacro-db-")
    path = os.path.join(d, "config.yaml")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(BASE + extra)
    cfg = Config.load(path)
    return cfg


class TestConfigAndFallback(unittest.TestCase):
    """没配 / 没驱动 / 连不上都必须安静降级，绝不影响发送主流程。"""

    def tearDown(self):
        ledgerdb._FAIL_UNTIL = 0.0
        ledgerdb._FAIL_REASON = ""

    def test_missing_section_is_disabled(self):
        cfg = make_cfg()
        conf = ledgerdb.db_conf(cfg)
        self.assertFalse(conf["enabled"])
        self.assertFalse(ledgerdb.available(cfg))
        self.assertFalse(ledgerdb.append(cfg, "liujie", {"ts": "2026-11-26T08:00:00", "event": "x"}))
        self.assertEqual(ledgerdb.fetch(cfg, "liujie"), [])
        self.assertIsNone(ledgerdb.liujie_tier(cfg))
        self.assertIsNone(ledgerdb.liujie_settle(cfg, "2026-11-26", "sig", "win", lambda t: 0))
        self.assertEqual(ledgerdb.liujie_bets(cfg, "2026-11-26"), [])
        self.assertFalse(ledgerdb.liujie_record_bet(cfg, "2026-11-26", "08:00", "妖", 1000000))
        # 2026-12-13：次数台账库不可用时改落本地 JSONL，所以 set_counter 返回 True
        # （表示「记账成功」），但库里查不到，counters 回落读本地同一份文件。
        self.assertTrue(ledgerdb.set_counter(cfg, "daguai", 3, cap=8,
                                             day="2026-11-26", instance="ut-local"))
        rows = ledgerdb.counters(cfg, "2026-11-26")
        self.assertEqual([(r["task"], r["value"], r["instance"]) for r in rows],
                         [("daguai", 3, "ut-local")])

    def test_defaults_point_at_game_db(self):
        cfg = make_cfg("ledger_db: {enabled: true}\n")
        conf = ledgerdb.db_conf(cfg)
        self.assertTrue(conf["enabled"])
        self.assertEqual(conf["dbname"], "game")
        self.assertEqual(conf["user"], "postgres")
        self.assertEqual(conf["port"], 5432)
        self.assertEqual(conf["connect_timeout"], 3)

    def test_missing_driver_degrades(self):
        cfg = make_cfg("ledger_db: {enabled: true}\n")
        with unittest.mock.patch.object(ledgerdb, "_load_driver", return_value=None):
            self.assertFalse(ledgerdb.available(cfg))
            self.assertFalse(ledgerdb.append(cfg, "liujie", {"ts": "2026-11-26T08:00:00"}))
            self.assertEqual(ledgerdb.liujie_bets(cfg, "2026-11-26"), [])

    def test_connection_refused_degrades_fast(self):
        cfg = make_cfg("""
ledger_db:
  enabled: true
  host: 127.0.0.1
  port: 1
  connect_timeout: 1
  retry_backoff_sec: 30
""")
        self.assertFalse(ledgerdb.available(cfg))
        # 第一次失败落负缓存：30 秒内不再尝试，调度循环不会被拖慢
        self.assertFalse(ledgerdb.available(cfg))
        self.assertTrue(ledgerdb.last_error())


class TestRowKey(unittest.TestCase):
    def test_same_row_same_key(self):
        row = {"ts": "2026-11-26T08:00:00", "event": "round", "ranked": [[{"faction": "妖"}]]}
        other = {"event": "round", "ts": "2026-11-26T08:00:00", "ranked": [[{"faction": "妖"}]]}
        self.assertEqual(ledgerdb.row_key("liujie", row), ledgerdb.row_key("liujie", other))

    def test_different_content_different_key(self):
        a = {"ts": "2026-11-26T08:00:00", "event": "round"}
        b = {"ts": "2026-11-26T08:00:00", "event": "result"}
        self.assertNotEqual(ledgerdb.row_key("liujie", a), ledgerdb.row_key("liujie", b))
        self.assertNotEqual(ledgerdb.row_key("liujie", a), ledgerdb.row_key("wealth", a))

    def test_day_of(self):
        self.assertEqual(ledgerdb._day_of("2026-11-26T08:00:00"), "2026-11-26")
        self.assertEqual(len(ledgerdb._day_of("坏数据")), 10)


class TestLocalCounterFallback(unittest.TestCase):
    """2026-12-13 用户：Windows 那台没数据库、库 IP 也是错的，打怪等任务的次数
    台账一条都写不进库。现在库不可用时落本地 task_counter.jsonl，控制台照常能读。"""

    def setUp(self):
        ledgerdb._FAIL_UNTIL = 0.0
        ledgerdb._FAIL_REASON = ""
        self.cfg = make_cfg()          # 未配 ledger_db → enabled=False，等价没库

    def test_no_db_writes_local_file_and_reads_back(self):
        self.assertFalse(ledgerdb.available(self.cfg))
        ok = ledgerdb.set_counter(self.cfg, "daguai", 8, cap=8,
                                  day="2000-01-01", instance="ut-win")
        self.assertTrue(ok)
        path = os.path.join(self.cfg.state_dir, "task_counter.jsonl")
        self.assertTrue(os.path.exists(path))
        rows = {r["task"]: r for r in ledgerdb.counters(self.cfg, "2000-01-01")}
        self.assertEqual(rows["daguai"]["value"], 8)
        self.assertEqual(rows["daguai"]["cap"], 8)
        self.assertEqual(rows["daguai"]["instance"], "ut-win")

    def test_local_counter_keeps_max_value(self):
        for val in (1, 3, 2):
            ledgerdb.set_counter(self.cfg, "daguai", val, cap=8,
                                 day="2000-01-01", instance="ut-win")
        rows = ledgerdb.counters(self.cfg, "2000-01-01", task="daguai")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["value"], 3)


class TestRealPostgres(unittest.TestCase):
    """真库联调（有 PG 才跑）：建表、去重、档位 LWW、榜单只结算一次。

    用独立库 game_test，避免污染生产 game；没有 PG / 驱动的机器自动跳过。
    """

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="wxmacro-pg-")
        cls.cfg = make_cfg("""
ledger_db:
  enabled: true
  host: 127.0.0.1
  port: 5432
  dbname: game_test
  user: postgres
  password: postgres
  connect_timeout: 2
""", state_dir=cls.dir)
        try:
            import psycopg2
            conn = psycopg2.connect(host="127.0.0.1", port=5432, dbname="game",
                                    user="postgres", password="postgres", connect_timeout=2)
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute("SELECT 1 FROM pg_database WHERE datname='game_test'")
            if not cur.fetchone():
                cur.execute("CREATE DATABASE game_test")
            cur.close()
            conn.close()
        except Exception as exc:  # 没 PG / 没权限 → 整类跳过
            raise unittest.SkipTest("PostgreSQL 不可用: %s" % exc)
        if not ledgerdb.available(cls.cfg):
            raise unittest.SkipTest("game_test 连不上: %s" % ledgerdb.last_error())
        os.environ["WXMACRO_INSTANCE"] = "ut-main"

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("WXMACRO_INSTANCE", None)
        conn = ledgerdb._conn(cls.cfg)
        cur = conn.cursor()
        cur.execute("DELETE FROM ledger_event WHERE instance LIKE 'ut-%'")
        cur.execute("DELETE FROM liujie_board WHERE day = '2000-01-01'::date")
        cur.execute("DELETE FROM liujie_bet WHERE day = '2000-01-01'::date")
        cur.execute("DELETE FROM task_counter WHERE day = '2000-01-01'::date")
        cur.execute("DELETE FROM shared_state WHERE key = 'liujie_tier'")
        cur.close()
        ledgerdb._FAIL_UNTIL = 0.0

    def test_append_dedupes_same_row(self):
        row = {"ts": "2026-11-26T08:00:00", "event": "round", "first": {"faction": "妖"}}
        self.assertTrue(ledgerdb.append(self.cfg, "unittest_ledger", row))
        self.assertTrue(ledgerdb.append(self.cfg, "unittest_ledger", row))  # 幂等
        rows = ledgerdb.fetch(self.cfg, "unittest_ledger")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event"], "round")

    def test_tier_last_write_wins(self):
        # 时间戳用远期固定值：别的用例（判榜 settle）会用「当前时间」写一行，
        # 固定写 08:00 在早上跑没问题、到了 09 点以后就会被那行盖掉，测试变脆。
        ledgerdb.liujie_set_tier(self.cfg, 1, at="2099-01-01T00:00:00", by="ut-a")
        self.assertEqual(ledgerdb.liujie_tier(self.cfg)["tier"], 1)
        # 更旧的时间戳不能覆盖
        ledgerdb.liujie_set_tier(self.cfg, 2, at="2098-01-01T00:00:00", by="ut-b")
        self.assertEqual(ledgerdb.liujie_tier(self.cfg)["tier"], 1)
        # 更新的覆盖
        ledgerdb.liujie_set_tier(self.cfg, 2, at="2100-01-01T00:00:00", by="ut-c")
        got = ledgerdb.liujie_tier(self.cfg)
        self.assertEqual(got["tier"], 2)
        self.assertEqual(got["by"], "ut-c")

    def test_board_settled_only_once(self):
        ledgerdb.liujie_set_tier(self.cfg, 2, at="2026-11-26T06:00:00")
        first = ledgerdb.liujie_settle(self.cfg, "2000-01-01", "sig-1", "lose",
                                       lambda cur: 0, faction="妖", winner="龙")
        self.assertEqual(first, {"claimed": True, "tier": 0})
        self.assertEqual(ledgerdb.liujie_tier(self.cfg)["tier"], 0)
        # 另一台实例看到同一张榜：不重复改档位，只拿到当前共享档位
        second = ledgerdb.liujie_settle(self.cfg, "2000-01-01", "sig-1", "win",
                                        lambda cur: 2, faction="龙", winner="龙")
        self.assertEqual(second["claimed"], False)
        self.assertEqual(second["tier"], 0)
        self.assertEqual(ledgerdb.liujie_tier(self.cfg)["tier"], 0)

    def test_counter_roundtrip_and_never_regresses(self):
        ledgerdb.set_counter(self.cfg, "daguai", 3, cap=8, day="2000-01-01", instance="ut-vm")
        ledgerdb.set_counter(self.cfg, "daguai", 6, cap=8, day="2000-01-01", instance="ut-vm")
        # 重启后本地计数回退到 1：库里不能跟着倒退（GREATEST）
        ledgerdb.set_counter(self.cfg, "daguai", 1, cap=8, day="2000-01-01", instance="ut-vm")
        ledgerdb.set_counter(self.cfg, "hehuan", 2, cap=5, day="2000-01-01", instance="ut-vm")
        rows = {r["task"]: r for r in ledgerdb.counters(self.cfg, "2000-01-01")}
        self.assertEqual(rows["daguai"]["value"], 6)
        self.assertEqual(rows["daguai"]["cap"], 8)
        self.assertEqual(rows["hehuan"]["value"], 2)
        self.assertEqual(rows["hehuan"]["cap"], 5)
        self.assertEqual(rows["daguai"]["instance"], "ut-vm")
        # 只查指定任务
        only = ledgerdb.counters(self.cfg, "2000-01-01", task="hehuan")
        self.assertEqual([r["task"] for r in only], ["hehuan"])

    def test_bets_roundtrip_and_exclude_self(self):
        ledgerdb.liujie_record_bet(self.cfg, "2000-01-01", "08:00", "妖", 1000000, instance="ut-vm")
        ledgerdb.liujie_record_bet(self.cfg, "2000-01-01", "08:00", "妖", 5000000, instance="ut-vm")
        rows = ledgerdb.liujie_bets(self.cfg, "2000-01-01")
        mine = [r for r in rows if r["side"] == "ut-vm"]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["amount"], 5000000)   # 同 slot 覆盖，不叠加
        self.assertEqual(ledgerdb.liujie_bets(self.cfg, "2000-01-01",
                                              exclude_instance="ut-vm"), [])


if __name__ == "__main__":
    unittest.main()
