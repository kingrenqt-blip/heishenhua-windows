import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wxmacro.mission as mission_mod
from wxmacro import ocr
from wxmacro.mission import (
    KILL_TASK_UNKNOWN,
    SAFE_RE,
    Mission,
    parse_kill_task,
    parse_secret_trial_offer,
    parse_side_task_offer,
    parse_secret_trial_challenge,
    _accept_battle,
    _accept_gain,
    _accept_status,
    _accept_today,
    _accept_travel,
    _reply_block,
    _reply_block_info,
    _today_all_done,
    gain_summary,
    has_win,
    parse_explores,
    parse_gain,
    parse_location,
    parse_map,
    parse_realm,
    parse_remain,
    parse_task_progress,
    parse_today,
    parse_travel_secs,
    status_page_incomplete,
    today_progress,
    merge_zhenfa_needs,
    clean_zhenhun_targets,
    parse_zhenfa_needs,
    rank_zhenfa_realms,
)
from wxmacro.ocr import Line


def N(text):
    return ocr.normalize(text)


class TestParseLocation(unittest.TestCase):
    def test_status_form(self):
        self.assertEqual(parse_location(N("地点：【瑶光池】（08）大大六")), ("瑶光池", 8))

    def test_map_form(self):
        self.assertEqual(parse_location(N("当前位置：【神兵谷】（05）")), ("神兵谷", 5))

    def test_none_on_travel(self):
        self.assertIsNone(parse_location(N("【金乌巢】（09）【雷神台】（07）距离：73")))


class TestParseExplores(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(parse_explores(N("本地探索：3/3")), 3)
        self.assertEqual(parse_explores(N("本地探索：1/3")), 1)

    def test_four_per_location(self):
        # 分母仅表示游戏面板显示；2026-12-05 起换点门槛固定为 3 次。
        self.assertEqual(parse_explores(N("本地探索：3/4")), 3)
        self.assertEqual(parse_explores(N("本地探索：4/4")), 4)


class TestTravel(unittest.TestCase):
    def test_left_secs(self):
        self.assertEqual(parse_travel_secs(N("预计到达：14:57（还剩3分11秒）")), 191)

    def test_left_secs_long(self):
        self.assertEqual(parse_travel_secs(N("预计到达：13:42（还剩6分44秒）")), 404)

    def test_none(self):
        self.assertIsNone(parse_travel_secs(N("正在路上，途中不能探索")))


class TestParseMap(unittest.TestCase):
    def test_lines(self):
        b = N("•03【天罡台】距离68 4分46秒 13:52到．09【金乌巢】距离79 5分32秒 14:01到")
        self.assertEqual(parse_map(b), [(3, "天罡台", 68), (9, "金乌巢", 79)])

    def test_ignores_example(self):
        b = N("发送【前往#编号】例：【前往#08】")
        self.assertEqual(parse_map(b), [])


class TestParseToday(unittest.TestCase):
    def test_lines(self):
        b = N(
            "1.天门【探索3次六】2.九重天阶【探索3次】4.太阳神宫【探索0次X】"
            "20.天罡战魂殿【探索0次X】"
        )
        self.assertEqual(parse_today(b), {1: 3, 2: 3, 4: 0, 20: 0})


class TestAcceptToday(unittest.TestCase):
    """今日秘境回复只认带编号列表的，赶路状态回复必须被拒（线上踩过坑）。"""

    def test_accept_real_list(self):
        self.assertTrue(_accept_today(N("=====神界<秘境=====1.天门【探索3次】2.九重天阶【探索0次】")))
        self.assertTrue(_accept_today(N("1.龙门【探索0次】(当前不在该界,离开后记录已清空)")))

    def test_reject_travel_status(self):
        b = N("秘境移动中九天神域雷霆天宫【九重天阶】(02)【天火原】(06)距离:55"
              "正在路上,途中不能探索。发送【秘境返程】可立即返回出发点。")
        self.assertFalse(_accept_today(b))

    def test_reject_plain_status(self):
        self.assertFalse(_accept_today(N("界域:太古神界地点:【神兵谷】(05)本地探索:1/3")))
        self.assertFalse(_accept_today(""))


class TestParseRealm(unittest.TestCase):
    def test_status_anchor(self):
        self.assertEqual(parse_realm(N("界域:太古龙界地点:【青龙台】(06)本地探索:3/3")), "龙界")
        self.assertEqual(parse_realm(N("界域:太古神界地点:【神兵谷】(05)本地探索:1/3")), "神界")

    def test_today_header(self):
        self.assertEqual(parse_realm(N("=====龙界秘境=====(当前不在该界,离开后记录已清空)")), "龙界")

    def test_place_names_not_realms(self):
        self.assertIsNone(parse_realm(N("地点:【龙门】(01)本地探索:0/3")))
        self.assertIsNone(parse_realm(N("当前位置:【神兵谷】(05)本地探索:3/3")))
        self.assertIsNone(parse_realm(N("敌方剩余:25760")))


class TestParseRemain(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(parse_remain(N("敌方剩余：25760 你的秘境气血：152483")), 25760)

    def test_ocr_noise(self):
        self.assertEqual(parse_remain(N("敌方剩余：2576O")), 25760)


class TestTaskProgress(unittest.TestCase):
    def test_complete(self):
        self.assertEqual(parse_task_progress(N("任务：完成地点探索×5（5/5）")), (5, 5))

    def test_incomplete(self):
        self.assertIsNone(parse_task_progress(N("【观世仙使】完成地点探索×5（2/5）")))

    def test_ignores_local_explores(self):
        self.assertIsNone(parse_task_progress(N("本地探索：3/3")))


class TestWin(unittest.TestCase):
    def test_variants(self):
        for b in ("秘境战斗胜利", "【守关凶物】倒下了。", "你击败了【乾天界主】", "镇魂之战胜利"):
            self.assertTrue(has_win(N(b)))

    def test_not_win(self):
        self.assertFalse(has_win(N("敌方剩余：1380")))


class TestSafeRe(unittest.TestCase):
    def test_allowed(self):
        for c in ("秘境", "探索地点", "搜索资源", "进入传送阵", "前往#09", "前往#13",
                  "挑战镇魂#1", "挑战镇魂#10", "秘境#a", "秘境#q", "秘境#w", "秘境#e",
                  "提交任务", "接受任务", "离开秘境", "秘境地图", "今日秘境神界",
                  "秘境试炼",
                  "今日秘境龙界", "今日秘境妖界", "进入秘境#龙界", "放弃传送阵",
                  "技能", "状态", "回血", "骑乘#1",
                  # 六界全名（用户 2026-11-20 轮换）：进入指令用全名
                  "进入秘境#佛界", "进入秘境#神界", "进入秘境#道界", "进入秘境#巫界",
                  "进入秘境#九尾妖界", "进入秘境#太古龙界"):
            self.assertTrue(SAFE_RE.match(N(c)), c)

    def test_refused(self):
        for c in ("世界boss", "兑换#1", "boss#a", "轮回boss", "金币购买#33*2"):
            self.assertIsNone(SAFE_RE.match(N(c)), c)


def mkline(text, x, w=200):
    return Line(text, 0.9, x, 10, w, 20)


class TestReplyBlock(unittest.TestCase):
    def test_stops_at_next_mention(self):
        lines = [
            mkline("@sky", 100),
            mkline("你在【神兵谷】俯身搜寻。", 100),
            mkline("获得：", 100),
            mkline("金币×72799", 100),
            mkline("@蓝可乐", 100),
            mkline("秘境战斗胜利", 100),
        ]
        self.assertEqual(_reply_block(lines), N("@sky你在【神兵谷】俯身搜寻。获得：金币×72799"))

    def test_stops_at_right_bubble(self):
        lines = [
            mkline("@sky", 100),
            mkline("你在【金乌巢】发现了一片灵材", 100),
            mkline("秘境地图", 1400),
            mkline("你走了一圈", 100),
        ]
        self.assertEqual(_reply_block(lines), N("@sky你在【金乌巢】发现了一片灵材"))

    def test_empty_without_mention(self):
        self.assertEqual(_reply_block([mkline("秘境出发", 100)]), "")

    def test_accepts_renamed_mention_prefix(self):
        # 2026-11-23 05:13 实机：机器人改成 @ 发送人昵称（@龙霸天），
        # 写死 "@sky" 会读不到任何回复 → 秘境空转 494 次
        lines = [
            mkline("@龙霸天", 100),
            mkline("巫界秘境", 100),
            mkline("界域：巫界·蛮荒巫域·上古祭天", 100),
            mkline("地点：【九黎寨】(06) ★★☆☆☆", 100),
            mkline("本地探索：0/3", 100),
        ]
        blob = _reply_block(lines)
        self.assertTrue(blob.startswith(N("@龙霸天")))
        self.assertEqual(parse_realm(blob), "巫界")
        self.assertEqual(parse_location(blob), ("九黎寨", 6))
        self.assertEqual(parse_explores(blob), 0)

    def test_right_side_mention_is_not_a_reply(self):
        # 自己发的指令气泡（右侧，x 很大）永远不当回复
        lines = [
            mkline("@龙霸天", 1400),
            mkline("界域：巫界", 1400),
        ]
        self.assertEqual(_reply_block(lines), "")

    def test_bot_name_anchor_skips_mention_line(self):
        # 机器人昵称行（黑神话 星辰）+ 紧跟的 @我 行都跳过，正文从下一行算
        lines = [
            mkline("黑神话 星辰", 150, 128),
            mkline("@龙霸天", 176),
            mkline("巫界秘境", 176),
            mkline("本地探索：0/3", 176),
        ]
        blob = _reply_block(lines, ["@龙霸天"], ["黑神话"])
        self.assertEqual(blob, N("巫界秘境本地探索：0/3"))
        self.assertEqual(parse_explores(blob), 0)

    def test_other_players_panel_is_dropped(self):
        # 2026-11-23 17:15 实机：机器人给好运气也回了一块神界秘境，我们自己那条
        # 还没到，旧逻辑把好运气的神界面板读成自己的 → 「界域校正 → 神界」跑错界
        lines = [
            mkline("黑神话 星辰", 150, 128),
            mkline("@好运气", 176),
            mkline("神界秘境", 176),
            mkline("界域：神界·九天神域·雷霆天宫", 176),
            mkline("地点：【神兵谷】(05) ★★☆☆☆", 176),
            mkline("本地探索：3/3", 176),
        ]
        self.assertEqual(_reply_block(lines, ["@龙霸天"], ["黑神话"]), "")
        self.assertEqual(_reply_block_info(lines, ["@龙霸天"], ["黑神话"])[1], "@好运气")

    def test_picks_my_block_when_others_are_around(self):
        # 同一屏里先有别人的块、后面才是我那块：只认我那块的界域/地点
        lines = [
            mkline("@好运气", 176),
            mkline("神界秘境", 176),
            mkline("界域：神界·九天神域·雷霆天宫", 176),
            mkline("本地探索：3/3", 176),
            mkline("@龙霸天", 176),
            mkline("巫界秘境", 176),
            mkline("界域：巫界·蛮荒巫域·上古祭天", 176),
            mkline("地点：【乾坤殿】(14) ★★☆☆☆", 176),
            mkline("本地探索：1/3", 176),
        ]
        blob = _reply_block(lines, ["@龙霸天"], ["黑神话"])
        self.assertEqual(parse_realm(blob), "巫界")
        self.assertEqual(parse_location(blob), ("乾坤殿", 14))
        self.assertEqual(parse_explores(blob), 1)

    def test_header_line_with_bot_name_is_not_a_reply(self):
        # 群标题栏「部落常驻…黑神话…」也含机器人昵称：旧逻辑会从这起块，
        # 把标题栏的「<」当回复收下。块里没汉字/数字 → 不算回复
        lines = [
            mkline("部落常驻企 黑神话", 220),
            mkline("<", 45),
            mkline("••", 1084),
            mkline("好运气", 190),
            mkline("秘境", 228),
        ]
        self.assertEqual(_reply_block(lines, ["@龙霸天"], ["黑神话"]), "")

    def test_garbled_ascii_mention_still_read(self):
        # OCR 把 @sky 读成 @8ky：认不出是谁，按老逻辑当自己的，别整轮读空
        lines = [
            mkline("@8ky", 176),
            mkline("巫界秘境", 176),
            mkline("本地探索：2/3", 176),
        ]
        self.assertEqual(parse_explores(_reply_block(lines, ["@sky"], ["黑神话"])), 2)

    def test_mention_with_glued_content_still_matches(self):
        # 真实回复会粘连内容：@sky需要【秘境通行令】(金币商店1000万)
        lines = [
            mkline("@sky需要【秘境通行令】(金币商店1000万)", 176),
        ]
        blob = _reply_block(lines, ["@sky"], ["黑神话"])
        self.assertEqual(blob, N("@sky需要【秘境通行令】(金币商店1000万)"))
        self.assertTrue(mission_mod.is_pass_short(blob))

    def test_config_mentions_plumbed(self):
        m, _ = TestTodayGain()._mk(reply_from=["黑神话"], reply_mentions=["@龙霸天"])
        self.assertEqual(m.reply_from, ["黑神话"])
        self.assertEqual(m.reply_mentions, ["@龙霸天"])


ROUTE = [1, 2, 6, 7, 3, 5, 9, 13, 11, 10, 14, 15, 17, 19, 20, 18, 16, 12, 8, 4]


def _mk_mission(loc):
    import tempfile

    class Cfg:
        raw = {"mission": {"route": list(ROUTE)}}
        state_dir = tempfile.mkdtemp()

    m = Mission(Cfg())
    m._loc = ("某地", loc)
    m._explores = 3  # 直接测路线时视为当前点已完成强制探索
    return m


class TestReplyNamesConfig(unittest.TestCase):
    """2026-11-23 17:50 用户：只认哪个 @ 称呼「做成可以配置的」。"""

    def _mk(self, mentions=("@龙霸天",), state_dir=None):
        import tempfile

        class Cfg:
            raw = {"mission": {"route": list(ROUTE),
                               "reply_from": ["黑神话"],
                               "reply_mentions": list(mentions)}}
            state_dir = None

        Cfg.state_dir = state_dir or tempfile.mkdtemp()
        return Cfg, Mission(Cfg())

    def test_clean_accepts_forms_and_dedupes(self):
        self.assertEqual(mission_mod.clean_reply_mentions("龙霸天, @sky，龙霸天"),
                         ["@龙霸天", "@sky"])
        self.assertEqual(mission_mod.clean_reply_mentions(["@a", "b", "", None]), ["@a", "@b"])
        self.assertEqual(mission_mod.clean_reply_mentions(""), [])
        self.assertEqual(mission_mod.clean_reply_mentions(None), [])
        # 2026-12-19：同号多群昵称连写（@飞龙在天2@飞龙在天）拆成两个称呼
        self.assertEqual(mission_mod.clean_reply_mentions("@飞龙在天2@飞龙在天"),
                         ["@飞龙在天2", "@飞龙在天"])
        self.assertEqual(mission_mod.clean_reply_mentions(["@飞龙在天2@飞龙在天"]),
                         ["@飞龙在天2", "@飞龙在天"])

    def test_clean_rejects_illegal(self):
        with self.assertRaises(ValueError):
            mission_mod.clean_reply_mentions(["@"])
        with self.assertRaises(ValueError):
            mission_mod.clean_reply_mentions(["这个称呼非常非常非常非常非常非常非常非常长超过限制了"])

    def test_override_applies_and_reverts(self):
        cfg, m = self._mk()
        self.assertEqual(m.reply_mentions, ["@龙霸天"])
        self.assertEqual(m.reply_cfg()["source"], "config")
        out = m.set_reply_cfg("好运来")
        self.assertEqual(out["mentions"], ["@好运来"])
        self.assertEqual(out["source"], "ui")
        self.assertEqual(m.reply_mentions, ["@好运来"])
        # 存进 mission.json，重启后仍是控制台的值
        m2 = Mission(cfg)
        self.assertEqual(m2.reply_mentions, ["@好运来"])
        # 空串保存 = 撤销覆盖，回退 config.yaml
        m2.set_reply_cfg("")
        self.assertEqual(m2.reply_mentions, ["@龙霸天"])
        self.assertEqual(Mission(cfg).reply_mentions, ["@龙霸天"])

    def test_multiple_mentions_all_recognized(self):
        # 用户 2026-12-04：配置了几个微信名就识别几个，不只认第一个
        cfg, m = self._mk(mentions=("@龙霸天", "@好运来"))
        self.assertEqual(m.reply_mentions, ["@龙霸天", "@好运来"])
        for name in ("@龙霸天", "@好运来"):
            lines = [mkline(name, 176), mkline("巫界秘境", 176),
                     mkline("本地探索：1/3", 176)]
            blob = _reply_block(lines, m.reply_mentions, m.reply_from)
            self.assertIn("巫界秘境", blob, name)

    def test_override_affects_reply_blob(self):
        # 换成 @好运来 之后，机器人回给 @龙霸天 的块就不再被当成自己的
        cfg, m = self._mk()
        lines = [mkline("@龙霸天", 176), mkline("巫界秘境", 176),
                 mkline("本地探索：1/3", 176)]
        self.assertEqual(parse_explores(_reply_block(lines, m.reply_mentions,
                                                     m.reply_from)), 1)
        m.set_reply_cfg("@好运来")
        self.assertEqual(_reply_block(lines, m.reply_mentions, m.reply_from), "")

    def test_mention_digit_suffix_accepts_base_role_name(self):
        # 2026-12-19 飞龙在天2：配置 @飞龙在天2，游戏回复头是 @飞龙在天。
        verdict, _ = mission_mod._mention_verdict("@飞龙在天", ["@飞龙在天2"])
        self.assertEqual(verdict, "mine")
        verdict, _ = mission_mod._mention_verdict(
            "@飞龙在天❌上一层已通关，请先发送【进入#摘星楼】挑战第3层", ["@飞龙在天2"])
        self.assertEqual(verdict, "mine")
        # 反方向：配置 @飞龙在天，另一个群回复 @飞龙在天2 也是本机
        verdict, _ = mission_mod._mention_verdict("@飞龙在天2", ["@飞龙在天"])
        self.assertEqual(verdict, "mine")
        # 带中文后缀的仍是别人（@飞龙在天徒弟 / @飞龙在天2徒弟）
        verdict, _ = mission_mod._mention_verdict("@飞龙在天徒弟", ["@飞龙在天2"])
        self.assertEqual(verdict, "other")
        verdict, _ = mission_mod._mention_verdict("@飞龙在天2徒弟", ["@飞龙在天"])
        self.assertEqual(verdict, "other")

    def test_snapshot_exposes_reply_cfg(self):
        cfg, m = self._mk()
        r = m.snapshot()["reply"]
        self.assertEqual(r["mentions"], ["@龙霸天"])
        self.assertEqual(r["from"], ["黑神话"])
        self.assertEqual(r["source"], "config")


class TestRoute(unittest.TestCase):
    def test_next_from_middle(self):
        self.assertEqual(_mk_mission(2)._route_next(), 6)

    def test_next_from_first(self):
        self.assertEqual(_mk_mission(1)._route_next(), 2)

    def test_last_flips_back(self):
        # 2026-12-04：到端点折返，不再返回空导致原地卡住
        self.assertEqual(_mk_mission(4)._route_next(), 8)

    def test_loc_not_in_route(self):
        self.assertIsNone(_mk_mission(99)._route_next())

    def test_degraded_disables_route(self):
        m = _mk_mission(2)
        m._route_degraded = True
        self.assertIsNone(m._route_next())


def _today_page(overrides=None):
    """拼一份「今日秘境」20 点列表（默认每个点 3 次🌟）。"""
    parts = []
    for i in range(1, 21):
        c = (overrides or {}).get(i, 3)
        parts.append("%d.地点%d【探索%d次%s】" % (i, i, c, "🌟" if c >= 3 else "❌"))
    return "".join(parts)


class TestRouteLoop(unittest.TestCase):
    """2026-12-04 用户：路线到头要折返继续，别停在 4 号让 18/20 永远漏掉。"""

    def _m(self, loc=4, today=None):
        m = _mk_mission(loc)
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            if text.startswith("今日秘境"):
                return today or _today_page()
            return ""

        m.send_wait = fake
        m._sleep = lambda s: None
        return m, calls

    def test_end_flips_and_keeps_walking(self):
        m, calls = self._m(4, _today_page({18: 0}))
        m._move()
        self.assertIn("前往#08", calls)          # 4→8 折返
        self.assertNotIn("秘境地图", calls)       # 不再走地图兜底乱跳
        self.assertEqual(m.realm_state().get("route_dir"), -1)

    def test_reaches_start_then_turns_again(self):
        m, calls = self._m(1, _today_page({18: 0}))
        m.realm_state()["route_dir"] = -1
        m._move()
        self.assertIn("前往#02", calls)
        self.assertEqual(m.realm_state().get("route_dir"), 1)

    def test_end_all_done_leaves(self):
        m, calls = self._m(4, _today_page())
        m._read_gain = lambda tag="": None
        m._move()
        self.assertIn("离开秘境", calls)
        self.assertNotIn("前往#08", calls)

    def test_flip_clears_exhausted(self):
        m, _ = self._m(4)
        m.realm_state()["exhausted"] = {"10": time.strftime("%Y-%m-%d")}
        m._flip_route_dir()
        self.assertEqual(m.realm_state()["exhausted"], {})

    def test_seed_counts_reloads_new_day(self):
        m, calls = self._m(1, _today_page({18: 0}))
        rs = m.realm_state()
        rs.update(seeded=True, seed_date="2000-01-01",
                  counts={"18": 3}, exhausted={"10": "2000-01-01"})
        m._seed_counts()
        self.assertTrue(any(c.startswith("今日秘境") for c in calls))
        self.assertEqual(rs["counts"].get(18), 0)      # 以今日列表为准
        self.assertEqual(rs["exhausted"], {})          # 跨天清空
        self.assertEqual(rs["seed_date"], time.strftime("%Y-%m-%d"))
        calls.clear()
        m._seed_counts()                                # 同一天不重复查
        self.assertEqual(calls, [])

    def test_route_degrade_never_locks_travel(self):
        # 2026-12-05：旧逻辑达到阈值时在发送前 return，且计数只增不减，之后永远不再前往。
        m, calls = self._m(2)
        for _ in range(4):
            m._move()
        self.assertEqual(calls.count("前往#06"), 4)
        self.assertTrue(m._route_degraded)
        self.assertEqual(m._travel_tries, 0)

        calls.clear()

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            if text == "秘境地图":
                return N("06【下一站】距离1 1分00秒")
            return ""

        m.send_wait = fake
        m._move()
        self.assertIn("秘境地图", calls)
        self.assertIn("前往#06", calls)


class TestFleeBigKillTask(unittest.TestCase):
    """2026-12-04 用户：超过 5 只怪的秘境任务直接秘境逃跑放弃。"""

    BLOB = ("⚔️ 秘境战斗胜利 你施展【伏魔掌】，造成 10170 点伤害"
            "【巡山妖】倒下了。任务进度：1/30 遭遇【守关凶物】敌方气血：7975")

    def test_parse_over_five(self):
        self.assertEqual(mission_mod.parse_big_kill_progress(self.BLOB), (1, 30))

    def test_parse_five_or_less(self):
        self.assertIsNone(mission_mod.parse_big_kill_progress(
            "战斗胜利，任务进度：2/5，遭遇【守关凶物】"))

    def test_collect_progress_ignored(self):
        self.assertIsNone(mission_mod.parse_big_kill_progress("采集天金砂×20（2/20）"))

    def test_deliver_status_flees(self):
        m = _mk_mission2()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: (
            calls.append(text) or "")
        m._sleep = lambda s: None
        m._deliver_status(N("战斗进行中 " + self.BLOB))
        self.assertIn("秘境逃跑", calls)


class TestLocationJumpGuard(unittest.TestCase):
    """2026-12-03 用户：秘境没按 1-2-6-7-3-... 路线走。

    日志回放（12-02 22:41~22:52）：刚发「前往#07」，22:46 状态块却读出
    「地点18」（早上 09:06 去过 18 的旧回复），于是按路线表发了 18 的下一站
    16；22:52 又读回 7。位置突变必须先复核，不能直接信。
    """

    def _mk(self, loc=7, travel_target=7):
        m = _mk_mission(loc)
        m._travel_target = travel_target
        hits = []
        m._sync_location = lambda l, n: hits.append(("sync", l[1]))
        m._explore = lambda: hits.append("explore")
        m._move = lambda: hits.append("move")
        m._sleep = lambda s: None
        return m, hits

    @staticmethod
    def _blob(name, num):
        return "界域：巫界地点：【%s】（%02d）本地探索：3/3" % (name, num)

    def test_sudden_jump_not_trusted_first_time(self):
        m, hits = self._mk(loc=7, travel_target=7)
        m._deliver_status(self._blob("旧地点", 18))
        self.assertEqual(hits, [])            # 不探索、不换点、不写位置
        self.assertEqual(m._loc_suspect, 18)
        self.assertTrue(any("突变" in ln for ln in m.logs))

    def test_same_jump_twice_is_accepted(self):
        m, hits = self._mk(loc=7, travel_target=7)
        m._deliver_status(self._blob("旧地点", 18))
        m._deliver_status(self._blob("旧地点", 18))
        self.assertIn(("sync", 18), hits)     # 第二轮确认是真实换点
        self.assertIsNone(m._loc_suspect)

    def test_normal_arrival_not_suspected(self):
        # 刚发「前往#03」，状态读到 3 = 赶路到达，直接接受，不多等一轮
        m, hits = self._mk(loc=7, travel_target=3)
        m._deliver_status(self._blob("目的地", 3))
        self.assertEqual(hits[0], ("sync", 3))
        self.assertIsNone(m._loc_suspect)

    def test_same_location_unaffected(self):
        m, hits = self._mk(loc=7, travel_target=7)
        m._deliver_status(self._blob("九黎寨", 7))
        self.assertEqual(hits[0], ("sync", 7))
        self.assertIsNone(m._loc_suspect)


class TestAcceptTravel(unittest.TestCase):
    def test_accept_real_reply(self):
        b = N(
            "秘境出发万古龙域•东海龙宫【青龙台】(06)【龙渊】(02)距离:54坐骑速度:428"
            "预计到达:16:52(还剩3分47秒)正在路上,途中不能探索。发送【秘境返程】可立即返回出发点。"
        )
        self.assertTrue(_accept_travel(b))

    def test_reject_fail_reply(self):
        self.assertFalse(_accept_travel(N("无法前往：该地点不在当前路线")))

    def test_reject_unrelated(self):
        self.assertFalse(_accept_travel(N("界域:太古龙界地点:【青龙台】(06)本地探索:3/3")))


class TestAcceptSubmit(unittest.TestCase):
    def test_reject_battle_report_with_reward_words(self):
        battle = N("@龙霸天x【伏魔掌】造成570375点伤害!暴击!获得经验")
        self.assertFalse(mission_mod._accept_submit(battle))

    def test_accept_real_submit_result(self):
        self.assertTrue(mission_mod._accept_submit(N("任务完成，获得奖励：金币×1000")))
        self.assertTrue(mission_mod._accept_submit(N("没有可提交的秘境任务")))


def _today_blob(counts):
    return N("".join("%d.某地【探索%d次】" % (i, c) for i, c in counts))


class TestTodayAllDone(unittest.TestCase):
    def test_all_done(self):
        self.assertTrue(_today_all_done(_today_blob([(i, 3) for i in range(1, 21)])))

    def test_all_done_with_four_per_location(self):
        # 2026-11-22：上限改成 4 后，3 次不算全⭐，4 次才算
        self.assertFalse(_today_all_done(_today_blob([(i, 3) for i in range(1, 21)]), 4))
        self.assertTrue(_today_all_done(_today_blob([(i, 4) for i in range(1, 21)]), 4))

    def test_one_incomplete(self):
        cs = [(i, 3) for i in range(1, 21)]
        cs[5] = (6, 2)
        self.assertFalse(_today_all_done(_today_blob(cs)))

    def test_too_few_points_read(self):
        self.assertFalse(_today_all_done(_today_blob([(i, 3) for i in range(1, 18)])))

    def test_empty_reply(self):
        self.assertFalse(_today_all_done(N("=====龙界秘境=====(当前不在该界,离开后记录已清空)")))
        self.assertFalse(_today_all_done(""))


def _mk_mission2():
    import tempfile

    class Cfg:
        # 精简配置默认关掉「探索完发升级阵法」（单独在 TestZhenfaNeed 里打开），
        # 否则每个离开/停机用例都会多出 10 条 升级阵法#N
        raw = {"mission": {"route": list(ROUTE), "zhenfa_check": False}}
        state_dir = tempfile.mkdtemp()

    m = Mission(Cfg())
    m._sleep = lambda secs: None
    return m


class TestRealmSwitch(unittest.TestCase):
    """离开/切换/校正界域与「全部⭐才离开」逻辑（用户 2026-11-20）。"""

    def test_leave_cycles_to_first(self):
        m = _mk_mission2()
        m.data["realm_index"] = 1  # 龙界是最后一个
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or ""
        m._read_gain = lambda tag="": None      # 收益查询另有单测，这里只看指令顺序
        m._leave_realm()
        self.assertEqual(calls[0], "离开秘境")
        self.assertEqual(calls[1], "进入秘境#神界")
        self.assertEqual(m.data["realm_index"], 0)
        self.assertEqual(m.realm_state("神界").get("counts"), {})

    def test_leave_records_left_realm_before_send(self):
        # 2026-11-25 用户：每界每天只进一次，离开后当天不能再进。
        # 离开动作一旦发完就被停止（10:37 事故），若台账靠进入确认才记就会
        # 漏掉这一界；必须在发「离开秘境」前就记进 entered。
        m = _mk_mission2()
        seen = []

        def fake(text, timeout=15, accept=None, **kw):
            if text == "离开秘境":
                seen.append(list(m.today_realms()["entered"]))
            return ""

        m.send_wait = fake
        m._read_gain = lambda tag="": None
        m._leave_realm()
        self.assertEqual(seen, [["神界"]])  # 发离开前，当前界（神界）已记入台账
        self.assertIn("神界", m.today_realms()["entered"])

    def test_enter_realm_skips_entered_realm(self):
        # 2026-11-25：当前界只记在 entered（没走 blocked）也不能重进，
        # 否则「不在秘境」时反复「进入秘境#当前界」被游戏按每天一次拒绝、
        # 白耗通行令（10:38~10:41 神界卡死）。
        m = self._enter_m()
        m._mark_entered("神界")
        m.bag_check_command = "背包#秘境"
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or ""
        m._enter_realm()
        self.assertEqual(m.current_realm(), "龙界")
        self.assertNotIn("进入秘境#神界", calls)

    def _enter_m(self):
        import tempfile

        class Cfg:
            raw = {"mission": {"route": list(ROUTE),
                               "realms": ["神界", "龙界", "道界"],
                               "zhenfa_check": False}}
            state_dir = tempfile.mkdtemp()

        m = Mission(Cfg())
        m._sleep = lambda secs: None
        m._read_gain = lambda tag="": None
        return m

    def test_seed_counts_desync_corrects_realm(self):
        m = _mk_mission2()
        m.data["realm_index"] = 1  # 以为在龙界，实际在神界

        def fake(text, timeout=15, accept=None, **kw):
            if text.startswith("今日秘境"):
                return N("=====龙界秘境=====(当前不在该界,离开后记录已清空)1.龙门【探索0次】")
            if text == "秘境":
                return N("界域:太古神界地点:【神兵谷】(05)本地探索:1/3")
            return ""

        m.send_wait = fake
        m._seed_counts()
        self.assertEqual(m.data["realm_index"], 0)
        self.assertFalse(m.realm_state("龙界").get("seeded"))
        self.assertEqual(m.realm_state("神界").get("counts"), {})

    def test_seed_counts_all_done_leaves(self):
        m = _mk_mission2()
        m.send_wait = lambda text, timeout=15, accept=None, **kw: _today_blob(
            [(i, 3) for i in range(1, 21)])
        left = []
        m._leave_realm = lambda: left.append(1)
        m._seed_counts()
        self.assertEqual(left, [1])
        self.assertEqual(m.data["entry_leave_streak"], 1)

    def test_seed_counts_streak_finishes(self):
        m = _mk_mission2()
        m.data["entry_leave_streak"] = 1  # 两个界域都全⭐过了
        m.send_wait = lambda text, timeout=15, accept=None, **kw: _today_blob(
            [(i, 3) for i in range(1, 21)])
        left = []
        m._leave_realm = lambda: left.append(1)
        m._seed_counts()
        self.assertTrue(m._finished)
        self.assertEqual(m._finished_reason, "realms")
        self.assertEqual(left, [])

    def test_step_corrects_realm_from_status(self):
        m = _mk_mission2()
        m.data["realm_index"] = 1
        m.send_wait = lambda text, timeout=15, accept=None, **kw: N(
            "界域:太古神界地点:【神兵谷】(05)本地探索:1/3")
        m._step()
        self.assertEqual(m.data["realm_index"], 0)

    def test_step_battle_hijack_fights(self):
        # 赶路中撞怪的状态回复没有「战斗进行中」，但有遭遇+敌方，必须开打
        m = _mk_mission2()
        fought = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: N(
            "遭遇【古佛残影的试炼】地点:【天罚崖】敌方气血:35754你的秘境气血:157770")
        m.fight = lambda max_hits=12: fought.append(1) or "won"
        m._step()
        self.assertEqual(fought, [1])

    def test_step_travel_status_requests_worldboss(self):
        # 2026-11-23：状态回复显示赶路中，空等期间请调度器插一轮世界boss
        m = _mk_mission2()
        sleeps = []
        m._sleep = lambda s: sleeps.append(s)
        m.send_wait = lambda text, timeout=15, accept=None, **kw: N("正在路上，途中不能探索")
        with mock.patch("wxmacro.mission.scheduler.request_worldboss_from_mission") as kick:
            m._step()
            kick.assert_called_once()
            self.assertIn("赶路", kick.call_args[0][0])
        self.assertEqual(len(sleeps), 1)  # 赶路的 300 秒照睡

    def test_step_unrecognized_reply_backs_off(self):
        # 读不懂的回复别立刻重问，等 20 秒再查（用户 2026-11-20：别频繁发秘境）
        m = _mk_mission2()
        sleeps = []
        m._sleep = lambda s: sleeps.append(s)
        m.send_wait = lambda text, timeout=15, accept=None, **kw: N(
            "你在【天罚崖】另遇【古佛残影】当前任务:【五行道人】采集破阵石x20(1/20)")
        m._step()
        self.assertEqual(sleeps, [20])

    def test_move_all_done_leaves(self):
        m = _mk_mission2()
        m._loc = ("某地", 4)  # 路线最后一个点
        m._explores = 3
        m.send_wait = lambda text, timeout=15, accept=None, **kw: _today_blob(
            [(i, 3) for i in range(1, 21)])
        left = []
        m._leave_realm = lambda: left.append(1)
        m._move()
        self.assertEqual(left, [1])

    def test_move_sleeps_out_travel(self):
        # 赶路 5 分钟起步，别在路上频繁发秘境（用户 2026-11-20）
        m = _mk_mission2()
        m._loc = ("某地", 3)
        m._explores = 3
        sleeps = []
        m._sleep = lambda s: sleeps.append(s)
        m.send_wait = lambda text, timeout=15, accept=None, **kw: N("正在路上")
        with mock.patch("wxmacro.mission.scheduler.request_worldboss_from_mission") as kick:
            m._move()
            kick.assert_called_once()
            self.assertIn("赶路", kick.call_args[0][0])
        self.assertEqual(sleeps, [3, 300])

    def test_move_sleeps_eta_plus_slack(self):
        m = _mk_mission2()
        m._loc = ("某地", 3)
        m._explores = 3
        sleeps = []
        m._sleep = lambda s: sleeps.append(s)
        m.send_wait = lambda text, timeout=15, accept=None, **kw: N(
            "预计到达：14:57（还剩3分11秒）")
        m._move()
        self.assertEqual(sleeps, [3, 191 + 15])


class TestHallMissing(unittest.TestCase):
    """2026-11-29 用户：回复「此处没有启动的传送阵」= 该地点传送阵未激活。
    进阵指令按地点节流不再白发；但只要触发进阵就仍挑战镇魂（不错过），
    未确认进阵时的挑战被拒/无回复不误标已打。"""

    LOC = "界域:太古神界地点:【神兵谷】(05)发现超远距传送阵，【进入传送阵】"

    def _m(self, replies):
        # replies: {指令关键字: 回复文本}；回复不匹配 accept 时模拟超时返回 ""
        m = _mk_mission2()
        m.targets = [1]
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            for needle, reply in replies.items():
                if needle in text:
                    if accept is None or accept(N(reply)):
                        return N(reply)
                    return ""   # 不匹配 accept → 等超时，等于没收到回复
            return ""

        m.send_wait = fake
        m.fight = lambda max_hits=12: "won"
        return m, calls

    def test_rejected_entry_still_challenges(self):
        m, calls = self._m({"进入传送阵": "❌ 此处没有启动的传送阵",
                            "挑战镇魂": "镇魂之战开始，你造成 1000 点伤害"})
        m._hall(self.LOC)
        # 进阵被拒仍照样挑战镇魂（用户规则：不会错过）
        self.assertEqual(calls, ["进入传送阵", "挑战镇魂#1"])
        self.assertEqual(m.realm_state()["targets_done"], [1])

    def test_challenge_silence_throttles_location(self):
        m, calls = self._m({"进入传送阵": "❌ 此处没有启动的传送阵"})
        m._hall(self.LOC)  # 挑战镇魂没收到回复 → 记地点节流
        self.assertEqual(calls, ["进入传送阵", "挑战镇魂#1"])
        self.assertEqual(m.realm_state()["hall_missing_loc"], 5)
        calls.clear()
        m._hall(self.LOC)  # 状态页常驻提示再次触发
        self.assertEqual(calls, [])  # 同地点不再反复白发

    def test_outside_challenge_no_reply_not_marked_done(self):
        m, calls = self._m({"进入传送阵": "❌ 此处没有启动的传送阵",
                            "挑战镇魂": "该镇魂无法挑战"})
        m._hall(self.LOC)  # 回复不匹配战斗 accept → 无回复
        self.assertNotIn("targets_done", m.realm_state())  # 不误标已打
        self.assertEqual(m.realm_state()["hall_missing_loc"], 5)

    def test_new_location_retries(self):
        m, calls = self._m({"进入传送阵": "❌ 此处没有启动的传送阵"})
        m._hall(self.LOC)
        calls.clear()
        other = "界域:太古神界地点:【青龙台】(06)发现超远距传送阵，【进入传送阵】"
        m._hall(other)
        self.assertIn("进入传送阵", calls)  # 换地点重新尝试


class TestSubmitTaskGate(unittest.TestCase):
    """2026-11-29 用户：多个任务先后完成都要提交，不能提交一次就永久闭闸。"""

    def _m(self, reply):
        m = _mk_mission2()
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            # 模拟真实 send_wait：回复不匹配 accept 时等超时，返回空串
            if accept is None or accept(N(reply)):
                return N(reply)
            return ""

        m.send_wait = fake
        return m, calls

    def test_submit_success_keeps_gate_open(self):
        m, calls = self._m("任务完成，获得奖励金币×100000")
        m._deliver_status(N("任务已完成"))
        self.assertIn("提交任务", calls)
        # 提交成功后闸保持打开：下一个完成的任务也要交（旧实现一次就闭死）
        self.assertFalse(m.realm_state().get("no_pending_task"))
        calls.clear()
        m._deliver_status(N("任务已完成"))
        self.assertIn("提交任务", calls)

    def test_nothing_to_submit_closes_gate(self):
        m, calls = self._m("没有可提交的任务")
        m._deliver_status(N("任务已完成"))
        self.assertIn("提交任务", calls)
        self.assertTrue(m.realm_state().get("no_pending_task"))
        # 常驻历史行不再重复提交
        calls.clear()
        m._deliver_status(N("任务已完成"))
        self.assertNotIn("提交任务", calls)

    def test_status_reply_nothing_to_submit_not_unrecognized(self):
        """2026-12-04 实机：状态页直接回「没有可提交」时不能落到未识别空等 20 秒。"""
        m = _mk_mission2()
        logs = []
        m.log = lambda msg, level="info": logs.append(msg)
        blob = "x没有可提交的秘境任务。发送【接受任务】接取,或【放弃任务】"
        m.send_wait = lambda text, timeout=15, accept=None, **kw: blob
        m._step()
        self.assertTrue(m.realm_state().get("no_pending_task"))
        self.assertFalse(any("状态回复未识别" in s for s in logs))

    def test_unreadable_reply_closes_gate(self):
        m, _ = self._m("")
        m._deliver_status(N("任务已完成"))
        self.assertTrue(m.realm_state().get("no_pending_task"))

    # 2026-11-29 用户截图：秘境试炼完成文案不带「任务已完成」，单独识别
    TRIAL_STATUS = ("道界秘境\n地点：【七星台】（08）\n本地探索：3/3\n"
                    "【天罡残魂】通过秘境试炼（1/1）\n"
                    "试炼已过，发送【提交任务】交差，不可再挑战\n"
                    "完成后【提交任务】，或【放弃任务】")

    def test_trial_done_submits_even_when_gate_closed(self):
        m, calls = self._m("任务完成，获得奖励金币×100000")
        m.realm_state()["no_pending_task"] = True  # 之前因常驻行闭着闸也不许漏
        m._deliver_status(N(self.TRIAL_STATUS))
        self.assertIn("提交任务", calls)
        self.assertFalse(m.realm_state()["no_pending_task"])  # 成功保持开闸

    def test_trial_done_cools_down_after_nothing_to_submit(self):
        m, calls = self._m("没有可提交的任务")
        m._deliver_status(N(self.TRIAL_STATUS))
        self.assertIn("提交任务", calls)
        self.assertTrue(m.realm_state()["no_pending_task"])
        calls.clear()
        m._deliver_status(N(self.TRIAL_STATUS))  # 状态残留同一条
        self.assertNotIn("提交任务", calls)      # 冷却期内不再反复白发

    # 2026-11-29 用户截图：迟到的秘境状态页被当成提交成功 → 每 30 秒重复提交
    STALE_STATUS = ("道界秘境\n地点：【阴阳谷】（04）\n本地探索：0/3\n"
                    "坐骑速度：428\n【天罡残魂】任务已完成\n"
                    "【前往#编号】【探索地点】【秘境地图】【离开秘境】")

    def test_stale_status_reply_not_taken_as_success(self):
        m, calls = self._m(self.STALE_STATUS)
        m._deliver_status(N("任务已完成"))
        self.assertEqual(calls, ["提交任务"])  # 发过一次
        # 状态页样貌的回复不算提交成功 → 闭闸，不再每轮重复提交
        self.assertTrue(m.realm_state()["no_pending_task"])
        calls.clear()
        m._deliver_status(N("任务已完成"))
        self.assertNotIn("提交任务", calls)

    # 2026-12-04 用户截图：采集完成「采集阴阳阵砂×10（10/10）所需已采齐」，
    # 之前因「没有可提交」闭闸时也要强制开闸提交，不能漏交。
    GATHER_STATUS = ("九尾妖界秘境\n地点：【灵狐坡】（08）\n本地探索：0/3\n"
                     "【青云道人】采集阴阳阵砂×10（10/10）\n"
                     "所需已采齐，发送【提交任务】\n"
                     "完成后【提交任务】，或【放弃任务】")

    def test_gather_done_submits_even_when_gate_closed(self):
        m, calls = self._m("任务完成，获得奖励金币×100000")
        m.realm_state()["no_pending_task"] = True  # 之前闭着闸也不许漏
        m._deliver_status(N(self.GATHER_STATUS))
        self.assertIn("提交任务", calls)
        self.assertFalse(m.realm_state()["no_pending_task"])  # 成功保持开闸

    def test_gather_done_cools_down_same_task(self):
        m, calls = self._m("没有可提交的任务")
        m._deliver_status(N(self.GATHER_STATUS))
        self.assertIn("提交任务", calls)
        self.assertTrue(m.realm_state()["no_pending_task"])
        calls.clear()
        m._deliver_status(N(self.GATHER_STATUS))  # 同一任务残留
        self.assertNotIn("提交任务", calls)       # 10 分钟内不再反复白发


class TestHallChallengeAll(unittest.TestCase):
    """2026-11-22 23:43 用户：进阵必打镇魂，zhenhun_all 模式按 targets=[1,3,6] 循环，忽略 done，永不放弃。"""

    def _m(self, idx=0):
        m = _mk_mission2()
        m.zhenhun_all = True
        m.targets = [1, 3, 6]
        m.realm_state()["zhenhun_cursor"] = idx
        return m

    def _hall_once(self, m, reply="你遭遇了【镇魂】"):
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            return N("你进入传送阵") if text == "进入传送阵" else N(reply)

        m.send_wait = fake
        m.fight = lambda max_hits=12: "won"
        m._hall()
        return calls

    def test_first_hall_picks_one(self):
        m = self._m()
        calls = self._hall_once(m, "你进入传送阵，请选择要挑战的镇魂BOSS")
        self.assertIn("挑战镇魂#1", calls)
        self.assertNotIn("放弃传送阵", calls)
        self.assertEqual(m.realm_state()["zhenhun_cursor"], 1)  # 下一个索引

    def test_ignores_done_and_challenges_repeat(self):
        # 关键回归：神界 1/3/6 都打过（targets_done 满），旧逻辑会放弃；全打模式必须继续
        m = self._m()
        m.realm_state()["targets_done"] = [10, 3, 4, 1, 6]
        calls = self._hall_once(m)
        self.assertIn("挑战镇魂#1", calls)
        self.assertNotIn("放弃传送阵", calls)

    def test_cursor_cycles_1_3_6_and_back(self):
        m = self._m(idx=0)
        self.assertIn("挑战镇魂#1", self._hall_once(m))
        self.assertEqual(m.realm_state()["zhenhun_cursor"], 1)
        # 第二次进阵 → 3
        self.assertIn("挑战镇魂#3", self._hall_once(m))
        self.assertEqual(m.realm_state()["zhenhun_cursor"], 2)
        # 第三次 → 6
        self.assertIn("挑战镇魂#6", self._hall_once(m))
        self.assertEqual(m.realm_state()["zhenhun_cursor"], 0)
        # 第四次 → 回到 1
        self.assertIn("挑战镇魂#1", self._hall_once(m))

    def test_never_challenges_non_target(self):
        # 1/3/6 之外（2/4/5...）绝不打
        m = self._m(idx=0)
        all_calls = []
        for _ in range(9):
            all_calls += self._hall_once(m)
        challenged = {c for c in all_calls if c.startswith("挑战镇魂#")}
        self.assertEqual(challenged, {"挑战镇魂#1", "挑战镇魂#3", "挑战镇魂#6"})

    def test_refused_still_advances_cursor(self):
        # 拒绝挑战时游标照样推进到下一个，不卡在原地
        m = self._m()
        calls = self._hall_once(m, "该镇魂无法挑战")
        self.assertIn("挑战镇魂#1", calls)
        self.assertEqual(m.realm_state()["zhenhun_cursor"], 1)


class TestHallChallenge(unittest.TestCase):
    """进传送阵挑战镇魂：默认旧规则补打 2~10；targets_only=true 只打点名目标（2026-11-22：1、3）。"""

    def _m(self):
        m = _mk_mission2()
        m.targets = [1, 9, 10, 5, 7, 8]
        m.realm_state()["targets_done"] = [1, 9]
        return m

    def test_picks_first_undone_target(self):
        m = self._m()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or N(
            "你进入传送阵，请选择要挑战的镇魂BOSS")
        m.fight = lambda max_hits=12: "won"
        m._hall()
        self.assertIn("挑战镇魂#10", calls)
        self.assertIn(10, m.realm_state()["targets_done"])
        self.assertFalse(m._finished)

    def test_challenges_even_without_menu_text(self):
        # 用户报过：回复里没有「请选择镇魂」就跳过、回头探索，浪费打阵灵机会
        m = self._m()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or N(
            "你已进入传送阵【镇魂殿】")
        m.fight = lambda max_hits=12: "won"
        m._hall()
        self.assertIn("挑战镇魂#10", calls)

    def test_entry_refused_still_challenges(self):
        # 2026-11-29 用户：进阵被拒也照样挑战镇魂（不错过）；
        # 但未确认进阵时的被拒不标记已打，且该地点进入节流
        m = self._m()
        m._loc = ("青丘", 6)
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or N(
            "无法进入传送阵")
        m.fight = lambda max_hits=12: "won"
        m._hall()
        self.assertEqual(calls, ["进入传送阵", "挑战镇魂#10"])
        self.assertNotIn(10, m.realm_state()["targets_done"])
        self.assertEqual(m.realm_state()["hall_missing_loc"], 6)

    def test_priority_done_then_remaining_numbers(self):
        # 用户 2026-11-20：6 个优先目标打完后不许放弃传送阵，继续打 2/3/4/6
        m = self._m()
        m.realm_state()["targets_done"] = [1, 9, 10, 5, 7, 8]
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            if text == "进入传送阵":
                return N("你进入传送阵，请选择要挑战的镇魂BOSS")
            return N("你遭遇了【镇魂】")

        m.send_wait = fake
        m.fight = lambda max_hits=12: "won"
        m._hall()
        self.assertIn("挑战镇魂#2", calls)
        self.assertNotIn("放弃传送阵", calls)
        self.assertIn(2, m.realm_state()["targets_done"])

    def test_targets_only_abandons_after_listed_done(self):
        # 用户 2026-11-22：镇魂只打 1、3；两个都打完就放弃传送阵，不补打 2/4/...
        m = _mk_mission2()
        m.targets = [1, 3]
        m.targets_only = True
        m.realm_state()["targets_done"] = [1, 3]
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            return N("你进入传送阵，请选择要挑战的镇魂BOSS")

        m.send_wait = fake
        m.fight = lambda max_hits=12: "won"
        m._hall()
        self.assertIn("放弃传送阵", calls)
        self.assertFalse(any(c.startswith("挑战镇魂") for c in calls))

    def test_targets_only_still_challenges_listed(self):
        m = _mk_mission2()
        m.targets = [1, 3]
        m.targets_only = True
        m.realm_state()["targets_done"] = [1]
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or N(
            "你遭遇了【镇魂】")
        m.fight = lambda max_hits=12: "won"
        m._hall()
        self.assertIn("挑战镇魂#3", calls)

    def test_all_ten_done_abandons_hall(self):
        m = self._m()
        m.realm_state()["targets_done"] = list(range(1, 11))
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            return N("你进入传送阵，请选择要挑战的镇魂BOSS") if text == "进入传送阵" else ""

        m.send_wait = fake
        m._hall()
        self.assertIn("放弃传送阵", calls)
        self.assertFalse(any(c.startswith("挑战镇魂") for c in calls))

    def test_explicit_refused_skips_number(self):
        # 「无法/不可/失败」→ 跳过该编号换下一个，不再无限重试
        m = self._m()
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            if text == "进入传送阵":
                return N("你进入传送阵，请选择要挑战的镇魂BOSS")
            return N("该镇魂无法挑战")

        m.send_wait = fake
        m.fight = lambda max_hits=12: "won"
        m._hall()
        self.assertIn("挑战镇魂#10", calls)
        self.assertIn(10, m.realm_state()["targets_done"])
        self.assertFalse(m._finished)

    def test_last_priority_won_continues_not_finishes(self):
        # 打完 8 只是补完 6 个优先目标，任务继续探索，不再因镇魂自停
        m = self._m()
        m.realm_state()["targets_done"] = [1, 9, 10, 5, 7]
        m.send_wait = lambda text, timeout=15, accept=None, **kw: N("你遭遇了【镇魂】")
        m.fight = lambda max_hits=12: "won"
        m._hall()
        self.assertFalse(m._finished)
        self.assertIn(8, m.realm_state()["targets_done"])


class TestLegacyTargetsMigration(unittest.TestCase):
    def test_global_targets_done_moves_into_current_realm(self):
        import tempfile

        class Cfg:
            raw = {"mission": {"route": list(ROUTE), "realms": ["神界", "龙界"]}}
            state_dir = tempfile.mkdtemp()

        cfg = Cfg()
        state_path = os.path.join(cfg.state_dir, "mission.json")
        with open(state_path, "w", encoding="utf-8") as fh:
            fh.write('{"realm_index": 1, "targets_done": [1, 9, 10, 5, 7, 8], "realms": {}}')
        m = Mission(cfg)
        self.assertNotIn("targets_done", m.data)
        self.assertEqual(m.realm_state("龙界").get("targets_done"), [1, 9, 10, 5, 7, 8])
        self.assertEqual(m.realm_state("神界").get("targets_done"), None)


FRIEND_STATUS = N(
    "界域:神界·九天神域·雷霆天宫地点:【天罡台】(03)本地探索:1/3"
    "此行可能遇见【五行道人】遇见故人，【接受任务】【放弃任务】或继续探索"
    "【接受任务】【放弃任务】【前往#编号】【探索地点】【秘境地图】【离开秘境】"
)


GATHER_HINT_SAMPLE = N(
    "九尾妖界秘境"
    "界域：九尾妖界 · 万妖古域·青丘妖山"
    "地点：【妖神遗迹】（19） ★★★★☆"
    "本地探索：3/3"
    "坐骑速度：400"
    "【太白星君】采集天金砂×20（2/20）"
    "提示：前往【九尾湖】（02），抵达后【搜索资源】必得天金砂×18"
    "完成后【提交任务】，或【放弃任务】"
    "【提交任务】【放弃任务】【前往#编号】【探索地点】【秘境地图】【离开秘境】")


def _gather_status(loc_name="妖神遗迹", loc_no=19):
    return N("界域:神界·九天神域"
             "地点:【%s】(%d)本地探索:3/3" % (loc_name, loc_no) +
             "【太白星君】采集天金砂×20（2/20）"
             "提示：前往【九尾湖】（02），抵达后【搜索资源】必得天金砂×18"
             "【提交任务】【放弃任务】【前往#编号】【探索地点】【秘境地图】【离开秘境】")


class TestKillTaskChain(unittest.TestCase):
    """2026-12-02 用户：有数量的秘境任务要连续打到够数，四技能放完查冷却再继续。"""

    WIN_15 = N("⚔️ 秘境战斗胜利 你施展【狐影刺】，造成 11295 点伤害 "
               "【夺材恶兽】倒下了。任务进度：15/20 "
               "⚠️ 遭遇【守关凶物】 地点:【丹霞峰】 敌方气血：7974 你的秘境气血：55630")
    WIN_20 = N("⚔️ 秘境战斗胜利 你施展【狐影刺】，造成 11295 点伤害 "
               "【守关凶物】倒下了。任务进度：20/20")

    def _mk(self, replies, board=None):
        m = _mk_mission2()
        m._maybe_heal = lambda: None
        m._note_drops = lambda *a, **k: None
        boards = []
        m._skill_ready = lambda: boards.append(1) or dict(
            board if board is not None
            else {"a": True, "q": True, "w": True, "e": True})
        sent = []

        def fake(text, timeout=15, accept=None, **kw):
            sent.append(text)
            if text.startswith("秘境#"):
                return replies.pop(0) if replies else ""
            return ""

        m.send_wait = fake
        return m, sent, boards

    def test_parse_task_progress_any(self):
        self.assertEqual(mission_mod.parse_task_progress_any(self.WIN_15), (15, 20))
        self.assertEqual(mission_mod.parse_task_progress_any(self.WIN_20), (20, 20))
        self.assertIsNone(mission_mod.parse_task_progress_any(N("地点:【丹霞峰】 本地探索:3/3")))

    def test_chain_until_quota_without_leaving_fight(self):
        # 2026-12-04 用户：只有 ≤5 只的击杀任务才连战，>5 直接逃跑
        m, sent, boards = self._mk([self.WIN_15.replace("15/20", "2/5"),
                                    self.WIN_15.replace("15/20", "5/5")])
        out = m.fight()
        self.assertEqual(out, "won")
        skills = [s for s in sent if s.startswith("秘境#")]
        self.assertEqual(len(skills), 2)          # 2/5 后立刻打下一只，没有退出
        self.assertEqual(len(boards), 2)          # 开局一次 + 连下一只前刷新冷却

    def test_over_five_flees_instead_of_chaining(self):
        m, sent, _ = self._mk([self.WIN_15])
        self.assertEqual(m.fight(), "fled")
        self.assertIn("秘境逃跑", sent)

    def test_all_ready_skills_follow_aqwe_order(self):
        m, sent, boards = self._mk(["秘境战斗未结束"] * 4)
        m.fight(max_hits=4)
        skills = [s for s in sent if s.startswith("秘境#")]
        self.assertEqual(skills, ["秘境#a", "秘境#q", "秘境#w", "秘境#e"])

    def test_empty_skill_board_still_tries_four_skills(self):
        # 2026-12-04 用户：技能面板读不出时不能只发 a，q/w/e 也要能出手
        m, sent, boards = self._mk(["秘境战斗未结束"] * 4, board={})
        m.fight(max_hits=4)
        skills = [s for s in sent if s.startswith("秘境#")]
        self.assertEqual(skills, ["秘境#a", "秘境#q", "秘境#w", "秘境#e"])

    def test_requery_skill_board_after_four_uses(self):
        m, sent, boards = self._mk(["秘境战斗未结束"] * 6, board={"a": True})
        m.fight(max_hits=6)
        self.assertEqual(len(boards), 2)          # 打完 4 个技能后重查一次冷却
        self.assertEqual(len([s for s in sent if s.startswith("秘境#")]), 6)


class TestBattleOngoing(unittest.TestCase):
    """2026-12-02 用户：状态页「战斗进行中」却一直发秘境、不发技能。"""

    def test_status_battle_clears_skill_quiet_and_fights(self):
        m = _mk_mission2()
        m.data["fight_quiet_until"] = time.time() + 120
        m._save()
        calls = []
        m.fight = lambda: calls.append("fight") or "won"
        blob = N("界域:神界·九天神域 地点:【雷神台】(07) ★★☆☆☆"
                 "本地探索:3/3 战斗进行中，【秘境#a/q/w/e】"
                 "【前往#编号】【探索地点】【秘境地图】【离开秘境】")
        m._deliver_status(blob)
        self.assertEqual(calls, ["fight"])
        self.assertLess(float(m.data.get("fight_quiet_until") or 0), time.time())

    def test_battle_unfinished_reply_is_status_and_keeps_fighting(self):
        # 2026-12-02 用户：「❌ 秘境战斗未结束。发送【秘境#a/q/w/e】出手」= 继续发技能
        blob = N("❌ 秘境战斗未结束。发送【秘境#a/q/w/e】出手，或【秘境逃跑】")
        self.assertTrue(mission_mod._accept_status(blob))
        m = _mk_mission2()
        m.data["fight_quiet_until"] = time.time() + 120
        m._save()
        calls = []
        m.fight = lambda: calls.append("fight") or "ongoing"
        m._deliver_status(blob)
        self.assertEqual(calls, ["fight"])
        self.assertLess(float(m.data.get("fight_quiet_until") or 0), time.time())

    def test_no_battle_keeps_quiet(self):
        m = _mk_mission2()
        until = time.time() + 120
        m.data["fight_quiet_until"] = until
        m._save()
        m.fight = lambda: self.fail("不该进战斗")
        m._deliver_status(N("界域:神界 状态回复未识别"))
        self.assertGreaterEqual(float(m.data.get("fight_quiet_until") or 0), until)


class TestGatherTaskHint(unittest.TestCase):
    """2026-12-02 用户：卡在【太白星君】采集天金砂 2/20，提示的目的地没人跟。"""

    def test_parse_hint(self):
        self.assertEqual(mission_mod.parse_task_travel_hint(GATHER_HINT_SAMPLE),
                         {"place": "九尾湖", "no": 2})
        self.assertIsNone(mission_mod.parse_task_travel_hint(
            N("地点:【妖神遗迹】(19)本地探索:3/3")))

    def test_step_gather_hint_does_not_drive_travel(self):
        # 2026-12-05 用户：采集提示不能抢跑赶路。未抵达目的地时交还主流程，
        # 由攻略路线带着走（19 的下一站 20 由 _move 决定），不能直发目标 02。
        m = _mk_mission2()
        m._loc = ("妖神遗迹", 19)
        calls = []
        m._move = lambda: calls.append("MOVE")
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or _gather_status()
        m._step()
        self.assertIn("MOVE", calls)
        self.assertFalse(any(c.startswith("前往#") for c in calls))

    def test_hint_unexplored_location_still_explores(self):
        # 2026-12-05 实测事故：青丘山 2/3 时接了采集任务，之后每轮都在赶路，
        # 剩余 1 次探索永远补不上。现在提示未抵达时必须照常探索当前点。
        m = _mk_mission2()
        m._loc = ("青丘山", 1)
        calls = []
        m._explore = lambda: calls.append("EXPLORE")
        m._move = lambda: calls.append("MOVE")
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or N(
            "界域:九尾妖界 地点:【青丘山】(01)本地探索:2/3"
            "【太白星君】采集天金砂×20（2/20）"
            "提示：前往【九尾湖】（02），抵达后【搜索资源】"
            "【提交任务】【放弃任务】【前往#编号】【探索地点】【秘境地图】【离开秘境】")
        m._step()
        self.assertIn("EXPLORE", calls)
        self.assertNotIn("MOVE", calls)
        self.assertFalse(any(c.startswith("前往#") for c in calls))

    def test_route_end_falls_back_to_main_flow_not_gather_target(self):
        m = _mk_mission2()
        m._loc = ("路线终点", 4)
        calls = []
        m._move = lambda: calls.append("MOVE")
        m.send_wait = lambda text, timeout=15, accept=None, **kw: (
            calls.append(text) or _gather_status("路线终点", 4))
        m._step()
        self.assertIn("MOVE", calls)
        self.assertFalse(any(c.startswith("前往#") for c in calls))

    def test_no_route_hop_never_falls_back_to_direct_target(self):
        # 2026-12-05 实测：月影谷04→千妖集09 无可用路线时必须交还主流程，
        # 不能把 hop=None 回退成直发目标 09。
        m = _mk_mission2()
        m._route_degraded = True
        m._loc = ("月影谷", 4)
        calls = []
        m.send_wait = lambda text, **kw: calls.append(text) or ""
        blob = N("界域:神界·九天神域 地点:【月影谷】(04)本地探索:3/3 "
                 "【太白星君】采集阴阳阵砂×20（2/20） "
                 "提示：前往【千妖集】（09），抵达后【搜索资源】 "
                 "【提交任务】【放弃任务】【前往#编号】【探索地点】【秘境地图】【离开秘境】")
        self.assertFalse(m._gather_task_step(blob))
        self.assertEqual(calls, [])

    def test_hint_not_spammed_within_45s(self):
        # 已在采集目的地时「搜索资源」45 秒内只发一次，提示常驻不刷屏。
        m = _mk_mission2()
        m._loc = ("九尾湖", 2)
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or _gather_status("九尾湖", 2)
        m._step()
        m._step()
        self.assertEqual(len([c for c in calls if c == "搜索资源"]), 1)

    def test_step_searches_when_already_at_hint_place(self):
        m = _mk_mission2()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: (
            calls.append(text) or _gather_status("九尾湖", 2))
        m._step()
        self.assertIn("搜索资源", calls)
        self.assertNotIn("前往#02", calls)

    def test_no_hint_falls_back_to_route(self):
        m = _mk_mission2()
        m._loc = ("妖神遗迹", 19)
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: (
            calls.append(text) or N("界域:神界地点:【妖神遗迹】(19)本地探索:3/3"))
        m._move = lambda: calls.append("MOVE")
        m._step()
        self.assertIn("MOVE", calls)


class TestFriendEncounter(unittest.TestCase):
    """「遇见故人」事件必须接受任务，不许跳过（用户 2026-11-20）。"""

    def test_step_accepts_friend_task(self):
        m = _mk_mission2()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or FRIEND_STATUS
        m._step()
        self.assertIn("接受任务", calls)
        self.assertFalse(m.realm_state().get("no_pending_task", True))

    def test_step_dedup_same_state(self):
        m = _mk_mission2()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or FRIEND_STATUS
        m._step()
        m._step()
        self.assertEqual(calls.count("接受任务"), 1)

    def test_step_menu_alone_not_accepted(self):
        # 状态页脚常驻「接受任务」菜单，没有「遇见故人」不许发接受任务
        m = _mk_mission2()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or N(
            "界域:神界地点:【天罡台】(03)本地探索:1/3"
            "【接受任务】【放弃任务】【前往#编号】【探索地点】【秘境地图】【离开秘境】")
        m._explore = lambda: None
        m._move = lambda: None
        m._step()
        self.assertNotIn("接受任务", calls)

    def test_explore_accepts_friend_task(self):
        m = _mk_mission2()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or FRIEND_STATUS
        m._explore()
        self.assertIn("接受任务", calls)


class TestMaybeHeal(unittest.TestCase):
    """战斗开局查「状态」血量，低于阈值先「回血」（用户 2026-11-20）。"""

    def test_heals_when_low(self):
        m = _mk_mission2()
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            return "生命:40000/100000" if text == "状态" else "回血成功"

        m.send_wait = fake
        m._maybe_heal()
        self.assertEqual(calls, ["状态", "回血"])
        self.assertGreater(m.data["heal_cast"], time.time())

    def test_skips_when_healthy(self):
        m = _mk_mission2()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or "生命:90000/100000"
        m._maybe_heal()
        self.assertEqual(calls, ["状态"])
        self.assertNotIn("heal_cast", m.data)

    def test_skips_when_unreadable(self):
        m = _mk_mission2()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or "状态回复 今日进攻:5/24"
        m._maybe_heal()
        self.assertEqual(calls, ["状态"])
        self.assertNotIn("heal_cast", m.data)

    def test_heal_cooldown_follows_reply_clock(self):
        # 2026-11-27：回血回执带「技能冷却：07:29:00」→ 按墙钟记冷却，不用本地 600s
        m = _mk_mission2()
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            if text == "状态":
                return "生命:1000/100000"
            return "✅ 回血成功162770/162770 技能冷却：07:29:00"

        m.send_wait = fake
        m._maybe_heal()
        lt = time.localtime(m.data["heal_cast"])
        self.assertEqual((lt.tm_hour, lt.tm_min, lt.tm_sec), (7, 29, 0))
        self.assertEqual(calls, ["状态", "回血"])

    def test_cooling_skips_query(self):
        m = _mk_mission2()
        m.data["heal_cast"] = time.time() + 600
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text)
        m._maybe_heal()
        self.assertEqual(calls, [])


DEATH_BLOB = N(
    "@龙霸天 ❌ 挑战失败 你施展【金刚怒目】，造成 22279 点伤害 "
    "【玄冥神兽】反击 58110 点 敌方剩余：39400 你的秘境气血：0 "
    "你被传送回【迷雾森林】"
)


class TestFightDeath(unittest.TestCase):
    """2026-11-27 用户截图：战败气血 0 被传送回后，旧逻辑还连发十几条「秘境#a」。"""

    def _mk(self):
        m = _mk_mission2()
        m.stop_flag = mock.Mock()
        m.stop_flag.is_set.return_value = False   # 未点停止，否则 fight 第一行就退出
        return m

    def test_death_reply_stops_immediately(self):
        m = self._mk()
        sent = []
        dead = [False]

        def fake(text, timeout=15, accept=None, **kw):
            sent.append(text)
            if text == "状态":
                return "生命:0/162770" if dead[0] else "生命:162770/162770"
            if text == "回血":
                return "✅ 回血成功162770/162770"
            if text == "技能":
                return "神威斩 可用"
            if text.startswith("秘境#"):
                dead[0] = True
                return DEATH_BLOB
            return ""

        m.send_wait = fake
        self.assertEqual(m.fight(), "died")
        self.assertEqual(sent.count("秘境#a"), 1)          # 只发一条就停手
        self.assertEqual(sent[-2:], ["状态", "回血"])      # 战败当场确认并回血
        self.assertTrue(m.data.get("dead"))
        self.assertTrue(any("战败" in l for l in m.logs))

    def test_dead_flag_heals_before_status_actions(self):
        # 战败传送后状态页不再是战斗：仍必须先回血，不能转去探索/赶路。
        m = self._mk()
        m.data["dead"] = True
        m._hp_now = mock.Mock(return_value=(0, 162770))
        m._maybe_heal = mock.Mock()
        m._explore = mock.Mock()
        m._deliver_status("界域:神界地点:【迷雾森林】(01)本地探索:0/3")
        m._maybe_heal.assert_called_once_with()
        m._explore.assert_not_called()
        m.stop_flag.wait.assert_called_with(90)

    def test_low_half_battle_reply_heals_before_next_skill(self):
        m = self._mk()
        sent = []
        hits = [0]
        low = [False]

        def fake(text, timeout=15, accept=None, **kw):
            sent.append(text)
            if text == "状态":
                return "生命:50000/162770" if low[0] else "生命:162770/162770"
            if text == "回血":
                low[0] = False
                return "✅ 回血成功162770/162770"
            if text == "技能":
                return "神威斩 可用"
            if text.startswith("秘境#"):
                hits[0] += 1
                if hits[0] == 1:
                    low[0] = True
                    return "你施展【金刚怒目】，造成 22279 点伤害 敌方剩余：39400 你的秘境气血：50000"
                return "你施展【金刚怒目】，造成 99999 点伤害 战斗胜利"
            return ""

        m.send_wait = fake
        self.assertEqual(m.fight(), "won")
        first_hit = sent.index("秘境#a")
        self.assertEqual(sent[first_hit + 1:first_hit + 3], ["回血", "秘境#q"])
        self.assertEqual(hits[0], 2)

    def test_dead_flag_blocks_skills_until_healed(self):
        m = self._mk()
        m.data["dead"] = True
        sent = []

        def fake(text, timeout=15, accept=None, **kw):
            sent.append(text)
            if text == "状态":
                return "生命:0/162770"
            if text == "回血":
                return "✅ 回血成功162770/162770 技能冷却：07:29:00"
            return ""

        m.send_wait = fake
        self.assertEqual(m.fight(), "died")
        self.assertFalse([t for t in sent if t.startswith("秘境#")])   # 一条技能都不发
        self.assertIn("回血", sent)
        m.stop_flag.wait.assert_called()                    # 可中断等待，别每轮发状态

    def test_recovers_and_fights_after_heal(self):
        m = self._mk()
        m.data["dead"] = True
        sent = []

        def fake(text, timeout=15, accept=None, **kw):
            sent.append(text)
            if text == "状态":
                return "生命:162770/162770"
            if text == "技能":
                return "神威斩 可用"
            if text.startswith("秘境#"):
                return "你施展【神威斩】，造成 99999 点伤害 战斗胜利"
            return ""

        m.send_wait = fake
        self.assertEqual(m.fight(), "won")
        self.assertNotIn("dead", m.data)
        self.assertIn("秘境#a", sent)

    def test_no_reply_three_times_quiet_period(self):
        # 三条都没回复 → 记 2 分钟静默，避免主循环每轮重新连发三条
        m = self._mk()
        sent = []

        def fake(text, timeout=15, accept=None, **kw):
            sent.append(text)
            if text == "状态":
                return "生命:162770/162770"
            return ""

        m.send_wait = fake
        self.assertIsNone(m.fight())
        self.assertEqual(len([t for t in sent if t.startswith("秘境#")]), 3)
        self.assertGreater(m.data.get("fight_quiet_until", 0), time.time())
        sent.clear()
        self.assertIsNone(m.fight())                        # 静默期内直接返回
        self.assertEqual(sent, [])


NOT_IN_REALM_BLOB = N(
    "@sky 你当前不在秘境中。金币商店购买【秘境通行令】（1000万），"
    "骑乘坐骑后发送【进入秘境#佛界】可选：佛界/神界/道界/巫界/九尾妖界/太古龙界"
    "每次进入消耗 1 张通行令，境内无时限。"
)


class TestEnterRealm(unittest.TestCase):
    """「不在秘境中」自动买通行令重进（用户 2026-11-20：买令继续 + 六界轮换）。"""

    def test_accept_status_includes_not_in_realm(self):
        from wxmacro.mission import _accept_status
        self.assertTrue(_accept_status(NOT_IN_REALM_BLOB))

    def test_step_not_in_realm_enters(self):
        m = _mk_mission2()
        m.send_wait = lambda text, timeout=15, accept=None, **kw: NOT_IN_REALM_BLOB
        entered = []
        m._enter_realm = lambda: entered.append(1)
        m._step()
        self.assertEqual(entered, [1])

    def test_buys_pass_then_enters_full_name(self):
        m = _mk_mission2()
        m.enter_names = {"龙界": "太古龙界", "妖界": "九尾妖界"}
        m.data["realm_index"] = 1  # 龙界 → 进入名「太古龙界」
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            if text == m.buy_pass_command:
                return "购买成功，获得秘境通行令×1"
            return "界域:太古龙界地点:【青龙台】(06)本地探索:0/3"

        m.send_wait = fake
        m._enter_realm()
        self.assertEqual(calls[0], "金币购买#33")
        self.assertEqual(calls[1], "进入秘境#太古龙界")
        self.assertEqual(m.data["pass_bought"]["count"], 1)
        rs = m.data["realms"]["龙界"]
        self.assertEqual(rs["counts"], {})
        self.assertFalse(rs["seeded"])

    def test_buy_unreadable_stops_no_retry(self):
        m = _mk_mission2()
        m.no_halt_recovery = False  # 回退模式：验证旧「异常停机」行为
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or ""
        m._enter_realm()
        self.assertEqual(calls, ["金币购买#33"])  # 读不到绝不重试
        self.assertIn("读不到", m._error or "")

    def test_buy_insufficient_stops(self):
        m = _mk_mission2()
        m.no_halt_recovery = False  # 回退模式：验证旧「异常停机」行为
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or "金币不足，无法购买"
        m._enter_realm()
        self.assertEqual(calls, ["金币购买#33"])
        self.assertIn("失败", m._error or "")

    def test_daily_max_stops_buying(self):
        m = _mk_mission2()
        m.no_halt_recovery = False  # 回退模式：验证旧「异常停机」行为
        m.pass_daily_max = 3  # 回退模式：显式恢复日上限（默认 0=不限）
        m.data["pass_bought"] = {"day": time.strftime("%Y-%m-%d"), "count": 3}
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text)
        m._enter_realm()
        self.assertEqual(calls, [])
        self.assertIn("上限", m._error or "")

    def test_mount_prompt_rides_then_enters(self):
        m = _mk_mission2()
        calls = []
        seq = ["购买成功", "请先骑乘坐骑再进入秘境", "界域:神界地点:【天门】(01)本地探索:0/3"]

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            return seq.pop(0) if seq else ""

        m.send_wait = fake
        m._enter_realm()
        self.assertEqual(calls, ["金币购买#33", "进入秘境#神界", "骑乘#1", "进入秘境#神界"])

    def test_enter_failure_stops(self):
        m = _mk_mission2()
        m.no_halt_recovery = False  # 回退模式：验证旧「异常停机」行为
        calls = []
        seq = ["购买成功", ""]

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            return seq.pop(0) if seq else ""

        m.send_wait = fake
        m._enter_realm()
        self.assertIn("失败", m._error or "")

    def test_enter_pass_short_buys_then_enters(self):
        # 用户 2026-11-22：进入回复说缺通行令 → 补买 1 张再进，不是直接停机
        m = _mk_mission2()
        calls = []
        seq = ["购买成功", "通行令不足，无法进入", "购买成功获得:秘境通行令x1(背包#102)",
               "界域:神界地点:【天门】(01)本地探索:0/3"]

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            return seq.pop(0) if seq else ""

        m.send_wait = fake
        m._enter_realm()
        self.assertEqual(calls, ["金币购买#33", "进入秘境#神界",
                                 "金币购买#33", "进入秘境#神界"])
        self.assertEqual(m.data["pass_bought"]["count"], 2)
        self.assertTrue(m.realm_state("神界") is not None)
        self.assertIn("神界", m.today_realms()["entered"])
        self.assertIsNone(m._error)

    def test_enter_pass_short_on_already_entered_does_not_buy(self):
        # 「今日已进过」这类拒绝买令也没用，绝不能白扣金币
        m = _mk_mission2()
        calls = []
        seq = ["购买成功", "该界今日已进过，不可再进"]

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            return seq.pop(0) if seq else ""

        m.send_wait = fake
        m._enter_realm()
        self.assertEqual(calls, ["金币购买#33", "进入秘境#神界"])
        self.assertEqual(m.data["pass_bought"]["count"], 1)
        self.assertIn("神界", m.today_realms()["blocked"])


class TestPassReplyFromIncidentLog(unittest.TestCase):
    """2026-11-22 佛界事故日志（mission.log 3019/3030/3032）里的真实回复格式。"""

    REAL_BAG = "@sky需要【秘境通行令】(金币商店1000万)"
    REAL_ENTER = "@skyx需要【秘境通行令】(金币商店1000万)"

    def _leave_fixture(self, bag_reply, enter_ok_after_bag=False):
        m = _mk_mission_with_bag()
        m._mark_entered("神界")
        calls = []
        bought = [False]

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            if text == "离开秘境":
                return ""
            if text == "背包#秘境":
                return bag_reply
            if text == "金币购买#33":
                bought[0] = True
                return "购买成功获得:秘境通行令x1(背包#102)"
            if text.startswith("进入秘境#"):
                return OK_STATUS if (bought[0] or "背包#秘境" in calls
                                     and enter_ok_after_bag) else self.REAL_ENTER
            if text.startswith("今日秘境"):
                return _today_blob([(i, 0) for i in range(1, 21)])
            return OK_STATUS

        m.send_wait = fake
        return m, calls

    def test_bag_price_is_not_pass_count(self):
        from wxmacro.mission import parse_bag_pass

        self.assertEqual(parse_bag_pass(self.REAL_BAG), 0)
        self.assertEqual(parse_bag_pass(NOT_IN_REALM_BLOB), 0)

    def test_real_enter_reply_counts_as_pass_short(self):
        from wxmacro.mission import is_pass_short

        self.assertTrue(is_pass_short(self.REAL_ENTER))
        self.assertTrue(is_pass_short(NOT_IN_REALM_BLOB))
        self.assertTrue(is_pass_short("通行令不足，无法进入"))

    def test_buy_receipt_and_already_entered_are_not_pass_short(self):
        from wxmacro.mission import is_pass_short

        self.assertFalse(is_pass_short("购买成功获得:秘境通行令x1(背包#102)消耗:10,000,000"))
        self.assertFalse(is_pass_short("@skyx今日已探索或扫荡过【佛界】,每界每天仅可手动进入一次"))

    def test_bag_empty_keyword_reply_counts_as_zero(self):
        """2026-12-13 用户：背包回「没有名称含「秘境」的物品」要按 0 张去买令。"""
        from wxmacro.mission import parse_bag_pass

        self.assertEqual(parse_bag_pass("背包中没有名称含「秘境」的物品"), 0)
        self.assertEqual(parse_bag_pass("@sky背包中没有名称含「秘境」的物品，可通过金币商店购买"), 0)

    def test_empty_bag_reply_buys_pass_once(self):
        m, calls = self._leave_fixture("背包中没有名称含「秘境」的物品")
        m._leave_realm()
        self.assertEqual(calls.count("金币购买#33"), 1)
        self.assertEqual(m.data["pass_bought"]["count"], 1)
        self.assertIsNone(m._error)

    def test_leave_realm_no_pass_buys_exactly_once(self):
        m, calls = self._leave_fixture(self.REAL_BAG)
        m._leave_realm()
        self.assertEqual(calls.count("背包#秘境"), 1)
        self.assertEqual(calls.count("金币购买#33"), 1)
        self.assertEqual(m.data["pass_bought"]["count"], 1)
        self.assertIsNone(m._error)
        self.assertIn("龙界", m.today_realms()["entered"])

    def test_leave_realm_stale_short_reply_does_not_buy(self):
        bag = "@sky========[102]秘境通行令(1)========背包已使用93/210"
        m, calls = self._leave_fixture(bag, enter_ok_after_bag=True)
        m._leave_realm()
        self.assertNotIn("金币购买#33", calls)
        self.assertEqual((m.data.get("pass_bought") or {}).get("count", 0), 0)
        self.assertIsNone(m._error)
        self.assertIn("龙界", m.today_realms()["entered"])


def _mk_mission_with_bag():
    """启用「买前查背包」的 Mission（用户 2026-11-21 规则）。"""
    import tempfile

    class Cfg:
        raw = {"mission": {
            "route": list(ROUTE),
            "bag_check_command": "背包#秘境",
            "buy_pass_command": "金币购买#33",
            "pass_daily_max": 3,
        }}
        state_dir = tempfile.mkdtemp()

        def region(self, key):
            return (0, 0, 1, 1)

    m = Mission(Cfg())
    m._sleep = lambda secs: None
    return m


WEST_ROAD_REPLY = (
    "@sky=====个人西行履历=====已闯劫难层数:81/81—三个人排名:230/335x"
    "剩余可用斗法次数:5次 下次闯劫难:现在 当前妖魔关卡:已通关"
)
OK_STATUS = "界域:神界地点:【天门】(01)本地探索:0/3"


class TestParseBagPass(unittest.TestCase):
    def test_counts(self):
        from wxmacro.mission import parse_bag_pass

        self.assertEqual(parse_bag_pass("@sky【背包】96【秘境通行令】x1"), 1)
        self.assertEqual(parse_bag_pass("背包 秘境通行令×2"), 2)
        self.assertEqual(parse_bag_pass("背包#96 秘境通行令(背包#102)"), 1)  # 数量读不出按「有」
        # 实测背包列表格式（2026-11-19 截图）：[编号] 名称 (数量) + 背包已使用 x/y
        self.assertEqual(parse_bag_pass("@sky========[102]秘境通行令(1)========⚠️背包已使用93/210"), 1)
        self.assertEqual(parse_bag_pass("@sky========[102]秘境通行令(2)========⚠️背包已使用94/210"), 2)
        self.assertEqual(parse_bag_pass("@sky========[23]专属强化石(12)[24]密法典(2)========⚠️背包已使用92/210"), 0)
        self.assertEqual(parse_bag_pass("背包里没有秘境通行令"), 0)
        self.assertEqual(parse_bag_pass("背包中未找到相关物品"), 0)
        self.assertIsNone(parse_bag_pass(""))
        self.assertIsNone(parse_bag_pass(WEST_ROAD_REPLY))  # 并发活动回复不能当成背包
        self.assertIsNone(parse_bag_pass("背包整理完成"))  # 看不出有没有令，必须停手

    def test_price_not_mistaken_for_holding(self):
        # 2026-11-22 真实事故：没有令时「背包#秘境」回的是不在秘境提示
        # 「金币商店购买【秘境通行令】（1000万）」，旧正则把 1000 当持有量，
        # 于是跳过购买直接进秘境 → 进不去 → 连错 4 轮停机。必须判为 0 张（该买）。
        from wxmacro.mission import parse_bag_pass

        self.assertEqual(parse_bag_pass(NOT_IN_REALM_BLOB), 0)
        self.assertEqual(parse_bag_pass("(@sky)【秘境通行令】x1000万金币/张"), 0)
        self.assertEqual(parse_bag_pass("秘境通行令(1000万)"), 0)
        # 真持有量照旧（1~99 才可能是张数）
        self.assertEqual(parse_bag_pass("背包 秘境通行令×3"), 3)
        self.assertEqual(parse_bag_pass("背包 秘境通行令x1000"), 1)  # 离谱大数 → 按「有」保守处理

    def test_accept_filters(self):
        from wxmacro.mission import _accept_bag, _accept_buy_pass

        self.assertTrue(_accept_bag("背包 秘境通行令x1"))
        self.assertFalse(_accept_bag(WEST_ROAD_REPLY))
        self.assertTrue(_accept_buy_pass("购买成功获得:秘境通行令x1(背包#102)消耗:10,000,000"))
        self.assertTrue(_accept_buy_pass("金币不足，无法购买"))
        self.assertFalse(_accept_buy_pass(WEST_ROAD_REPLY))


class TestEnterRealmBagCheck(unittest.TestCase):
    """用户 2026-11-21：先查背包，有令就不买；缺了才买 1 张，读不出一律停手。"""

    def test_bag_has_pass_skips_purchase(self):
        m = _mk_mission_with_bag()
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            return ("@sky========[102]秘境通行令(1)========⚠️背包已使用93/210"
                    if text == "背包#秘境" else OK_STATUS)

        m.send_wait = fake
        m._enter_realm()
        self.assertEqual(calls, ["背包#秘境", "进入秘境#神界"])
        self.assertEqual(m.data["pass_bought"]["count"], 0)

    def test_bag_has_two_passes_still_no_purchase(self):
        # 今天已经买了 2 张的情况下，背包里还有令就绝不再买
        m = _mk_mission_with_bag()
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            return "背包 秘境通行令×2" if text == "背包#秘境" else OK_STATUS

        m.send_wait = fake
        m._enter_realm()
        self.assertNotIn("金币购买#33", calls)
        self.assertEqual(m.data["pass_bought"]["count"], 0)

    def test_bag_empty_buys_exactly_one(self):
        m = _mk_mission_with_bag()
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            if text == "背包#秘境":
                # 真实空列表：只有别的道具，页脚带「背包已使用」
                return "@sky========[23]专属强化石(12)[24]密法典(2)========⚠️背包已使用92/210"
            if text == "金币购买#33":
                return "@sky购买成功获得:秘境通行令x1(背包#102)消耗:10,000,000"
            return OK_STATUS

        m.send_wait = fake
        m._enter_realm()
        self.assertEqual(calls, ["背包#秘境", "金币购买#33", "进入秘境#神界"])
        self.assertEqual([c for c in calls if c == "金币购买#33"], ["金币购买#33"])
        self.assertEqual(m.data["pass_bought"]["count"], 1)

    def test_bag_unreadable_stops_no_purchase(self):
        m = _mk_mission_with_bag()
        m.no_halt_recovery = False  # 回退模式：验证旧「异常停机」行为
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or ""
        m._enter_realm()
        # 读不到会再读一次（回复晚到/被刷屏顶掉很常见），两次都不行才停手
        self.assertEqual(calls, ["背包#秘境", "背包#秘境"])
        self.assertIn("读不到", m._error or "")

    def test_bag_unreadable_once_retries_then_proceeds(self):
        # 第一次读不到、第二次读到没有令 → 正常买一张再进
        m = _mk_mission_with_bag()
        calls = []
        seq = ["", "@sky========[23]专属强化石(12)========⚠️背包已使用92/210",
               "@sky购买成功获得:秘境通行令x1(背包#102)", OK_STATUS]

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            return seq.pop(0) if seq else ""

        m.send_wait = fake
        m._enter_realm()
        self.assertEqual(calls, ["背包#秘境", "背包#秘境", "金币购买#33", "进入秘境#神界"])
        self.assertEqual(m.data["pass_bought"]["count"], 1)

    def test_west_road_reply_not_mistaken_for_bag(self):
        m = _mk_mission_with_bag()
        m.no_halt_recovery = False  # 回退模式：验证旧「异常停机」行为
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or WEST_ROAD_REPLY
        m._enter_realm()
        self.assertEqual(calls, ["背包#秘境", "背包#秘境"])
        self.assertIn("读不到", m._error or "")

    def test_west_road_reply_not_mistaken_for_buy_success(self):
        # 22:12 真实事故：把西行履历当买令回复 → 判失败 → 下一轮又买一张
        m = _mk_mission_with_bag()
        m.no_halt_recovery = False  # 回退模式：验证旧「异常停机」行为
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            if text == "背包#秘境":
                return "背包中未找到相关物品"
            return WEST_ROAD_REPLY

        m.send_wait = fake
        m._enter_realm()
        self.assertEqual(calls, ["背包#秘境", "金币购买#33"])
        self.assertIn("不像购买成功", m._error or "")
        self.assertEqual(m.data["pass_bought"]["count"], 0)

    def test_daily_cap_still_applies_when_bag_empty(self):
        m = _mk_mission_with_bag()
        m.no_halt_recovery = False  # 回退模式：验证旧「异常停机」行为
        m.data["pass_bought"] = {"day": time.strftime("%Y-%m-%d"), "count": 3}
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or "背包中未找到相关物品"
        m._enter_realm()
        self.assertEqual(calls, ["背包#秘境"])
        self.assertIn("上限", m._error or "")

    def test_bag_command_allowed_by_whitelist(self):
        from unittest import mock

        from wxmacro import act, capture, scheduler
        from wxmacro.mission import MissionError

        m = _mk_mission_with_bag()
        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.mission.safety.verify_target", return_value={"title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(act, "type_into_composer") as typed:
            m._type("背包#秘境")
            m._type("金币购买#33")
        self.assertEqual(typed.call_args[0][3], "金币购买#33")
        self.assertEqual(typed.call_count, 2)
        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)):
            with self.assertRaises(MissionError):
                m._type("乱发#1")


class TestRealMissionConfig(unittest.TestCase):
    def test_bag_check_enabled_in_real_config(self):
        from wxmacro.config import Config

        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.yaml")
        cfg = Config.load(path)
        raw = cfg.raw.get("mission") or {}
        self.assertEqual(raw.get("bag_check_command"), "背包#秘境")
        self.assertEqual(raw.get("buy_pass_command"), "金币购买#33")
        # 2026-11-23 用户：次数不设上限，0=不限；显式配正数才封顶
        self.assertGreaterEqual(int(raw.get("pass_daily_max") or 0), 0)


class TestRealmLedger(unittest.TestCase):
    """用户 2026-11-21：记录当日进过的界，探索完成离开进下一界，别卡死刷「秘境」。"""

    def _m(self, realms=None, max_fail=3):
        import tempfile

        class Cfg:
            raw = {"mission": {
                "route": list(ROUTE),
                "realms": realms or ["神界", "龙界", "道界"],
                "max_realm_fail_rounds": max_fail,
            }}
            state_dir = tempfile.mkdtemp()

        m = Mission(Cfg())
        m._sleep = lambda secs: None
        return m

    def test_parse_realm_full_names(self):
        # 「九尾妖界」以前解析不出来 → 探测实际界域永远失败 → 反复发「秘境」
        self.assertEqual(parse_realm(N("界域:九尾妖界地点:【舍利秘窟】(01)")), "妖界")
        self.assertEqual(parse_realm(N("界域:太古龙界地点:【龙门】(01)")), "龙界")
        self.assertEqual(parse_realm(N("=====神界秘境=====地点:【天门】(01)")), "神界")

    def test_enter_reply_must_confirm_success(self):
        from wxmacro.mission import _accept_enter, classify_enter_reply

        self.assertTrue(classify_enter_reply("界域:九尾妖界地点:【舍利秘窟】(01)本地探索:0/3")[0])
        self.assertFalse(classify_enter_reply("")[0])
        self.assertFalse(classify_enter_reply("通行令不足，无法进入")[0])
        self.assertFalse(classify_enter_reply("今日已进过该界，不可再进")[0])
        self.assertFalse(classify_enter_reply(WEST_ROAD_REPLY)[0])  # 22:12 串台事故
        self.assertTrue(_accept_enter("界域:九尾妖界地点:【舍利秘窟】"))
        self.assertFalse(_accept_enter("无关的挂机结算消息"))
        # 2026-11-22：升级阵法回复页脚含「材料不足/进入秘境」，既不能被收成
        # 进入回复，也不能被 classify 判成「进入失败」污染界域台账
        zhenfa = ("@sky材料不足:佛界、道界生命源晶×15(现7)"
                  "基础/稀有:进入秘境#界名镇魂:传送阵挑战或扫荡")
        self.assertFalse(_accept_enter(zhenfa))
        ok, why = classify_enter_reply(zhenfa)
        self.assertFalse(ok)
        self.assertIn("阵法", why)

    def test_today_record_resets_next_day(self):
        m = self._m()
        m._mark_entered("神界")
        self.assertEqual(m.today_realms()["entered"], ["神界"])
        m.data["realm_today"]["day"] = "2020-01-01"
        self.assertEqual(m.today_realms()["entered"], [])
        self.assertEqual(m.today_realms()["blocked"], [])

    def test_advance_skips_entered_realms(self):
        m = self._m()
        m._mark_entered("神界")
        m._mark_entered("龙界")
        self.assertTrue(m._advance_realm("test"))
        self.assertEqual(m.current_realm(), "道界")
        self.assertFalse(m.realm_state("道界")["seeded"])

    def test_all_done_stops(self):
        m = self._m()
        for r in m.realm_order:
            m._mark_entered(r)
        self.assertTrue(m._all_realms_done())
        self.assertFalse(m._advance_realm("test"))
        self.assertTrue(m._finished)
        self.assertEqual(m._finished_reason, "realm_blocked")
        # 2026-12-12：今日界域跑完是正常收工，不再标「出错」飘红
        self.assertIn("明日", m._phase)
        self.assertIn("已完成", m._phase)
        self.assertIsNone(m._error)

    def test_enter_realm_sends_nothing_when_all_done(self):
        m = self._m()
        for r in m.realm_order:
            m._mark_entered(r)
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or ""
        m._enter_realm()
        # 2026-11-23：收工前会发一条「今日秘境收益」看当天收益，其余一条都不许发
        self.assertEqual([c for c in calls if c != "今日秘境收益"], [])
        self.assertTrue(m._finished)

    def test_enter_realm_switches_away_from_blocked_realm(self):
        m = self._m()
        m._mark_unavailable("神界", "今日已进过")
        m.bag_check_command = "背包#秘境"
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or ""
        m._enter_realm()
        self.assertEqual(m.current_realm(), "龙界")
        self.assertEqual(calls, ["背包#秘境", "背包#秘境"])

    def test_seed_not_in_realm_marks_blocked_and_advances(self):
        m = self._m()
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            if text.startswith("今日秘境"):
                return N("=====神界秘境=====(当前不在该界,离开后记录已清空)1.龙门【探索0次】")
            return NOT_IN_REALM_BLOB  # 状态查询仍显示不在秘境中

        m.send_wait = fake
        m._seed_counts()
        self.assertFalse(m.realm_state("神界").get("seeded"))
        self.assertEqual(m._realm_fail_streak, 1)
        m._seed_counts()  # 第 2 次失败即换界，不再「下轮重试」
        self.assertIn("神界", m.today_realms()["blocked"])
        self.assertEqual(m.current_realm(), "龙界")
        self.assertEqual(calls.count("今日秘境#神界"), 2)

    def test_seed_unreadable_does_not_mark_seeded(self):
        m = self._m()
        m.send_wait = lambda text, timeout=15, accept=None, **kw: ""
        m._seed_counts()
        self.assertFalse(m.realm_state().get("seeded"))
        self.assertEqual(m._realm_fail_streak, 1)

    def test_full_today_list_wins_over_desync_footer(self):
        # 完整 20 点探索列表是真的记录，页脚里的「当前不在该界」不能当拒绝
        m = self._m()
        blob = _today_blob([(i, 0) for i in range(1, 21)]) + "当前不在该界（页脚提示）"
        m.send_wait = lambda text, timeout=15, accept=None, **kw: blob
        m._seed_counts()
        self.assertTrue(m.realm_state().get("seeded"))
        self.assertEqual(m.today_realms()["blocked"], [])
        self.assertEqual(m._realm_fail_streak, 0)

    def test_run_stops_after_max_fail_rounds(self):
        m = self._m()
        m.no_halt_recovery = False  # 回退模式：验证旧「异常停机」行为
        m._realm_fail_streak = m.max_realm_fail
        m._run()
        self.assertTrue(m._finished)
        self.assertIn("刷屏", m._error or "")
        self.assertEqual(m._running, False)

    def test_enter_failure_records_blocked_and_stops(self):
        m = self._m()
        m.no_halt_recovery = False  # 回退模式：验证旧「异常停机」行为
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or "今日已进过该界，不可再进"
        m._enter_with_pass()
        self.assertEqual(calls, ["进入秘境#神界"])
        self.assertIn("失败", m._error)
        self.assertIn("神界", m.today_realms()["blocked"])
        self.assertEqual(m._realm_fail_streak, 1)

    def test_enter_success_records_entered(self):
        m = self._m()
        m.send_wait = lambda text, timeout=15, accept=None, **kw: OK_STATUS
        m._enter_with_pass()
        self.assertEqual(m.today_realms()["entered"], ["神界"])
        self.assertIsNone(m._error)
        self.assertEqual(m._realm_fail_streak, 0)

    def test_leave_skips_entered_realm_and_enters_next(self):
        m = self._m()
        m._mark_entered("神界")
        m._mark_entered("龙界")
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            if text.startswith("今日秘境"):
                return _today_blob([(i, 0) for i in range(1, 21)])
            return OK_STATUS

        m.send_wait = fake
        m._read_gain = lambda tag="": None      # 收益查询另有单测，这里只看指令顺序
        m._leave_realm()
        self.assertEqual(calls[0], "离开秘境")
        self.assertEqual(calls[1], "进入秘境#道界")
        self.assertEqual(m.current_realm(), "道界")
        self.assertIn("道界", m.today_realms()["entered"])


class TestRealConfigSchedules(unittest.TestCase):
    def _cfg(self):
        from wxmacro.config import Config

        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.yaml")
        return Config.load(path)

    def test_luandou_window_ends_at_1930(self):
        from wxmacro import safety

        cfg = self._cfg()
        task = next(t for t in cfg.tasks if t["name"] == "luandou_a")
        self.assertEqual(task["window"], ["19:00-19:30"])
        self.assertEqual(int(task["daily_max"]), 15)
        before = time.mktime((2026, 11, 21, 19, 29, 0, 0, 0, -1))
        after = time.mktime((2026, 11, 21, 19, 31, 0, 0, 0, -1))
        self.assertTrue(safety.in_window(task, before))
        self.assertFalse(safety.in_window(task, after))

    def test_realm_fail_limit_in_real_config(self):
        self.assertEqual((self._cfg().raw.get("mission") or {}).get("max_realm_fail_rounds"), 3)
        self.assertEqual((self._cfg().raw.get("mission") or {}).get("realms"),
                         ["神界", "龙界", "佛界", "道界", "巫界", "妖界"])


class TestParseKillTask(unittest.TestCase):
    """用户 2026-11-22：要打 4 只以上怪物的可接任务不接，直接探索地点。"""

    REAL_SAMPLE = N(
        "@sky你在【龙门】遇见了【雷兽猎人】「猎手要二十只雷兽的牙。」"
        "任务:击杀妖兽x20(可接)完成奖励:3金币×1,000,000九霄雷珠x1"
        "【接受任务】接取(击杀类接取后直接开战),或不想做【放弃任务】")

    def test_real_log_sample(self):
        self.assertEqual(parse_kill_task(self.REAL_SAMPLE), 20)

    def test_new_task_and_multiply_forms(self):
        self.assertEqual(parse_kill_task(N("新任务:击杀妖兽x30(可接)")), 30)
        self.assertEqual(parse_kill_task(N("任务:击杀妖兽×5(可接)")), 5)
        self.assertEqual(parse_kill_task(N("任务:讨伐4只妖兽(可接)")), 4)

    def test_chinese_numbers(self):
        self.assertEqual(parse_kill_task(N("任务:击杀二十只妖兽(可接)")), 20)
        self.assertEqual(parse_kill_task(N("任务:击杀四只妖兽(可接)")), 4)
        self.assertEqual(parse_kill_task(N("任务:击杀十五只妖兽(可接)")), 15)

    def test_ocr_digit_confusion(self):
        self.assertEqual(parse_kill_task(N("任务:击杀妖兽x2O(可接)")), 20)

    def test_boundary_3_and_4(self):
        self.assertEqual(parse_kill_task(N("任务:击杀妖兽x3(可接)")), 3)
        self.assertEqual(parse_kill_task(N("任务:击杀妖兽x4(可接)")), 4)

    def test_non_kill_tasks_untouched(self):
        for text in ("任务:完成地点探索×3(可接)完成奖励:8金币×6",
                     "任务:上交兑纹玉×10(可接)完成奖励:4金币×1,000,000",
                     "新任务:采集灵息草×30(可接)",
                     "新任务:通过秘境试炼(可接)",
                     "当前任务:【百鬼使者】探索百鬼坡(0/1)新任务:采集灵息草×30(可接)"):
            self.assertIsNone(parse_kill_task(N(text)), text)

    def test_current_kill_task_is_not_an_offer(self):
        # 已经接下的「当前任务」不是可接新任务，不能拿它的 x20 去拦探索
        self.assertIsNone(parse_kill_task(N(
            "当前任务:【万妖猎人】击杀妖兽x20(3/20)「三十只。」新任务:采集灵息草×30(可接)")))

    def test_unknown_count_marker(self):
        self.assertEqual(parse_kill_task(N("任务:击杀妖兽(可接)完成奖励:金币×1,000,000")),
                         KILL_TASK_UNKNOWN)

    def test_no_task_header_fallback(self):
        self.assertEqual(parse_kill_task(N("击杀妖兽x8(可接)【接受任务】")), 8)

    def test_empty(self):
        self.assertIsNone(parse_kill_task(""))


KILL20 = N(
    "界域:神界地点:【龙门】(01)本地探索:1/3"
    "新任务:击杀妖兽x20(可接)完成奖励:3金币×1,000,000"
    "【接受任务】【放弃任务】【探索地点】")
KILL3 = N(
    "界域:神界地点:【龙门】(01)本地探索:1/3"
    "当前任务:完成地点探索×3(1/3)新任务:击杀妖兽x3(可接)"
    "【接受任务】【放弃任务】【探索地点】")


class TestParseSecretTrialOffer(unittest.TestCase):
    def test_offer_detected(self):
        self.assertTrue(parse_secret_trial_offer(N("新任务:通过秘境试炼(可接)")))
        self.assertTrue(parse_secret_trial_offer(N(
            "界域:神界地点:【龙门】(01)本地探索:3/3"
            "新任务:通过秘境试炼(可接)完成奖励:金币×1,000,000【接受任务】")))

    def test_current_task_not_an_offer(self):
        self.assertFalse(parse_secret_trial_offer(N("当前任务:通过秘境试炼(2/5)")))
        self.assertFalse(parse_secret_trial_offer(N("任务:完成地点探索×3(可接)")))


class TestSideEncounter(unittest.TestCase):
    """「另遇【XX】：上交材料」补识别 + 自动接受（用户 2026-11-23）。

    真实样本：20:13:21 这整段被判「状态回复未识别」，任务一直没接。
    """

    SIDE_FULL = N(
        "界域:神界·三清仙境·九州仙山地点:【玄门遗址】(12)本地探索:2/3"
        "【奇门宗师】通过秘境试炼(0/1)发送【秘境试炼】开始挑战"
        "另遇【九黎祭司】：上交雷击木×15；【接受任务】替换当前任务，继续探索则保留原任务"
        "【接受任务】替换【提交任务】【放弃任务】【前往#编号】【探索地点】【秘境地图】【离开秘境】")
    SIDE_OCR = N(
        "你在【玄门遗址】另遇【九黎祭司】当前任务:【奇门宗师】通过秘境试炼(0/1)"
        "「祭坛缺柴,十五根雷击木。」新任务:上交雷")
    MENU_ONLY = N(
        "界域:神界地点:【天罡台】(03)本地探索:1/3"
        "【接受任务】【放弃任务】【前往#编号】【探索地点】【秘境地图】【离开秘境】")

    def _run(self, blob, times=1, accept_all=True):
        m = _mk_mission2()
        m.accept_all_tasks = accept_all
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or blob
        m._explore = lambda: calls.append("_explore")
        m._move = lambda: calls.append("_move")
        for _ in range(times):
            m._step()
        return m, calls

    def test_parse_full_status(self):
        self.assertTrue(parse_side_task_offer(self.SIDE_FULL))
        self.assertTrue(parse_side_task_offer(self.SIDE_OCR))
        self.assertFalse(parse_side_task_offer(self.MENU_ONLY))
        self.assertFalse(parse_side_task_offer(N("新任务:击杀妖兽x20(可接)")))

    def test_step_accepts_side_task(self):
        _, calls = self._run(self.SIDE_FULL)
        self.assertIn("接受任务", calls)
        # 同一帧里还有试炼提示：接任务会替换当前任务，不能同时又发挑战
        self.assertNotIn("秘境试炼", calls)

    def test_ocr_truncated_sample_also_accepted(self):
        _, calls = self._run(self.SIDE_OCR)
        self.assertIn("接受任务", calls)

    def test_menu_alone_not_accepted(self):
        _, calls = self._run(self.MENU_ONLY)
        self.assertNotIn("接受任务", calls)
        self.assertNotIn("秘境试炼", calls)

    def test_dedup_same_state(self):
        _, calls = self._run(self.SIDE_FULL, times=2)
        self.assertEqual(calls.count("接受任务"), 1)

    def test_explore_accepts_side_task(self):
        m = _mk_mission2()
        m.accept_all_tasks = True
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or self.SIDE_OCR
        m._explore()
        self.assertIn("接受任务", calls)


class TestTaskListOffer(unittest.TestCase):
    """2026-12-04：新版任务清单的可选任务与重复接取拒绝。"""

    FULL = N(
        "界域:神界地点:【龙门】(01)本地探索:1/3"
        "按任务接取指令接取任务后,再探索地点搜索资源获取任务物品"
        "任务清单:1.待接取任务2.进行中任务0/5"
        "任务#1可选可选穿戴护腕【龙门镇2号】在收集护腕"
        "可选任务#1穿戴护腕")

    def test_parse_new_task_list_offer(self):
        self.assertEqual(mission_mod.parse_task_list_offer(self.FULL), "穿戴护腕")
        self.assertIsNone(mission_mod.parse_task_list_offer(N(
            "任务清单:1.待接取任务2.进行中任务0/5")))

    def test_rejected_accept_submits_once_then_continues(self):
        m = _mk_mission2()
        m.accept_all_tasks = True
        calls = []
        current_blob = [self.FULL]

        def fake_send(text, timeout=15, accept=None, **kw):
            calls.append(text)
            if text == "接受任务":
                return N("不能添加任务【穿戴护腕】:今天已经完成或正在进行中")
            if text == "提交任务":
                return N("没有可提交的秘境任务")
            return current_blob[0]

        m.send_wait = fake_send
        m._explore = lambda: calls.append("_explore")
        m._move = lambda: calls.append("_move")
        m._step()
        self.assertEqual(calls.count("接受任务"), 1)
        self.assertEqual(calls.count("提交任务"), 1)

        # 游戏仍常驻同一条可选任务：当天不再重接，也不能吞掉正常探索；
        # 探索次数变化也不能绕过按「界域+任务名」记的当日拒绝台账。
        current_blob[0] = self.FULL.replace("本地探索:1/3", "本地探索:2/3")
        m._step()
        self.assertEqual(calls.count("接受任务"), 1)
        self.assertEqual(calls.count("提交任务"), 1)
        self.assertIn("_explore", calls)


class TestTrialChallenge(unittest.TestCase):
    """当前任务「通过秘境试炼(0/1)」→ 自动发「秘境试炼」（用户 2026-11-23）。"""

    TRIAL = N(
        "界域:神界地点:【玄门遗址】(12)本地探索:2/3"
        "当前任务:【奇门宗师】通过秘境试炼(0/1)发送【秘境试炼】开始挑战"
        "【接受任务】【提交任务】【放弃任务】【前往#编号】【探索地点】")
    OFFER = N("界域:神界地点:【龙门】(02)本地探索:3/3新任务:通过秘境试炼(可接)【接受任务】")

    def _run(self, blob, times=1, accept_all=True):
        m = _mk_mission2()
        m.accept_all_tasks = accept_all
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or blob
        m._explore = lambda: calls.append("_explore")
        m._move = lambda: calls.append("_move")
        for _ in range(times):
            m._step()
        return m, calls

    def test_parse_challenge(self):
        self.assertTrue(parse_secret_trial_challenge(self.TRIAL))
        self.assertTrue(parse_secret_trial_challenge(N("当前任务:通过秘境试炼(0/1)")))
        self.assertFalse(parse_secret_trial_challenge(self.OFFER))
        self.assertFalse(parse_secret_trial_challenge(N("当前任务:完成地点探索×3(0/3)")))

    def test_step_sends_challenge(self):
        _, calls = self._run(self.TRIAL)
        self.assertIn("秘境试炼", calls)
        self.assertNotIn("接受任务", calls)

    def test_second_round_does_not_repeat_or_halt(self):
        _, calls = self._run(self.TRIAL, times=2)
        self.assertEqual(calls.count("秘境试炼"), 1)
        # 防重后不能吞掉主流程，否则又卡在试炼提示原地
        self.assertIn("_explore", calls)

    def test_offer_still_accepted_not_challenged(self):
        _, calls = self._run(self.OFFER)
        self.assertIn("接受任务", calls)
        self.assertNotIn("秘境试炼", calls)

    def test_legacy_rule_keeps_no_challenge(self):
        _, calls = self._run(self.TRIAL, accept_all=False)
        self.assertNotIn("秘境试炼", calls)


class TestSkipSecretTrial(unittest.TestCase):
    """旧版不接试炼时可直接换点；现在必须交还主流程强制检查 3 次。"""

    @staticmethod
    def _trial(n):
        return N("界域:神界地点:【龙门】(02)本地探索:%d/3"
                 "新任务:通过秘境试炼(可接)【接受任务】" % n)

    def test_explore_offer_never_moves_directly(self):
        m = _mk_mission2()
        m._loc = ("龙门", 2)
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or self._trial(3)
        m._explore()
        self.assertNotIn("接受任务", calls)
        self.assertNotIn("前往#06", calls)

    def test_status_below_three_explores_instead_of_moving(self):
        m = _mk_mission2()
        m.accept_all_tasks = False
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or self._trial(2)
        m._explore = lambda: calls.append("EXPLORE")
        m._move = lambda: calls.append("MOVE")
        m._step()
        self.assertIn("EXPLORE", calls)
        self.assertNotIn("MOVE", calls)

    def test_status_three_can_move(self):
        m = _mk_mission2()
        m.accept_all_tasks = False
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or self._trial(3)
        m._explore = lambda: calls.append("EXPLORE")
        m._move = lambda: calls.append("MOVE")
        m._step()
        self.assertNotIn("EXPLORE", calls)
        self.assertIn("MOVE", calls)


class TestSkipKillTask(unittest.TestCase):
    def _explore(self, blob):
        m = _mk_mission2()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or blob
        m._explore()
        return m, calls

    def test_big_kill_task_not_accepted_and_explores_again(self):
        _, calls = self._explore(KILL20)
        self.assertNotIn("接受任务", calls)
        self.assertEqual(calls.count("探索地点"), 2)  # 原探索 + 跳过后续探索

    def test_small_kill_task_still_accepted(self):
        _, calls = self._explore(KILL3)
        self.assertIn("接受任务", calls)
        self.assertEqual(calls.count("探索地点"), 1)

    def test_explore_dedup_prevents_loop(self):
        m = _mk_mission2()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or KILL20
        m._explore()
        m._explore()
        self.assertNotIn("接受任务", calls)
        self.assertEqual(calls.count("探索地点"), 3)  # 2 次探索 + 1 次补发，不刷屏

    def test_unknown_count_can_be_allowed_by_config(self):
        m = _mk_mission2()
        m.kill_task_unknown_skip = False
        calls = []
        unknown = N("地点:【龙门】(01)本地探索:1/3当前任务:完成地点探索×3(1/3)"
                    "新任务:击杀妖兽(可接)【接受任务】")
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or unknown
        m._explore()
        self.assertIn("接受任务", calls)

    def test_accept_max_configurable(self):
        m = _mk_mission2()
        m.kill_task_accept_max = 20  # 放宽到 20 只也接
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or KILL20.replace(
            "【接受任务】", "当前任务:完成地点探索×3(1/3)【接受任务】")
        m._explore()
        self.assertIn("接受任务", calls)

    def test_encounter_still_fights(self):
        m = _mk_mission2()
        calls = []
        m.fight = lambda: calls.append("fight")
        blob = N("地点:【龙门】(01)新任务:击杀妖兽x20(可接)遭遇【妖兽】")
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or blob
        m._explore()
        self.assertIn("fight", calls)
        self.assertNotIn("接受任务", calls)

    def test_step_friend_kill_task_not_accepted(self):
        m = _mk_mission2()
        calls = []
        blob = N("界域:神界地点:【天罡台】(03)本地探索:1/3遇见故人，"
                 "新任务:击杀妖兽x20(可接)【接受任务】【放弃任务】")
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or blob
        m._step()
        self.assertNotIn("接受任务", calls)
        self.assertIn("探索地点", calls)

    def test_real_config_defaults(self):
        from wxmacro.config import Config

        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.yaml")
        raw = Config.load(path).raw.get("mission") or {}
        # 2026-12-05：所有任务都接、每点固定探索 3 次
        self.assertIs(raw.get("accept_all_tasks"), True)
        self.assertEqual(raw.get("max_explores_per_location"), 3)
        self.assertEqual(raw.get("kill_task_accept_max"), 9999)
        self.assertIs(raw.get("kill_task_unknown_skip"), False)
        self.assertIs(raw.get("zhenfa_check"), True)


class TestAcceptAllTasks(unittest.TestCase):
    """2026-11-22 23:4x 用户：每个任务都不能放弃，击杀/试炼/故人一律接受。"""

    def _m(self, blob):
        m = _mk_mission2()
        m.accept_all_tasks = True
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or blob
        return m, calls

    def test_big_kill_task_accepted(self):
        m, calls = self._m(KILL20)
        m._explore()
        self.assertIn("接受任务", calls)
        self.assertEqual(calls.count("探索地点"), 1)
        self.assertNotIn("放弃任务", calls)

    def test_unknown_count_accepted(self):
        blob = N("地点:【龙门】(01)本地探索:1/4新任务:击杀妖兽(可接)【接受任务】")
        m, calls = self._m(blob)
        m._explore()
        self.assertIn("接受任务", calls)

    def test_secret_trial_accepted_without_moving(self):
        blob = N("界域:神界地点:【龙门】(02)本地探索:3/4"
                 "新任务:通过秘境试炼(可接)【接受任务】")
        m, calls = self._m(blob)
        m._loc = ("龙门", 2)
        m._explore()
        self.assertIn("接受任务", calls)
        self.assertNotIn("前往#06", calls)

    def test_status_offer_accepted(self):
        blob = N("界域:神界地点:【天罡台】(03)本地探索:1/4遇见故人，"
                 "新任务:击杀妖兽x20(可接)【接受任务】【放弃任务】")
        m, calls = self._m(blob)
        m._step()
        self.assertIn("接受任务", calls)
        self.assertNotIn("探索地点", calls)

    def test_dedup_prevents_accept_spam(self):
        m, calls = self._m(KILL20)
        m._explore()
        m._explore()
        self.assertEqual(calls.count("接受任务"), 1)


class TestRequiredExploresThree(unittest.TestCase):
    """2026-12-05：每点固定探索 3 次；探尽回执等效已完成 3 次。"""

    def _status(self, value, loc=1):
        m = _mk_mission2()
        blob = N("界域:神界地点:【某地】(01)本地探索:%s" % value)
        if loc != 1:
            blob = N("界域:神界地点:【某地】(0%d)本地探索:%s" % (loc, value))
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or blob
        m._explore = lambda: calls.append("EXPLORE")
        m._move = lambda: calls.append("MOVE")
        return m, calls

    def test_zero_one_two_must_keep_exploring(self):
        for n in (0, 1, 2):
            with self.subTest(n=n):
                m, calls = self._status("%d/3" % n)
                m._step()
                self.assertEqual(calls.count("EXPLORE"), 1)
                self.assertNotIn("MOVE", calls)
                self.assertFalse(any(c.startswith("前往#") for c in calls))

    def test_three_moves_even_when_denominator_is_four(self):
        m, calls = self._status("3/4")
        m.max_explores = 4  # 旧配置/内存值也不能再把门槛抬到 4
        m._step()
        self.assertNotIn("EXPLORE", calls)
        self.assertEqual(calls.count("MOVE"), 1)

    def test_three_without_denominator_moves(self):
        m, calls = self._status("3", loc=8)
        m._step()
        self.assertNotIn("EXPLORE", calls)
        self.assertEqual(calls.count("MOVE"), 1)

    def test_limit_is_always_three(self):
        m = _mk_mission2()
        m.max_explores = 4
        self.assertEqual(m._explore_limit(), 3)

    def test_move_gate_rejects_below_three_and_unknown(self):
        for n in (0, 1, 2, None):
            with self.subTest(n=n):
                m = _mk_mission2()
                m._loc = ("龙门", 1)
                m._explores = n
                calls = []
                m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or ""
                m._move()
                self.assertFalse(any(c.startswith("前往#") for c in calls))
                self.assertNotIn("秘境地图", calls)

    def test_move_gate_allows_three(self):
        m = _mk_mission2()
        m._loc = ("龙门", 1)
        m._explores = 3
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or ""
        with mock.patch("wxmacro.mission.scheduler.request_worldboss_from_mission"):
            m._move()
        self.assertIn("前往#02", calls)

    def test_move_gate_treats_exhausted_as_three(self):
        m = _mk_mission2()
        m._loc = ("龙门", 1)
        m._explores = 2
        m.realm_state()["exhausted"] = {"1": time.strftime("%Y-%m-%d")}
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or ""
        with mock.patch("wxmacro.mission.scheduler.request_worldboss_from_mission"):
            m._move()
        self.assertIn("前往#02", calls)


class TestExhaustedLocation(unittest.TestCase):
    """2026-11-23 用户：「此地已经被你反复搜寻，暂时没有新的发现」= 此地探尽，该换地点。

    以前这句不在 _accept_explore 关键词里，被当成「没回复」→ 原地反复发「探索地点」死循环。
    """

    def test_accept_explore_recognizes_exhausted_reply(self):
        from wxmacro.mission import _accept_explore

        self.assertTrue(_accept_explore("❌ 此地已经被你反复搜寻，暂时没有新的发现。"))
        self.assertTrue(_accept_explore("暂时没有新的发现"))

    def test_explore_reply_moves_instead_of_repeating(self):
        m = _mk_mission2()
        m._loc = ("神界", 1)
        calls, moves = [], []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: (
            calls.append(text) or "❌ 此地已经被你反复搜寻，暂时没有新的发现。")
        m._move = lambda: moves.append(1)
        m._explore()
        # 只发一次「探索地点」，然后立刻换地点（不再原地重发）
        self.assertEqual(calls, ["探索地点"])
        self.assertEqual(moves, [1])
        rs = m.realm_state()
        self.assertEqual((rs.get("exhausted") or {}).get("1"), time.strftime("%Y-%m-%d"))
        self.assertGreaterEqual(rs["counts"][1], m.max_explores)

    def test_status_exhausted_location_goes_to_move_not_explore(self):
        m = _mk_mission2()
        blob = N("界域:神界地点:【龙门】(01)本地探索:1/3")
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or blob
        # 今天已把地点 1 判定为探尽；即便状态里探索数只有 1/3 也不再探索
        m.realm_state()["exhausted"] = {"1": time.strftime("%Y-%m-%d")}
        m._move = lambda: calls.append("MOVE")
        m._step()
        self.assertNotIn("探索地点", calls)
        self.assertIn("MOVE", calls)

    def test_exhausted_flag_expires_next_day(self):
        m = _mk_mission2()
        blob = N("界域:神界地点:【龙门】(01)本地探索:1/3")
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or blob
        # 昨天的探尽标记跨天应失效 → 今天照常探索
        m.realm_state()["exhausted"] = {"1": "2000-01-01"}
        m._explore = lambda: calls.append("EXPLORE")
        m._step()
        self.assertIn("EXPLORE", calls)


def _mk_mission_zhenfa():
    """打开「探索完查升级阵法」的 Mission（用户 2026-11-22）。"""
    import tempfile

    class Cfg:
        raw = {
            "mission": {
                "route": list(ROUTE),
                "realms": ["神界", "龙界", "佛界", "道界", "巫界", "妖界"],
                "zhenfa_check": True,
            },
            "zhenfa": {"upgrade_slots": [10, 3, 1]},
        }
        state_dir = tempfile.mkdtemp()

    m = Mission(Cfg())
    m._sleep = lambda secs: None
    return m


class TestZhenfaNeed(unittest.TestCase):
    """用户 2026-11-22：探索完秘境发升级阵法，查缺的材料在哪个秘境，下次优先去。"""

    def test_parse_realms(self):
        from wxmacro.mission import parse_zhenfa_realms

        order = ["神界", "龙界", "佛界", "道界", "巫界", "妖界"]
        self.assertEqual(parse_zhenfa_realms(
            "升级失败：缺少阵法石，可前往龙界秘境采集", order), ["龙界"])
        self.assertEqual(parse_zhenfa_realms(
            "需要材料：太古龙界·阵法石 x3；九尾妖界·兽骨 x2", order), ["龙界", "妖界"])
        # 顺序按配置界域顺序，不按回复出现顺序
        self.assertEqual(parse_zhenfa_realms("妖界、龙界均可获得", order), ["龙界", "妖界"])
        self.assertEqual(parse_zhenfa_realms("升级成功，阵法等级+1", order), [])
        self.assertEqual(parse_zhenfa_realms("", order), [])

    def test_check_sends_all_slots_and_records(self):
        m = _mk_mission_zhenfa()
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            return {
                "升级阵法#10": "缺少阵法石，可前往龙界秘境采集",
                "升级阵法#3": "升级成功，阵法等级+1",
                "升级阵法#1": "材料不足：九尾妖界·兽骨 2/5",
            }.get(text, "")

        m.send_wait = fake
        need = m._check_zhenfa("realm:神界")
        self.assertEqual(calls, ["升级阵法#10", "升级阵法#3", "升级阵法#1"])
        self.assertEqual(need, ["龙界", "妖界"])
        rec = m.data["zhenfa_need"]
        self.assertEqual(rec["realms"], ["龙界", "妖界"])
        self.assertEqual(rec["checked"], ["realm:神界"])
        self.assertEqual(m.data["zhenfa_priority"], ["龙界", "妖界"])
        self.assertEqual([s["slot"] for s in rec["slots"]], [10, 3, 1])
        self.assertEqual(rec["slots"][0]["realms"], ["龙界"])

    def test_same_tag_not_rechecked_same_day(self):
        m = _mk_mission_zhenfa()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or "缺少阵法石，可前往佛界"
        m._check_zhenfa("realm:神界")
        n = len(calls)
        self.assertEqual(m._check_zhenfa("realm:神界"), ["佛界"])  # 返回已有结果
        self.assertEqual(len(calls), n)                            # 但不重发

    def test_disabled_by_config_sends_nothing(self):
        m = _mk_mission2()   # 精简配置没有 zhenfa_check
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or ""
        self.assertEqual(m._check_zhenfa("all"), [])
        self.assertEqual(calls, [])

    def test_leave_realm_checks_then_prioritises(self):
        m = _mk_mission_zhenfa()

        def fake(text, timeout=15, accept=None, **kw):
            if text == "离开秘境":
                return "已离开秘境"
            if text.startswith("升级阵法#"):
                return "缺少阵法石，可前往妖界秘境采集"
            if text.startswith("进入秘境#"):
                return OK_STATUS
            return ""

        m.send_wait = fake
        m.data["realm_index"] = 0          # 当前神界
        m._leave_realm()
        # 神界探索完 → 查阵法 → 优先去点名的妖界（而不是按顺序的龙界）
        self.assertEqual(m.current_realm(), "妖界")
        self.assertEqual(m.data["zhenfa_priority"], ["妖界"])
        self.assertIn("妖界", m.today_realms()["entered"])

    def test_advance_prefers_priority_realm(self):
        m = _mk_mission_zhenfa()
        m.data["zhenfa_priority"] = ["巫界"]
        self.assertTrue(m._advance_realm("test"))
        self.assertEqual(m.current_realm(), "巫界")

    def test_advance_skips_priority_already_entered(self):
        m = _mk_mission_zhenfa()
        m.data["zhenfa_priority"] = ["巫界"]
        m._mark_entered("巫界")
        self.assertTrue(m._advance_realm("test"))
        self.assertEqual(m.current_realm(), "龙界")   # 回到正常轮换

    def test_all_done_checks_zhenfa_before_stop(self):
        m = _mk_mission_zhenfa()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or "缺少阵法石，可前往道界"
        for r in m.realm_order:
            m._mark_entered(r)
        m._stop_all_realms_done()
        self.assertTrue(m._finished)
        self.assertEqual(m.data["zhenfa_need"]["checked"], ["all"])
        self.assertIn("升级阵法#10", calls)
        self.assertEqual(m.data["zhenfa_priority"], ["道界"])

    def test_whitelist_allows_zhenfa_command(self):
        self.assertTrue(SAFE_RE.match("升级阵法#10"))
        self.assertTrue(SAFE_RE.match("升级阵法#1"))
        self.assertFalse(SAFE_RE.match("升级阵法"))
        self.assertFalse(SAFE_RE.match("升级阵法#100"))

    def test_whitelist_allows_carve_command(self):
        self.assertTrue(SAFE_RE.match("刻画#7#乾"))
        self.assertTrue(SAFE_RE.match("刻画#10#生门"))
        self.assertFalse(SAFE_RE.match("刻画#7"))          # 缺卦位
        self.assertFalse(SAFE_RE.match("刻画#11#乾"))       # 槽位越界（>10）
        self.assertFalse(SAFE_RE.match("刻画#7#邪"))       # 未知卦位

    # ---- 2026-11-22 用户贴回的真实回复：逐材料「→神界、道界」----

    REAL_REPLY = (
        "@sky ❌ 材料不足：\n"
        "虚空晶砂×90（现89）　→神界、道界\n"
        "逆转符骨×15（现13）　→神界、道界\n"
        "混沌灵石×15（现12）　→神界、道界\n"
        "基础/稀有：进入秘境#界名　镇魂：传送阵挑战或扫荡"
    )

    def test_parse_needs_real_reply(self):
        order = ["神界", "龙界", "佛界", "道界", "巫界", "妖界"]
        items = parse_zhenfa_needs(self.REAL_REPLY, order)
        # 换行被 _reply_block 吃掉，界域名会粘到下一个材料名前，必须剥干净
        self.assertEqual([it["material"] for it in items], ["虚空晶砂", "逆转符骨", "混沌灵石"])
        self.assertEqual([(it["have"], it["need"], it["short"]) for it in items],
                         [(89, 90, 1), (13, 15, 2), (12, 15, 3)])
        # 每条材料都要拿到「神界、道界」，不能只认第一条
        for it in items:
            self.assertEqual(it["realms"], ["神界", "道界"])
        self.assertEqual(rank_zhenfa_realms(items, order), ["神界", "道界"])

    def test_rank_by_shortfall(self):
        order = ["神界", "龙界", "佛界", "道界", "巫界", "妖界"]
        b = N("材料不足：虚空晶砂×90（现89）→龙界　混沌灵石×15（现12）→妖界")
        items = parse_zhenfa_needs(b, order)
        self.assertEqual([it["realms"] for it in items], [["龙界"], ["妖界"]])
        # 妖界缺口 3 > 龙界 1，先发妖界
        self.assertEqual(rank_zhenfa_realms(items, order), ["妖界", "龙界"])

    def test_full_names_and_uppercase_x(self):
        order = ["神界", "龙界", "佛界", "道界", "巫界", "妖界"]
        items = parse_zhenfa_needs(N("虚空晶砂 X 90 ( 现89 ) → 太古龙界 、 九尾妖界"), order)
        self.assertEqual(items[0]["material"], "虚空晶砂")
        self.assertEqual(items[0]["realms"], ["龙界", "妖界"])

    def test_zhenhun_material_not_prioritised(self):
        order = ["神界", "龙界", "佛界", "道界", "巫界", "妖界"]
        items = parse_zhenfa_needs(N("材料不足：镇魂石×5（现2）→传送阵挑战或扫荡"), order)
        self.assertEqual(items[0]["realms"], [])
        self.assertEqual(items[0]["source"], "传送阵")
        # 镇魂材料去秘境没用，不能把界域顺序改乱
        self.assertEqual(rank_zhenfa_realms(items, order), [])

    def test_merge_same_material_across_slots(self):
        order = ["神界", "龙界", "佛界", "道界", "巫界", "妖界"]
        a = parse_zhenfa_needs(N("虚空晶砂×90（现89）→神界"), order)
        b = parse_zhenfa_needs(N("虚空晶砂×50（现89）→道界"), order)
        merged = merge_zhenfa_needs(a + b, order)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["need"], 140)
        self.assertEqual(merged[0]["have"], 89)
        self.assertEqual(merged[0]["short"], 51)
        self.assertEqual(merged[0]["realms"], ["神界", "道界"])

    def test_check_records_materials_and_priority(self):
        m = _mk_mission_zhenfa()

        def fake(text, timeout=15, accept=None, **kw):
            if text == "升级阵法#10":
                return N("❌ 材料不足：虚空晶砂×90（现89）→龙界　混沌灵石×15（现12）→妖界")
            if text == "升级阵法#1":
                return N("❌ 材料不足：逆转符骨×15（现13）→妖界")
            return N("升级成功，阵法等级+1")

        m.send_wait = fake
        need = m._check_zhenfa("realm:神界")
        self.assertEqual(need, ["妖界", "龙界"])        # 妖界缺口 5 > 龙界 1
        self.assertEqual(m.data["zhenfa_priority"], ["妖界", "龙界"])
        rec = m.data["zhenfa_need"]
        self.assertEqual(len(rec["materials"]), 3)
        self.assertEqual(rec["scores"], {"龙界": 1, "妖界": 5})
        self.assertEqual(rec["slots"][0]["items"][0]["material"], "虚空晶砂")
        # 面板快照要能显示「材料 现有/需求」
        snap = m.snapshot()
        self.assertEqual([x["material"] for x in snap["zhenfa_materials"]],
                         ["虚空晶砂", "混沌灵石", "逆转符骨"])
        self.assertEqual(snap["zhenfa_priority"], ["妖界", "龙界"])

    def test_success_reply_keeps_previous_priority(self):
        """全部升级成功（读不到任何需求）时，不能把昨天的优先界域清空。"""
        m = _mk_mission_zhenfa()
        m.data["zhenfa_priority"] = ["巫界"]
        m.data["zhenfa_need"] = {"day": time.strftime("%Y-%m-%d"),
                                 "checked": [], "realms": ["巫界"]}
        m.send_wait = lambda text, timeout=15, accept=None, **kw: N("升级成功，阵法等级+1")
        self.assertEqual(m._check_zhenfa("realm:神界"), ["巫界"])
        self.assertEqual(m.data["zhenfa_priority"], ["巫界"])


class TestZhenhunCfg(unittest.TestCase):
    """控制台「挑战镇魂」配置（2026-11-22 23:45 用户：要自己在网页上配）。

    要求：清单/打法保存后立刻对运行中的秘境生效，写进 mission.json 重启不丢，
    清空清单则回退 config.yaml，非法编号只报错不改状态。
    """

    def _mk(self, **mission):
        import tempfile

        raw = {"route": [1], "realms": ["神界", "龙界"],
               "targets": [1, 3, 6], "zhenhun_all": True, "targets_only": True}
        raw.update(mission)
        cfg = type("Cfg", (), {"raw": {"mission": raw},
                               "state_dir": tempfile.mkdtemp(prefix="zhcfg_")})
        return Mission(cfg), cfg

    def test_clean_accepts_comma_space_and_dedup(self):
        self.assertEqual(clean_zhenhun_targets("1 3 6"), [1, 3, 6])
        self.assertEqual(clean_zhenhun_targets("1,3、10 3"), [1, 3, 10])
        self.assertEqual(clean_zhenhun_targets([2, "2", ""]), [2])
        self.assertEqual(clean_zhenhun_targets([]), [])
        self.assertEqual(clean_zhenhun_targets(None), [])

    def test_clean_rejects_out_of_range(self):
        for bad in ("0", "11", "abc", [1, 12], ["镇魂1"]):
            with self.assertRaises(ValueError):
                clean_zhenhun_targets(bad)

    def test_defaults_from_config(self):
        m, _ = self._mk()
        cfg = m.zhenhun_cfg()
        self.assertEqual(cfg["targets"], [1, 3, 6])
        self.assertEqual(cfg["mode"], "all")
        self.assertEqual(cfg["targets_source"], "config")
        self.assertEqual([x["key"] for x in cfg["modes"]], ["all", "once", "fill"])

    def test_set_targets_applies_immediately(self):
        m, _ = self._mk()
        out = m.set_zhenhun_cfg(targets=[2, 4])
        self.assertEqual(out["targets"], [2, 4])
        self.assertEqual(m.targets, [2, 4])          # 运行中的实例直接换清单
        self.assertEqual(out["targets_source"], "ui")

    def test_mode_maps_to_flags(self):
        m, _ = self._mk()
        for mode, flags in (("once", (False, True)),
                            ("fill", (False, False)),
                            ("all", (True, True))):
            m.set_zhenhun_cfg(mode=mode)
            self.assertEqual((m.zhenhun_all, m.targets_only), flags, mode)
            self.assertEqual(m.zhenhun_mode(), mode)

    def test_unknown_mode_rejected_without_partial_write(self):
        m, _ = self._mk()
        with self.assertRaises(ValueError):
            m.set_zhenhun_cfg(targets=[2], mode="nope")
        self.assertEqual(m.targets, [1, 3, 6])
        self.assertNotIn("cfg_override", m.data)     # 校验在写之前，不留半截

    def test_survives_restart(self):
        m, cfg = self._mk()
        m.set_zhenhun_cfg(targets=[5, 7], mode="once")
        m2 = Mission(cfg)                            # 同一 state_dir → 读回 mission.json
        self.assertEqual(m2.targets, [5, 7])
        self.assertEqual(m2.zhenhun_mode(), "once")
        self.assertEqual(m2.zhenhun_cfg()["mode_source"], "ui")

    def test_empty_targets_reverts_to_config_only(self):
        m, _ = self._mk()
        m.set_zhenhun_cfg(targets=[9], mode="once")
        out = m.set_zhenhun_cfg(targets=[])
        self.assertEqual(out["targets"], [1, 3, 6])  # 清单回配置
        self.assertEqual(out["targets_source"], "config")
        self.assertEqual(out["mode"], "once")        # 打法仍是我在网页上设的
        self.assertEqual(out["mode_source"], "ui")

    def test_hall_next_target_follows_new_list(self):
        m, _ = self._mk()
        m.set_zhenhun_cfg(targets=[4, 5], mode="all")
        self.assertEqual(m._next_zhenhun(), 4)
        self.assertEqual(m._next_zhenhun(), 5)
        self.assertEqual(m._next_zhenhun(), 4)       # 循环

    def test_snapshot_exposes_cfg(self):
        m, _ = self._mk()
        snap = m.snapshot()
        self.assertEqual(snap["zhenhun"]["targets"], [1, 3, 6])
        self.assertEqual([t["n"] for t in snap["targets"]], [1, 3, 6])


class TestIdempotentReply(unittest.TestCase):
    """2026-11-23 凌晨 01:48~05:12 秘境界卡死 4 小时、发了 494 次「秘境」：

    机器人其实每次都回，但状态没变时回复逐字相同（都是「地点：九黎寨 本地探索 0/3」），
    send_wait 用 `new != pre` 判断新回复 → 永远为假 → 每轮空转到超时，
    _step 静默 return，主循环接着再发。修法：幂等查询给 allow_stale。
    """

    def _mk(self):
        import tempfile

        cfg = type("Cfg", (), {"raw": {"mission": {"realms": ["巫界", "神界"]}},
                               "state_dir": tempfile.mkdtemp(prefix="idem_")})
        m = Mission(cfg)
        m._type = lambda text: None      # 不碰真实输入框
        return m

    def _clock(self, m):
        """虚拟时钟：send_wait 的 sleep/timeout 不真等，测试瞬间跑完。"""
        class Clock:
            def __init__(self):
                self.now = 0.0

            def time(self):
                return self.now

            def sleep(self, sec):
                self.now += sec

        clock = Clock()
        patcher = mock.patch.object(mission_mod, "time", clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        return clock

    def test_same_status_reply_is_reused(self):
        m = self._mk()
        self._clock(m)
        same = N("啊 巫界秘境界域：巫界•蛮荒巫域地点：【九黎寨】（06）本地探索：0/3")
        m.reply_blob = lambda: same
        out = m.send_wait("秘境", timeout=15, accept=_accept_status, allow_stale=True)
        self.assertIn("本地探索", out)
        self.assertTrue(any("状态没变" in ln for ln in m.logs))

    def test_same_battle_reply_still_ignored(self):
        # 战斗/探索不能复用上一场结果，默认行为保持不变
        m = self._mk()
        self._clock(m)
        m.reply_blob = lambda: N("敌方剩余:25609你的秘境气血:153360")
        out = m.send_wait("秘境#a", timeout=15, accept=_accept_battle)
        self.assertEqual(out, "")

    def test_changed_reply_returns_at_once(self):
        m = self._mk()
        self._clock(m)
        seq = iter([N("旧状态"), N("旧状态"), N("战斗胜利你击败了【乾天界主】")])
        m.reply_blob = lambda: next(seq, N("战斗胜利你击败了【乾天界主】"))
        out = m.send_wait("秘境", timeout=15, accept=lambda b: True)
        self.assertIn("战斗胜利", out)

    def test_step_moves_on_when_reply_repeats(self):
        """凌晨那场景的回放：同样的状态回复也要往前走（去探索），而不是空转。"""
        m = self._mk()
        self._clock(m)
        real = N("啊 巫界秘境界域：巫界•蛮荒巫域地点：【九黎寨】（06）本地探索：0/3坐骑速度：428")
        m.reply_blob = lambda: real
        hits = []
        m._sync_location = lambda loc, n: hits.append((loc, n))
        m._explore = lambda: hits.append("explore")
        m._sleep = lambda s: None
        m._step()
        self.assertIn("explore", hits)

    def test_empty_reply_streak_stops_after_limit(self):
        m = self._mk()
        m.no_halt_recovery = False  # 回退模式：验证旧「异常停机」行为
        m.send_wait = lambda *a, **k: ""
        for _ in range(m.max_empty_reply):
            m._step()
        self.assertTrue(m._finished)
        self.assertIn("读不到回复", m._error)
        self.assertIn("已停止（读不到秘境回复）", m._phase)
        self.assertEqual(m._finished_reason, "no_reply")

    def test_empty_streak_resets_after_good_reply(self):
        m = self._mk()
        m._empty_streak = m.max_empty_reply - 1
        m.send_wait = lambda *a, **k: N("界域：巫界地点：【九黎寨】（06）本地探索：0/3")
        m._explore = lambda: None
        m._sleep = lambda s: None
        m._step()
        self.assertEqual(m._empty_streak, 0)
        self.assertFalse(m._finished)


class TestTodayGain(unittest.TestCase):
    """2026-11-23 05:23 用户：「今日秘境 巫界」查探索程度、「今日秘境收益」查收益。

    用户原话是拿这两条指令问「是不是这段文本没识别」。状态页文本（截图原文）
    其实一直能解析，这里留回归样本，同时把两条查询接进秘境流程。
    """

    def _mk(self, **mission):
        import tempfile

        raw = {"route": [1], "realms": ["神界", "巫界"], "targets": [1, 3, 6],
               "zhenhun_all": True, "targets_only": True, "zhenfa_check": False}
        raw.update(mission)
        cfg = type("Cfg", (), {"raw": {"mission": raw},
                               "state_dir": tempfile.mkdtemp(prefix="gain_")})
        return Mission(cfg), cfg

    def test_status_screenshot_still_parsed(self):
        # 2026-11-23 05:13 用户截图原文（巫界·九黎寨 本地探索 0/3）
        blob = "".join(N(x) for x in [
            "@龙霸天", "🗺️ 巫界秘境", "界域：巫界·蛮荒巫域·上古祭天",
            "地点：【九黎寨】(06) ★★☆☆☆", "九黎寨篝火未熄，兽骨挂在檐下。",
            "本地探索：0/3", "坐骑速度：428", "境内无时限",
            "【前往#编号】【探索地点】【秘境地图】【离开秘境】",
        ])
        self.assertEqual(parse_realm(blob), "巫界")
        self.assertEqual(parse_location(blob), ("九黎寨", 6))
        self.assertEqual(parse_explores(blob), 0)
        self.assertTrue(_accept_status(blob))

    def test_today_progress_counts_points(self):
        blob = N("1.九黎寨【探索3次】2.龙渊【探索2次】3.黑风寨【探索0次】")
        self.assertEqual(today_progress(blob, 3),
                         {"points": 3, "done": 1, "explores": 5, "max_explores": 9})
        self.assertIsNone(today_progress(N("今日秘境 巫界 没有列表"), 3))

    def test_progress_desc_mentions_remaining(self):
        m, _ = self._mk()
        desc = m._progress_desc({"points": 20, "done": 8, "explores": 24,
                                 "max_explores": 60})
        self.assertIn("8/20", desc)
        self.assertIn("还差 12 点", desc)
        self.assertEqual(m._progress_desc(None), "读不到探索分布")

    def test_gain_parses_gold_exp_items(self):
        g = parse_gain(N("今日秘境收益 金币:120万 经验:8,888 龙纹水晶×3 万年雷木×12"))
        self.assertEqual(g["gold"], 1200000)
        self.assertEqual(g["exp"], 8888)
        self.assertEqual(g["items"], [["龙纹水晶", 3], ["万年雷木", 12]])
        s = gain_summary(g)
        self.assertIn("金币 1,200,000", s)
        self.assertIn("经验 8,888", s)
        self.assertIn("龙纹水晶×3", s)

    def test_gain_without_numbers_keeps_raw(self):
        g = parse_gain(N("今日秘境收益 巫界一片祥和"))
        self.assertIsNone(g["gold"])
        self.assertEqual(gain_summary(g), "今日秘境收益巫界一片祥和")

    def test_accept_gain_rejects_status_and_list(self):
        self.assertFalse(_accept_gain(N("地点：【九黎寨】（06）本地探索：0/3")))
        self.assertFalse(_accept_gain(N("1.九黎寨【探索3次】今日秘境 巫界")))
        self.assertTrue(_accept_gain(N("今日秘境收益 金币:100")))

    def test_whitelist_allows_both_commands(self):
        self.assertTrue(SAFE_RE.match("今日秘境收益"))
        self.assertTrue(SAFE_RE.match("今日秘境巫界"))
        self.assertTrue(SAFE_RE.match("今日秘境 巫界"))
        self.assertFalse(SAFE_RE.match("今日秘境收益 详细"))

    def test_read_gain_stores_in_state(self):
        m, _ = self._mk()
        m.send_wait = lambda *a, **k: N("今日秘境收益 金币:120万 经验:8,888 龙纹水晶×3")
        info = m._read_gain("离开巫界")
        self.assertEqual(info["gold"], 1200000)
        self.assertEqual(m.data["gain"]["tag"], "离开巫界")
        self.assertTrue(any("今日秘境收益" in l for l in m.logs))
        self.assertEqual(m.snapshot()["gain"]["gold"], 1200000)
        self.assertEqual(m.snapshot()["gain"]["summary"], info["summary"])

    def test_read_gain_without_reply_only_warns(self):
        m, _ = self._mk()
        m.send_wait = lambda *a, **k: ""
        self.assertIsNone(m._read_gain("离开巫界"))
        self.assertNotIn("gain", m.data)
        self.assertTrue(any("没读到回复" in l for l in m.logs))
        self.assertEqual(m._phase, "运行中")

    def test_today_read_refreshes_counts(self):
        m, _ = self._mk()
        m._running = True
        m.send_wait = lambda *a, **k: N("1.九黎寨【探索3次】2.龙渊【探索2次】")
        self.assertIsNotNone(m.read_today_now())
        p = m.today_progress_snapshot()
        self.assertEqual((p["points"], p["done"], p["explores"]), (2, 1, 5))
        self.assertTrue(any("已探索 1/2 点" in l for l in m.logs))

    def test_today_read_zero_stale_reply_keeps_counts(self):
        # 2026-12-12 用户报「秘境出错」：窗口没找到时读到消息区残留的别界 20 个 0，
        # 旧版直接把今天已探索的计数抹成 0；现在全 0 且本地已有记录时不落盘。
        m, _ = self._mk()
        m._running = True
        rs = m.realm_state()
        rs["counts"] = {1: 3, 2: 3, 3: 3}
        zero = "".join("%d.地点%d【探索0次】" % (i, i) for i in range(1, 21))
        m.send_wait = lambda *a, **k: N(zero)
        self.assertIsNone(m.read_today_now())
        self.assertEqual(rs["counts"], {1: 3, 2: 3, 3: 3})
        self.assertTrue(any("保留已记录计数" in l for l in m.logs))

    def test_leave_realm_queries_gain_then_zhenfa(self):
        m, _ = self._mk()
        calls = []
        m.send_wait = lambda *a, **k: ""
        m._sleep = lambda s: None
        m._read_gain = lambda tag="": calls.append(("gain", tag))
        m._check_zhenfa = lambda tag: calls.append(("zhenfa", tag))
        m._advance_realm = lambda reason: False
        m._leave_realm()
        self.assertEqual([c[0] for c in calls], ["gain", "zhenfa"])

    def test_all_realms_done_queries_gain(self):
        m, _ = self._mk()
        tags = []
        m._read_gain = lambda tag="": tags.append(tag)
        m._check_zhenfa = lambda tag: None
        m._stop_all_realms_done()
        self.assertEqual(tags, ["今日全部结束"])
        self.assertTrue(m._finished)


class TestNoHaltRecovery(unittest.TestCase):
    """2026-11-23 用户：异常不再停机，秘境内动作逐个试、靠状态推进自愈。

    用户选「逐个试到推进」+「全部停机都取消」：
    - 卡住时按 秘境→探索地点→接受任务→进入传送阵→挑战镇魂→秘境试炼 逐个试；
    - 试到能推进的状态就复位回正常流程；
    - 6 步全无进展就隔 recovery_gap 秒再来一轮，永不设 _finished；
    - 但「读不到就不买令」是防重复扣金币的正确性判断，任何模式都保留。
    """

    def _mk(self, **mission):
        import tempfile

        raw = {"realms": ["神界", "龙界"], "targets": [1, 3, 6]}
        raw.update(mission)
        cfg = type("Cfg", (), {"raw": {"mission": raw},
                               "state_dir": tempfile.mkdtemp(prefix="recovery_")})
        m = Mission(cfg)
        m._type = lambda text: None          # 不碰真实输入框
        m._sleep = lambda s: None            # 不真等
        m.logs = []
        m.log = lambda msg, level="info": m.logs.append(msg)
        return m

    def test_status_advanced(self):
        m = self._mk()
        self.assertTrue(m._status_advanced(N("界域:神界地点:【天门】(01)本地探索:0/4")))
        self.assertTrue(m._status_advanced(N("你当前不在秘境中")))
        self.assertTrue(m._status_advanced(N("界域:神界地点:【天门】(01)本地探索:1/4发现超远距传送阵，【进入传送阵】")))
        self.assertFalse(m._status_advanced(""))
        self.assertFalse(m._status_advanced(N("无关的世界boss结算消息")))

    def test_recovery_stops_on_first_advanced_status(self):
        m = self._mk()
        sent = []
        advanced = N("界域:神界地点:【天门】(01)本地探索:1/4")
        state = {"advance": False}

        def fake(text, timeout=15, accept=None, **kw):
            sent.append(text)
            if text.startswith("探索地点"):
                state["advance"] = True
                return ""
            if text == "秘境":
                return advanced if state["advance"] else ""  # 探索后状态推进
            return ""

        m.send_wait = fake
        delivered = []
        m._deliver_status = lambda b: delivered.append(b)
        self.assertTrue(m._recovery_cycle("测试"))
        # 秘境(空)→探索地点→秘境(推进) 即停；不会试到「接受任务」
        self.assertIn("探索地点", sent)
        self.assertNotIn("接受任务", sent)
        self.assertEqual(len(delivered), 1)
        self.assertFalse(m._finished)
        self.assertEqual(m._phase, "运行中")

    def test_recovery_cycles_all_actions_without_halting(self):
        m = self._mk()
        sent = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: (
            sent.append(text) or "")
        m._recovery_cycle("测试全试")
        # 6 个动作（第一个就是「秘境」）+ 每个动作后查一次状态 = 秘境出现 7 次
        self.assertEqual(sent.count("秘境"), 7)
        for cmd in ("探索地点", "接受任务", "进入传送阵", "挑战镇魂#1", "秘境试炼"):
            self.assertIn(cmd, sent)
        self.assertEqual(m._recovery_rounds, 1)
        self.assertFalse(m._finished)
        self.assertIsNone(m._error)
        self.assertTrue(any("不停机" in l for l in m.logs))

    def test_step_empty_reply_triggers_recovery_not_halt(self):
        m = self._mk()
        m.send_wait = lambda *a, **k: ""
        m._recovery_cycle = lambda reason: (m.logs.append("RECOVERY:" + reason) or True)
        for _ in range(m.max_empty_reply + 2):
            m._step()
        self.assertFalse(m._finished)
        self.assertTrue(any(l.startswith("RECOVERY:") for l in m.logs))

    def test_run_realm_fail_triggers_recovery_not_halt(self):
        m = self._mk()
        m._realm_fail_streak = m.max_realm_fail
        m._all_realms_done = lambda: False
        m._seed_counts = lambda: None
        calls = []

        def fake_recovery(reason):
            calls.append(reason)
            m._realm_fail_streak = 0          # 真实 _recovery_cycle 会复位计数
            m.stop_flag.set()                 # 停在下一轮循环判断处，避免测试里空转
            return True

        m._recovery_cycle = fake_recovery
        m.thread = None
        m._run()
        self.assertFalse(m._finished)
        self.assertEqual(len(calls), 1)
        self.assertEqual(m._running, False)

    def test_pass_fail_never_buys_and_no_error_in_recovery(self):
        m = self._mk(bag_check_command="背包#秘境")
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or ""
        m._enter_realm()
        # 背包#秘境读不到 → 本轮绝不买（防重复扣金币）
        self.assertTrue(all("金币购买" not in c for c in calls))
        self.assertIsNone(m._error)
        self.assertFalse(m._finished)

    def test_pass_fail_in_fallback_mode_still_halts(self):
        m = self._mk(no_halt_recovery=False, bag_check_command="背包#秘境")
        m.send_wait = lambda text, timeout=15, accept=None, **kw: ""
        m._enter_realm()
        self.assertIn("读不到", m._error or "")
        self.assertEqual(m._phase, "出错")

    def test_recovery_flag_defaults_on_in_real_config(self):
        from wxmacro.config import Config

        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.yaml")
        cfg = Config.load(path)
        self.assertTrue((cfg.raw.get("mission") or {}).get("no_halt_recovery") is not False)
        self.assertEqual((cfg.raw.get("mission") or {}).get("recovery_gap_sec"), 20)


class TestUnlimitedPassPurchase(unittest.TestCase):
    """2026-11-23 用户：背包#秘境能查有没有令，买令不设次数上限（一天进 6 界可能买多张）。"""

    def _mk(self, **mission):
        import tempfile

        raw = {"realms": ["神界", "龙界"],
               "bag_check_command": "背包#秘境",
               "buy_pass_command": "金币购买#33"}
        raw.update(mission)
        cfg = type("Cfg", (), {"raw": {"mission": raw},
                               "state_dir": tempfile.mkdtemp(prefix="unlim_")})
        m = Mission(cfg)
        m._type = lambda text: None
        m._sleep = lambda s: None
        m.logs = []
        m.log = lambda msg, level="info": m.logs.append(msg)
        return m

    def test_default_max_is_zero_unlimited(self):
        m = self._mk()
        self.assertEqual(m.pass_daily_max, 0)

    def test_can_buy_more_than_three_times(self):
        m = self._mk()
        m.data["pass_bought"] = {"day": time.strftime("%Y-%m-%d"), "count": 3}
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: (
            calls.append(text) or "购买成功，获得秘境通行令")
        self.assertTrue(m._buy_pass_once())
        self.assertTrue(m._buy_pass_once())
        self.assertTrue(m._buy_pass_once())
        # 从 3 张继续买，不受旧上限 3 拦截；台账累计到 6
        self.assertEqual(m.data["pass_bought"]["count"], 6)
        self.assertIsNone(m._error)
        self.assertEqual(calls.count("金币购买#33"), 3)

    def test_fallback_positive_max_still_caps(self):
        m = self._mk(pass_daily_max=2)
        m.data["pass_bought"] = {"day": time.strftime("%Y-%m-%d"), "count": 2}
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text)
        self.assertFalse(m._buy_pass_once())
        self.assertEqual(calls, [])
        self.assertIn("上限", " ".join(m.logs))

    def test_unreadable_reply_still_never_buys(self):
        """防重复扣费：读不到买令回复仍不买，和次数上限无关。"""
        m = self._mk()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or ""
        self.assertFalse(m._buy_pass_once())
        self.assertEqual(m.data["pass_bought"]["count"], 0)
        self.assertTrue(any("读不到" in l for l in m.logs))


class TestZhaixingPause(unittest.TestCase):
    """2026-11-26：摘星楼进行中秘境不发技能（同组技能冷却共用）。"""

    def test_fight_sends_nothing_when_tower_active(self):
        import tempfile

        class Cfg:
            raw = {"mission": {}}
            state_dir = tempfile.mkdtemp(prefix="mission-zx-")

        m = Mission(Cfg())
        m.stop_flag = mock.Mock()
        sent = []
        m.send_wait = lambda text, **kw: sent.append(text) or ""
        with mock.patch.object(mission_mod.scheduler, "zhaixing_active",
                               return_value={"floor": 3}):
            self.assertIsNone(m.fight())
        self.assertEqual(sent, [])              # 连「技能」面板都不发
        m.stop_flag.wait.assert_called_once()   # 可中断等待，避免主循环空转
        self.assertTrue(any("摘星楼" in l for l in m.logs))


class TestTurninTask(unittest.TestCase):
    """上交材料任务（用户 2026-11-26 神界秘境面板实测原文）。"""

    BLOB = N("""@龙霸天
🗺️ 神界秘境
界域：神界 · 九天神域·雷霆天宫
地点：【天罡战魂殿】（20） ★★★★★
本地探索：3/3
坐骑速度：428
境内无时限
【神兵使】上交百炼玄铁×30（0/30）
背包【百炼玄铁】95/30，发送【提交物品】上交；不够或不想做可【放弃任务】
完成后【提交物品】，或【放弃任务】
【提交物品】【放弃任务】【前往#编号】【探索地点】【秘境地图】【离开秘境】""")

    def test_submit_command_passes_safe_re(self):
        # 2026-11-26：白名单漏了「提交物品」会被 _type 直接拒绝发送
        self.assertTrue(SAFE_RE.match(N("提交物品")))
        self.assertFalse(SAFE_RE.match(N("放弃任务")))

    def test_parse_god_realm_panel(self):
        self.assertEqual(mission_mod.parse_turnin_task(self.BLOB),
                         {"item": "百炼玄铁", "need": 30, "have": 95})

    def test_menu_only_is_not_task(self):
        self.assertIsNone(mission_mod.parse_turnin_task(
            N("【提交物品】【放弃任务】【前往#编号】【探索地点】")))

    def test_submit_when_enough(self):
        m = _mk_mission2()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or N("任务完成，获得奖励")
        self.assertTrue(m._submit_turnin(self.BLOB))
        self.assertEqual(calls, ["提交物品"])

    def test_no_submit_when_short(self):
        m = _mk_mission2()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or ""
        self.assertFalse(m._submit_turnin(N("【神兵使】上交雷击木×50（0/50）背包【雷击木】12/50")))
        self.assertEqual(calls, [])          # 不够就保留任务，不发「放弃任务」

    def test_no_submit_when_bag_missing(self):
        m = _mk_mission2()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or ""
        self.assertFalse(m._submit_turnin(N("【神兵使】上交百炼玄铁×30（0/30）")))
        self.assertEqual(calls, [])          # 背包读不出宁可不提交

    def test_submit_once_per_ten_minutes(self):
        m = _mk_mission2()
        calls = []
        m.send_wait = lambda text, timeout=15, accept=None, **kw: calls.append(text) or N("任务完成")
        self.assertTrue(m._submit_turnin(self.BLOB))
        # 提示常驻：10 分钟内不重发，也不能吞掉主流程（要 False 才能继续探索/换点）
        self.assertFalse(m._submit_turnin(self.BLOB))
        self.assertEqual(calls, ["提交物品"])

    def test_deliver_status_submits_before_moving(self):
        # 面板里本地探索 3/3 已满，旧逻辑会直接前往下一个点；现在要先提交物品
        m = _mk_mission2()
        calls = []

        def fake(text, timeout=15, accept=None, **kw):
            calls.append(text)
            return N("任务完成，获得奖励")

        m.send_wait = fake
        m._deliver_status(self.BLOB)
        self.assertIn("提交物品", calls)


class TestSendChecksTargetGroup(unittest.TestCase):
    """2026-12-08 用户：发送前必须检验在不在目标群。

    秘境线程原来只校验不切群，切到别的会话后一直「会话校验失败」空转；
    现在走与定时任务相同的闸门：不在目标群就切回默认群再重验，切不过去
    仍然拒绝发送，绝不把指令发错群。
    """

    def _mk(self):
        import tempfile

        class Cfg:
            raw = {"mission": {}}
            state_dir = tempfile.mkdtemp(prefix="mission_target_")

        return Mission(Cfg())

    def test_type_switches_back_to_target_group(self):
        m = self._mk()
        with mock.patch.object(mission_mod.scheduler, "prepare",
                               return_value=(object(), "IMG", 1.0)), \
                mock.patch.object(mission_mod.scheduler, "_ensure_chat",
                                  return_value=({"title_text": "部落4~15本2群"},
                                                "IMG2")) as guard, \
                mock.patch.object(mission_mod.act, "type_into_composer") as typ:
            m._type("秘境")
        guard.assert_called_once()
        typ.assert_called_once_with(m.cfg, mock.ANY, 1.0, "秘境")

    def test_type_refuses_when_switch_fails(self):
        m = self._mk()
        err = mission_mod.safety.GuardError("标题区没命中目标会话")
        with mock.patch.object(mission_mod.scheduler, "prepare",
                               return_value=(object(), "IMG", 1.0)), \
                mock.patch.object(mission_mod.scheduler, "_ensure_chat",
                                  side_effect=err), \
                mock.patch.object(mission_mod.act, "type_into_composer") as typ:
            with self.assertRaises(mission_mod.safety.GuardError):
                m._type("秘境")
        typ.assert_not_called()


class TestClippedReplyScroll(unittest.TestCase):
    """2026-12-19：长面板顶部被顶出可视区（只读到页脚），send_wait 滚上去再读一次。"""

    def test_scrolled_reply_used_when_footer_only(self):
        import tempfile
        cfg = type("Cfg", (), {"raw": {"mission": {"realms": ["巫界"]}},
                               "state_dir": tempfile.mkdtemp(prefix="clip_")})
        m = Mission(cfg)
        m._type = lambda text: None

        class Clock:
            def __init__(self):
                self.now = 0.0

            def time(self):
                return self.now

            def sleep(self, sec):
                self.now += sec

        clock = Clock()
        full = N("巫界秘境界域:巫界·蛮荒巫域地点:【巫王墓】(17)本地探索:0/3")
        with mock.patch.object(mission_mod, "time", clock), \
             mock.patch.object(mission_mod.scheduler, "_note_group_reply"):
            m.reply_blob = lambda: N("【提交任务】【放弃任务】【前往#编号】【探索地点】【离开秘境】58")
            m._scrolled_reply_blob = lambda: full
            out = m.send_wait("秘境", timeout=15, accept=_accept_status, allow_stale=True)
        self.assertIn("本地探索", out)

    def test_wu_realm_new_page_parses(self):
        """2026-12-19 巫界秘境新排版（标题/副界域/任务行/空行）完整解析。"""
        page = N("""@好运气
🗺️ 巫界秘境
━━━━━━━━━━━━━━━━
界域：巫界 · 蛮荒巫域·上古祭天
地点：【天雷古道】（18） ★★★★☆
天雷古道一步一雷坑。
本地探索：3/3
坐骑速度：400
境内无时限
【天演童子】完成地点探索×5（1/5）

完成后【提交任务】，或【放弃任务】

【提交任务】【放弃任务】【前往#编号】【探索地点】【秘境地图】【离开秘境】
━━━━━━━━━━━━━━━━""")
        self.assertEqual(parse_realm(page), "巫界")
        self.assertEqual(parse_location(page), ("天雷古道", 18))
        self.assertEqual(parse_explores(page), 3)
        self.assertFalse(status_page_incomplete(page))
        self.assertIsNone(parse_task_progress(page))   # 1/5 未完成，不触发提交

    def test_partial_status_merged_by_scroll(self):
        """只读到下半段（本地探索3/3、无地点）→ 滚上去补读上半段后拼全。"""
        import tempfile
        cfg = type("Cfg", (), {"raw": {"mission": {"realms": ["巫界"]}},
                               "state_dir": tempfile.mkdtemp(prefix="clip_")})
        m = Mission(cfg)
        bottom = N("天雷古道一步一雷坑。本地探索：3/3坐骑速度：400境内无时限"
                   "【天演童子】完成地点探索×5（1/5）"
                   "【提交任务】【放弃任务】【前往#编号】【探索地点】【秘境地图】【离开秘境】")
        top = N("巫界秘境《》━界域：巫界 · 蛮荒巫域·上古祭天"
                "地点：【天雷古道】（18）★★★★☆")
        self.assertTrue(status_page_incomplete(bottom))
        self.assertTrue(status_page_incomplete(top))
        m._scrolled_reply_blob = lambda: top
        out = m._complete_status(bottom)
        self.assertEqual(parse_realm(out), "巫界")
        self.assertEqual(parse_location(out), ("天雷古道", 18))
        self.assertEqual(parse_explores(out), 3)
        self.assertFalse(status_page_incomplete(out))


if __name__ == "__main__":
    unittest.main()
