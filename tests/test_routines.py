import json
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wxmacro import capture, mission, safety, scheduler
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
  quiet_hours: []
forbidden: [寻宝boss, 扫荡摘星]
equip:
  batch_command: "批量免费一键升级{slots}"
  slots: [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]
zhenling: {}
zhenfa:
  upgrade_slots: [9, 10, 1]
zhaixing_tower: {}
paiwei:
  skill: a
  skills: [a, q, w, e]
  max_blows: 4
  daily_people: 5
worldboss:
  summon_min_sec: 1800
  attempt_min_sec: 600
  summon_max: 24
  summon_max_wait_sec: 1800
  skill_cd_sec: 600
zhengba:
  skills: [a, q, w, e]
tasks:
  - {name: boss_a, command: boss#a, interval_sec: 1800}
  - {name: off_task, command: 签到, at: ["08:05"], enabled: false}
  - {name: garden_care, command: 收获/除虫/一键种植, interval_sec: 14400, routine: garden}
  - {name: dungeon_loop, command: 副本, at: ["08:40"], routine: dungeon}
  - {name: daguai, command: 打怪, interval_sec: 1860, daily_max: 8}
  - {name: hehuan_mozhu, command: 合欢魔主, interval_sec: 2160, daily_max: 5, routine: hehuan}
  - {name: dungeon_close, command: 结束副本→双修, interval_sec: 600, routine: dungeon_close}
  - {name: equip_upgrade, command: 批量免费一键升级#1~#10, at: ["08:06"], routine: equip}
  - {name: zhenling_awaken, command: 装备, at: ["08:30"], routine: zhenling}
  - {name: zhenling_auto, command: 背包 阵灵→装备→一键觉醒, at: ["08:30"], routine: zhenling_auto}
  - {name: zhenfa_upgrade, command: 升级阵法#9/10/1, at: ["08:35"], routine: zhenfa}
  - {name: zhenfa_carve, command: 我的阵法, interval_sec: 600, routine: zhenfa_carve}
  - {name: xp_card, command: 状态→金币购买#22, at: ["08:25"], routine: xp_card}
  - {name: zhengba_a, command: 争霸技能→争霸#技能, interval_sec: 300, routine: zhengba}
  - {name: paiwei_challenge, command: 排位, at: ["09:30"], routine: paiwei}
  - {name: worldboss_loop, command: 世界boss, interval_sec: 300, ignore_quiet: true, routine: worldboss}
"""

# 游戏「状态」回复实测（2026-11-25）：副本探索中 / 双修中 / 当前未在副本中
STATUS_DUAL_11H = ("@龙霸天======我的状态======双修中(与【玩家255x】)持续时长11小时0分钟"
                   "当前血量:157770/157770开始时间:11/2507:00:00亲密度:247发送【结束双修】结算奖励")
STATUS_DUAL_13H = STATUS_DUAL_11H.replace("持续时长11小时0分钟", "持续时长13小时0分钟")
STATUS_DUNGEON_SHORT = ("@龙霸天======我的状态======k副本探索中持续时长1分钟"
                        "当前血量:157770/157770开始时间:11/2507:00:00打怪可用")
STATUS_DUNGEON_13H = STATUS_DUNGEON_SHORT.replace("持续时长1分钟", "持续时长13小时0分钟")
STATUS_NONE = ("@龙霸天======我的状态======当前血量:157770/157770当前未在副本中"
               "世界boss:今日已进攻3/24场双倍经验卡生效中(剩余133小时40分钟)")

# 实测回执（用户 2026-11-26）：旧副本没结束就发双修/进副本会被拦在这里
DD_BUSY_BLOB = "@龙霸天❌【龙霸天徒弟king】正在副本中，请先【结束副本】"

# 实测回复（2026-11-19 真实 OCR，含形近字与分行噪声）
ZHENFA_BLOB = (
    "八卦阵法 已激活：乾天阵•天罡破军 生效等级 1 定位：单体爆发 身上刻画： "
    "武器：刑天断首刃 乾•1级 头盔：祝融焚天冠 兑•1级 衣甲：女娲补天甲 离•1级 "
    "裤子：共工触山裤 震•1级 鞋子：夸父逐日鞋 巽 2级 手套：黄帝擒蚩手 坎•1级 "
    "项链：精卫衔石链 艮•1级 戒指：后羿射日戒 坤•1级 搜帝：应龙画江带 生门•2级 "
    "披风：羲和御日披 开门.2级"
)
ZHENFA_UNCARVED_BLOB = ZHENFA_BLOB.replace("项链：精卫衔石链 艮•1级",
                                            "项链：精卫衔石链 乾 未刻画")
# 2026-12-09 用户：先刻武器（面板第 1 件），刻完再查「我的阵法」才提示其他装备卦位
ZHENFA_WEAPON_UNCARVED_BLOB = (
    ZHENFA_BLOB.replace("武器：刑天断首刃 乾•1级", "武器：刑天断首刃 乾 未刻画")
               .replace("项链：精卫衔石链 艮•1级", "项链：精卫衔石链 艮 未刻画")
)
ZHENFA_CARVE_HINT = "❌ 【精卫衔石链】尚未刻画，请先【刻画#7#乾】"
# 2026-12-13 用户（飞龙在天）：这版「八卦阵法」面板只在「缺口」段给目标卦位，
# 「身上刻画」里未刻画的槽位不带卦位；旧解析整行跳过导致序号错位、误判全部刻完。
ZHENFA_GAP_BLOB = (
    "八卦阵法 未激活阵法被动（须按路线穿齐10件） 武器指向：乾天阵·天罡破军 缺口： "
    "· 头盔应为兑（当前未刻画） · 衣甲应为离（当前未刻画） · 裤子应为震（当前未刻画） "
    "· 鞋子应为巽（当前未刻画） · 手套应为坎（当前未刻画） · 项链应为艮（当前未刻画） "
    "· 戒指应为坤（当前未刻画） · 腰带应为生门（当前未刻画） · 披风应为开门（当前未刻画） "
    "身上刻画： 武器：刑天断首刃　乾·1级 头盔：祝融焚天冠　未刻画 "
    "衣甲：女娲补天甲　未刻画 裤子：共工触山裤　未刻画 鞋子：夸父逐日鞋　未刻画 "
    "手套：黄帝擒蚩手　未刻画 项链：精卫衔石链　未刻画 戒指：后羿射日戒　未刻画 "
    "腰带：应龙画江带　未刻画 披风：羲和御日披　未刻画 "
    "刻画#序号#乾　升级阵法#序号 完整套可【阵法转换#兑泽阵】（耗千变阵枢） 八阵被动：【阵法图鉴】"
)
QIANTIAN_BLOB = (
    "乾天阵．乾天界主 基础： 百炼玄铁 ×54 天金砂 ×92 乾纹石 x286 稀有： "
    "太白精金 ×15 天罡符骨 ×3 核心：天罡战魂 ×16 阵灵：天罡阵灵 ×4"
)
HEISHI_BLOB = (
    "［260804］混沌魂（195）322万 [401655] 乘黄魂 （16） 321万 "
    "［264360］应龙魂（598）320万 ［293430］毕方魂（265）320万 "
    "［940507」祷机魂（46） 310万"
)
ROLE_BLOB = (
    "【龙霸天】 编号：YCJ3A3 流派：神族 等级：105 经验：30.9223亿/60亿 "
    "生命：157770/157770 钻石：7288 金币：297425013 战力：445497"
)

# 2026-11-19 23:20 实测「排位」回复（20:00 已定榜，只显示前 20 名名字，无战力）
PAIWEI_SETTLED_BLOB = (
    "@sky每日排位i今日最终名次:第187名今日已结算,榜单将保留至明日明日0点后继续按此榜挑战;"
    "未上榜者发送【排位】登记将排在末位不今日最终排行(共881人)"
    "#1【鲸落】#2【羽】#3【玄宸】【sossos】#4#5【轩辕破天】#6【飞流】#7【妖月】"
    "#8【冰魄】#9【回回回回】#10【胤风】#11【白也】【龘龘】#12【猫的小狗】#13#14【沧尧】"
    "#15【崔巉】#16【紫月圣君】#17【赑屃】#18【孟川】#19【北凉王。】#20【静心】"
)

# 挑战期「排位」回复的预期形态：可挑战对象带战力（实测抓到前按此解析）
PAIWEI_CHALLENGE_BLOB = (
    "@sky当前名次:第187名可挑战对象(共20人)"
    "#167【张三丰】战力500123#168【李四】战力445000#169【王五】战力430000#170【赵六】战力555555"
)

# 2026-12-16 用户贴的真实排位战斗回执（输：第3刀被反击致死）
# 2026-12-17 用户贴的真实回执：说明上一轮其实打成功了（该名次已是我们自己）
PAIWEI_SELF_BLOB = "@龙霸天 ❌ 不能挑战自己"

PAIWEI_BATTLE_LOSE_BLOB = (
    "@龙霸天 ======战斗详情====== 『龙霸』🆚『屿🏝』 "
    "⚔『龙霸』对『屿🏝』发起了一招【伏魔掌】未命中目标（目标闪避）造成伤害[0] "
    "⚔第3刀：伤害0 💖防守方：298518/298518 "
    "⚔『屿🏝』对『龙霸』发起反击【符咒击】命中目标触发暴击💥造成伤害[508474] "
    "⚔第3刀·反击：伤害508474 💖进攻方：0/181775 "
    "💖你已阵亡，气血已自动回满 ======排位结果====== ❌失败！被防守方反击致死，"
    "防守方回满（298,518），排名不变"
)

# 2026-11-20 实测世界boss 回复（真实 OCR，含分行噪声）
BOSS_SUMMON_BLOB = (
    "【龙霸天】成功召唤出全域强敌【每日魔王】 等级参考:lv.105 "
    "boss生命:10000000/10000000 x物攻440 物防1 击杀奖励池:经验20000000(按伤害分配) "
    "本群今日剩余召唤:99/100 召唤冷却1小时;今日24:00前未击杀则boss消失 "
    "本群玩家可发送【boss#a】【boss#q/w/e】参与"
)
BOSS_ALIVE_BLOB = (
    "群内boss战进行中 【每日魔王】 生命:4868589/10000000 "
    "发送【boss#a】或【boss#q/w/e】参与"
)
BOSS_HIT_BLOB = (
    "【神威斩】造成 274970 点伤害！ 暴击！ 神族【君临天下】无视敌方 80% 双防御 "
    "敌人：9725030/10000000 你：157770/157770 你对BOSS 累计伤害：274970（100.0%）"
)
BOSS_KILL_BLOB = "你击杀了【每日魔王】！奖励已按伤害分配，boss已消失"
# 2026-12-15 实测击杀回执：用「被击败」「群内boss战已结束」，同一块里还有
# 「造成伤害」，旧逻辑判成 alive，boss 死后继续在原群空发技能被机器人拒。
BOSS_KILL_BEATEN_BLOB = (
    "@龙霸天【伏魔掌】造成652586点伤害!光暴击!佛教【六字箴言】暴击后伤害×145%"
    "(110%~200%)(652586点)【每日魔王】被击败!奖励池:经验20,000,000金币1,000,000"
    "—按伤害分配——【龙霸天】伤害100.0%(10,428,637)本群今日剩余召唤:95/100"
    "群内boss战已结束"
)
# 2026-11-23 用户截图：本群没召唤 boss 时发 boss#a/q 被机器人拒
BOSS_NOT_IN_GROUP_BLOB = (
    "@龙霸天 世界 BOSS 需在召唤它的群内战斗，请回到该群使用【boss#a】或【boss#q/w/e】"
)
BOSS_LUNHUI_BLOB = "轮回boss【××】战斗进行中，发送boss#a继续攻击"
# 2026-11-27：凌晨轮回boss流水线的战报播报，曾误判成 boss#a 转向轮回boss
BOSS_LUNHUI_REPORT_BLOB = (
    "@暖树如初【狐影刺】造成144790点伤害!暴击!【轮回boss-第2层荒野凶兽•獠牙巨狼】"
    "被击败!奖励池:经验480,000金币1,000,000宠物蛋×2—群内轮回boss战已结束"
)
SKILL_BOARD_BLOB = (
    "=====我的技能=====【神威斩】可用【天帝之怒】100/338"
    "【神恩浩荡】300/538【天道裁决】500/938【回血】可用【回"
)
MISSION_STATUS_BLOB = "本地探索:0/3 坐骑速度:428 境内无时限 【五行道人】采集破阵石×20(0/20)"


def equip_blob(entries):
    """按实测格式拼「装备」回复：entries = [(slot, stat, progress%)]。"""
    parts = ["======当前装备======"]
    for slot, stat, prog in entries:
        parts.append("【%d】【装备名】等级lv.105(%s)lv.2强化lv.10天罡阵灵%d%%" % (slot, stat, prog))
    parts.append("======指令提示======升级#序号强化#序号")
    return "".join(parts)


class TestParsers(unittest.TestCase):
    def test_parse_zhenfa(self):
        out = scheduler.parse_zhenfa(ZHENFA_BLOB)
        self.assertEqual(out["set"], "乾天阵•天罡破军")
        self.assertEqual(out["set_level"], 1)
        levels = {p["mark"]: p["level"] for p in out["pieces"]}
        self.assertEqual(len(out["pieces"]), 10)
        self.assertEqual(levels, {
            "乾": 1, "兑": 1, "离": 1, "震": 1, "巽": 2,
            "坎": 1, "艮": 1, "坤": 1, "生门": 2, "开门": 2,
        })

    def test_parse_zhenfa_adds_slot_and_carved(self):
        pieces = scheduler.parse_zhenfa(ZHENFA_BLOB)["pieces"]
        self.assertEqual([p["slot"] for p in pieces], list(range(1, 11)))
        self.assertTrue(all(p["carved"] for p in pieces))

    def test_parse_zhenfa_marks_uncarved_piece(self):
        pieces = scheduler.parse_zhenfa(ZHENFA_UNCARVED_BLOB)["pieces"]
        self.assertEqual(len(pieces), 10)
        p = pieces[6]
        self.assertEqual(p["slot"], 7)
        self.assertEqual(p["name"], "精卫衔石链")
        self.assertEqual(p["mark"], "乾")

    def test_parse_zhenfa_slots_by_label_when_uncarved_has_no_mark(self):
        """2026-12-13：未刻画行不带卦位时仍按槽位标签定位，序号不能错位。"""
        pieces = scheduler.parse_zhenfa(ZHENFA_GAP_BLOB)["pieces"]
        self.assertEqual([p["slot"] for p in pieces], list(range(1, 11)))
        self.assertEqual(pieces[0]["name"], "刑天断首刃")
        self.assertTrue(pieces[0]["carved"])
        self.assertEqual(pieces[0]["level"], 1)
        self.assertFalse(pieces[1]["carved"])
        self.assertEqual(pieces[1]["name"], "祝融焚天冠")
        self.assertFalse(any(p["carved"] for p in pieces[1:]))

    def test_parse_zhenfa_gaps(self):
        gaps = scheduler.parse_zhenfa_gaps(ZHENFA_GAP_BLOB)
        self.assertEqual([g["slot"] for g in gaps], list(range(2, 11)))
        self.assertEqual([g["mark"] for g in gaps],
                         ["兑", "离", "震", "巽", "坎", "艮", "坤", "生门", "开门"])
        self.assertEqual(scheduler.parse_zhenfa_gaps(ZHENFA_BLOB), [])

    def test_parse_zhenfa_carve_hint(self):
        self.assertEqual(
            scheduler.parse_zhenfa_carve_hint(ZHENFA_CARVE_HINT),
            {"slot": 7, "mark": "乾"},
        )

    def test_parse_zhenfa_carve_hint_rejects_unknown_mark(self):
        self.assertIsNone(scheduler.parse_zhenfa_carve_hint(
            "❌ 【精卫衔石链】尚未刻画，请先【刻画#7#邪】"))

    def test_parse_zhenfa_empty(self):
        self.assertEqual(scheduler.parse_zhenfa(""), {"pieces": []})

    def test_parse_qiantian(self):
        sec = scheduler.parse_qiantian(QIANTIAN_BLOB)["sections"]
        self.assertEqual(sec["基础"], {"百炼玄铁": 54, "天金砂": 92, "乾纹石": 286})
        self.assertEqual(sec["稀有"], {"太白精金": 15, "天罡符骨": 3})
        self.assertEqual(sec["核心"], {"天罡战魂": 16})
        self.assertEqual(sec["阵灵"], {"天罡阵灵": 4})

    def test_parse_heishi(self):
        offers = scheduler.parse_heishi(HEISHI_BLOB)
        first = offers[0]
        self.assertEqual(first, {"id": "260804", "item": "混沌魂", "qty": 195, "price_wan": 322})
        # 分行噪声不影响编号在前、名字在后的单
        self.assertEqual(offers[1], {"id": "401655", "item": "乘黄魂", "qty": 16, "price_wan": 321})
        self.assertEqual(offers[2]["item"], "应龙魂")

    def test_parse_role(self):
        out = scheduler.parse_role(ROLE_BLOB)
        self.assertEqual(out["level"], 105)
        self.assertEqual(out["gold"], 297425013)
        self.assertEqual(out["power"], 445497)
        self.assertAlmostEqual(out["exp"], 30.9223)

    def test_parse_role_prefers_your_level_over_recommend(self):
        # 2026-12-03：「进入副本」回执同时含「推荐等级:101~110」「你的等级:106」，
        # 旧正则先命中推荐等级 → 106 级被读成 101 级（110 级会少一层）。
        blob = "@丙戌黄钟義进入副本【炎魔领域】推荐等级:101~110你的等级:106经验倍率:4.6x"
        self.assertEqual(scheduler.parse_role(blob)["level"], 106)
        self.assertEqual(scheduler._dd_level_from_blob(blob), (106, 10))
        # 只有推荐区间时按区间下限推层：101~110 → 第 10 层
        self.assertEqual(scheduler._dd_level_from_blob("推荐等级:101~110"), (0, 10))
        # 2026-12-19 新回执：拒绝里直接给「应该进入副本#10」和「等级都102了」
        hint = "❌ 该副本对你来说太简单了，请挑战更高层数，目前等级都102了，应该进入副本#10"
        self.assertEqual(scheduler._dd_level_from_blob(hint), (102, 10))

    def test_parse_role_emoji_layout_reply(self):
        # 2026-12-19 飞龙在天2 角色回执：emoji 分行排版，102 级 → 副本层数 102//10=10。
        blob = ("@飞龙在天\n🎮 【飞龙在天2】\n━━━━━━━━━━━━━━━━\n"
                "🆔 编号：2ZGTRW\n🏯 流派：佛教　🚻 女\n⭐ 等级：102\n"
                "✨ 经验：25.5225亿/30亿\n❤️ 生命：62155/62155\n"
                "💰 金币：132186834　💎 钻石：7000\n⚡ 战力：216181\n"
                "━━━━━━━━━━━━━━━━")
        role = scheduler.parse_role(blob)
        self.assertEqual(role["level"], 102)
        self.assertEqual(role["gold"], 132186834)
        self.assertEqual(role["power"], 216181)
        self.assertEqual(role["exp"], 25.5225)
        self.assertEqual(role["exp_max"], 30.0)
        self.assertEqual(max(1, min(20, role["level"] // 10)), 10)
        # OCR 读丢冒号也要能读等级
        self.assertEqual(scheduler.parse_role("⭐ 等级 102")["level"], 102)

    def test_parse_equip(self):
        # 实测格式（2026-11-19 真实 OCR）：阵灵名+觉醒进度% 跟在强化后面
        blob = (
            "======当前装备======【1】×【刑天断首刃】等级lv.105(攻击)lv.2强化lv.54a天罡阵灵53%"
            "【2】【祝融焚天冠】等级lv.105(法防)lv.o泽海阵灵58%强化lv.18"
            "【9】【应龙画江带】x等级lv.105(闪避)lv.2强化lv.42万象阵灵67%"
            "【10】【羲和御日披】等级lv.105(生命)lv.o破界阵灵78%强化lv.44a"
            "======指令提示======升级#序号强化#序号"
        )
        pieces = scheduler.parse_equip(blob)
        by_slot = {p["slot"]: p for p in pieces}
        self.assertEqual(len(pieces), 4)
        self.assertEqual(by_slot[1]["stat"], "攻击")
        self.assertEqual(by_slot[1]["progress"], 53)
        self.assertEqual(by_slot[9], {"slot": 9, "stat": "闪避", "spirit": "万象阵灵", "progress": 67})
        self.assertEqual(by_slot[10]["progress"], 78)
        self.assertEqual(by_slot[2]["spirit"], "泽海阵灵")
        self.assertEqual(by_slot[2]["progress"], 58)

    def test_parse_bag_strengthen_stones_and_allocate(self):
        self.assertEqual(scheduler.parse_bag_strengthen_stones("[23]专属强化石(17)"), 17)
        self.assertEqual(scheduler.parse_bag_strengthen_stones(
            "[11]强化石(7) [19】专属强化石(3) 背包已使用72/130"), 3)
        self.assertEqual(scheduler.parse_bag_strengthen_stones("专属强化石×25"), 25)
        self.assertEqual(scheduler.parse_bag_strengthen_stones("背包 强化石(8)"), 0)
        self.assertEqual(scheduler.parse_bag_strengthen_stones("背包里没有强化石"), 0)
        self.assertIsNone(scheduler.parse_bag_strengthen_stones("专属强化石数量未知"))
        self.assertIsNone(scheduler.parse_bag_strengthen_stones(""))
        # 强化失败回执不能当背包回复：「所需道具」的数量不是持有量
        self.assertIsNone(scheduler.parse_bag_strengthen_stones(
            "【后羿射日戒】专属一键强化 0/3 次 成功 0，失败 0；消耗专属强化石 0 颗\n"
            "⚠️ 专属强化石数量不足，强化失败！\n"
            "所需道具：专属强化石×54\n背包持有：专属强化石×3"))
        self.assertEqual(scheduler.allocate_strengthen_counts(25, [1, 10, 3]),
                         [(1, 9), (10, 8), (3, 8)])
        self.assertEqual(scheduler.allocate_strengthen_counts(2, [1, 10, 3]),
                         [(1, 1), (10, 1)])
        self.assertEqual(scheduler.allocate_strengthen_counts(0, [1, 10, 3]), [])

    def test_parse_bag_spirits(self):
        blob = ("@sky========[113]天罡阵灵(25)[114]泽海阵灵×21"
                "[115]万象阵灵(19)[116]破界阵灵(30)========⚠️背包已使用100/210")
        self.assertEqual(scheduler.parse_bag_spirits(blob), {
            "天罡阵灵": 25, "泽海阵灵": 21, "万象阵灵": 19, "破界阵灵": 30,
        })
        self.assertEqual(scheduler.parse_bag_spirits("背包 阵灵(25万金币)"), {})
        self.assertEqual(scheduler.parse_bag_spirits("天罡阵灵53%泽海阵灵58%"), {})
        self.assertEqual(scheduler.parse_bag_spirits("背包里没有阵灵"), {})
        self.assertEqual(scheduler.parse_bag_spirits(""), {})

    def test_parse_paiwei_settled(self):
        out = scheduler.parse_paiwei(PAIWEI_SETTLED_BLOB)
        self.assertEqual(out["rank"], 187)
        self.assertTrue(out["settled"])
        self.assertEqual(out["targets"][0], {"rank": 1, "name": "鲸落"})
        names = [t["name"] for t in out["targets"]]
        self.assertIn("轩辕破天", names)
        self.assertIn("静心", names)
        self.assertTrue(all("power" not in t for t in out["targets"]))

    def test_parse_paiwei_challenge_with_power(self):
        out = scheduler.parse_paiwei(PAIWEI_CHALLENGE_BLOB)
        self.assertEqual(out["rank"], 187)
        self.assertFalse(out["settled"])
        self.assertEqual(out["targets"][0], {"rank": 167, "name": "张三丰", "power": 500123})
        self.assertEqual(out["targets"][3], {"rank": 170, "name": "赵六", "power": 555555})

    def test_parse_paiwei_no_rank(self):
        out = scheduler.parse_paiwei("可挑战对象#167【张三丰】战力500123")
        self.assertIsNone(out["rank"])
        self.assertEqual(out["targets"][0]["power"], 500123)

    def test_parse_paiwei_real_challenge_board(self):
        # 2026-12-16 实测：名次后面没有「名」字，战力前面是 🔥
        blob = ("======我的排位======🏆名次：207💖血量：181775.00"
                "⚔可选：第187–206名挑战（前方最多20名）"
                "#187 【安琪】🔥608457#194 【鲲之】🔥576612")
        out = scheduler.parse_paiwei(blob)
        self.assertEqual(out["rank"], 207)
        self.assertEqual(out["blood"], 181775)
        self.assertFalse(out["settled"])
        self.assertEqual(out["targets"][0],
                         {"rank": 187, "name": "安琪", "power": 608457})
        self.assertEqual(out["targets"][1]["power"], 576612)

    def test_classify_paiwei_reply(self):
        self.assertEqual(scheduler.classify_paiwei_reply(""), "unknown")
        self.assertEqual(scheduler.classify_paiwei_reply("你击败了【王五】，排名上升至第169名"), "win")
        self.assertEqual(scheduler.classify_paiwei_reply("你被反击击败，阵亡"), "lose")
        self.assertEqual(scheduler.classify_paiwei_reply("双方难分胜负，可更换挑战目标"), "undecided")
        self.assertEqual(scheduler.classify_paiwei_reply("阵法被动触发"), "unknown")

    def test_classify_boss_status(self):
        self.assertEqual(scheduler.classify_boss_status(""), None)
        # 召唤成功（含「击杀奖励池」「消失」字样也不能误判 dead）
        self.assertEqual(scheduler.classify_boss_status(BOSS_SUMMON_BLOB), "alive")
        self.assertEqual(scheduler.classify_boss_status(BOSS_ALIVE_BLOB), "alive")
        self.assertEqual(scheduler.classify_boss_status("【每日魔王】已被击杀，30分钟后可再次召唤"), "dead")
        self.assertEqual(scheduler.classify_boss_status("召唤冷却中，请稍后再来"), "dead")
        # 非 boss 战内容（如秘境状态被 OCR 顶到）读不出状态
        self.assertEqual(scheduler.classify_boss_status(MISSION_STATUS_BLOB), None)

    def test_parse_boss_hit(self):
        self.assertEqual(scheduler.parse_boss_hit(""), None)
        hit = scheduler.parse_boss_hit(BOSS_HIT_BLOB)
        self.assertEqual(hit, {"status": "alive", "hp": 9725030, "hp_max": 10000000})
        self.assertEqual(scheduler.parse_boss_hit(BOSS_KILL_BLOB), {"status": "dead"})
        # 2026-12-15：击杀回执混着「造成伤害」，必须仍判 dead（否则空发技能被拒）
        self.assertEqual(scheduler.parse_boss_hit(BOSS_KILL_BEATEN_BLOB), {"status": "dead"})
        # 2026-11-27：轮回boss 与 worldboss 是独立任务，任何轮回boss文字都不
        # 判 lunhui、不触发红线（战斗进行中 和 战报播报 都返回 None）。
        self.assertIsNone(scheduler.parse_boss_hit(BOSS_LUNHUI_BLOB))
        self.assertIsNone(scheduler.parse_boss_hit(BOSS_LUNHUI_REPORT_BLOB))
        # boss 已死时 boss#a 没有 boss 战回复（读到别的消息文本）
        self.assertIsNone(scheduler.parse_boss_hit(MISSION_STATUS_BLOB))

    def test_parse_zhaixing_tower_need_enter(self):
        # 2026-11-27 用户截图（@好运气）：技能被回「上一层已通关，请先进入第5层」。
        # 「第5层」是目标层、不是已通关层 → need_enter=True，floor=5；调用方
        # 据此重发进入指令而不是走 cleared 分支 +1 成 6。
        blob = ("@好运气 ❌上一层已通关，请先发送【进入#摘星楼】挑战第5层"
                "（每层须先进入再发送【摘星#技能】）")
        info = scheduler.parse_zhaixing_tower(blob)
        self.assertTrue(info["need_enter"])
        self.assertEqual(info["floor"], 5)
        # 这条含「通关」也会命中 cleared，但调用方 need_enter 分支优先，
        # 不会再 +1；这里只验证解析层把两种语义分开。
        normal = scheduler.parse_zhaixing_tower("@龙霸天 第4层通关，进入下一层")
        self.assertTrue(normal["cleared"])
        self.assertFalse(normal["need_enter"])
        self.assertEqual(normal["floor"], 4)

    def test_parse_zhaixing_tower_real_enter_blob(self):
        # 2026-11-30 00:14 真实回执：进场成功是「摘星楼•1层|•枉死山魈【进入战斗】…
        # 今日已挑战:1/50层发送【摘星#技能】开战」。此前两个 bug 叠加——
        # 「今日已挑战:1/50层」被 ended 的「今日已」误判成已结束、层数格式
        # 「摘星楼•N层」解析不出（只认「第N层」）→ floor=null+ended=True，
        # 当天被误判弃疗，技能一发没发白耗 1 个摘星令。
        real = ("@龙霸天摘星楼•1层|•枉死山魈【进入战斗】灰蒙蒙的轮回第一层瘴雾翻涌,"
                "山魈利爪裹挟阴风朝你猛扑而来!防守方120,000/120,000消耗摘星令:1(剩余5)"
                "今日已挑战:1/50层发送【摘星#技能】开战")
        info = scheduler.parse_zhaixing_tower(real)
        self.assertEqual(info["floor"], 1)     # 「摘星楼•1层」格式
        self.assertFalse(info["ended"])        # 进度≠已结束
        self.assertFalse(info["died"])         # boss 名「枉死山魈」不是阵亡
        self.assertTrue(info["token_short"] is False)
        # 真正的「已结束」仍要判对（含「今日挑战已结束」无在场特征）
        done = scheduler.parse_zhaixing_tower(
            "当前进度:今日挑战已结束(曾阵亡/退出),不可进下一层或从第1层重开")
        self.assertTrue(done["ended"])

    def test_parse_zhaixing_tower_floor_dot_and_no_separator(self):
        # 2026-12-09 实测台账：OCR 把「摘星楼•N层」识成「摘星楼.N层」（•→句点）
        # 或干脆丢分隔符成「摘星楼N层」，此前都解析不到 floor，导致本地层数卡在
        # 旧值、真实已爬到更高层却没同步。三种分隔形态都要能取出层数。
        for blob, want in [
            ("@龙霸天摘星楼.2层|•尸骨刑天残兵【进入战斗】", 2),   # 句点分隔
            ("@龙霸天摘星楼6层|•不周石灵巨灵【进入战斗】", 6),     # 无分隔符
            ("@龙霸天摘星楼•4层|•玄铁镇山甲卫【进入战斗】", 4),    # 原有 • 分隔
            ("摘星楼·3层boss", 3),                                 # 中点分隔
        ]:
            self.assertEqual(scheduler.parse_zhaixing_tower(blob)["floor"], want,
                             msg=blob)
        # 「第N层」仍优先：含「挑战第5层」时 floor=5（目标层），不被后面格式覆盖
        self.assertEqual(scheduler.parse_zhaixing_tower(
            "@龙霸天x上一层已通关,请先发送【进入#摘星楼】挑战第5层")["floor"], 5)

    def test_parse_zhaixing_progress_death(self):
        # 2026-11-27 用户要求：发「今日摘星」看今天有没有阵亡、死在哪层，
        # 死过就不能进下一层。实测回执（2026-11-26 台账原文）：
        real = ("@龙霸天今日摘星开始时间:2026-11-2604:35:02今日挑战层数:8/50"
                "历史最高通关:第8层今日可扫最高:第7层"
                "当前进度:今日挑战已结束(曾阵亡/退出),不可进下一层或从第1层重开"
                "轮回石额度:0/2(每层消耗10)")
        p = scheduler.parse_zhaixing_progress(real)
        self.assertEqual(p["today_floor"], 8)   # 死在第 8 层
        self.assertTrue(p["died"])               # 曾阵亡
        self.assertTrue(p["blocked_next"])       # 不可进下一层
        self.assertEqual(p["quota"], 0)
        # 未阵亡的回执：不能误判死亡，照常爬塔
        alive = scheduler.parse_zhaixing_progress(
            "@龙霸天今日挑战层数:3/50当前进度:挑战中轮回石额度:50/100")
        self.assertEqual(alive["today_floor"], 3)
        self.assertFalse(alive["died"])
        self.assertFalse(alive["blocked_next"])
        # 「退出」导致的结束：died=False 但 blocked_next=True（当日同样不进层）
        quit_blob = "今日挑战层数:5/50当前进度:今日挑战已结束(退出),不可进下一层"
        q = scheduler.parse_zhaixing_progress(quit_blob)
        self.assertFalse(q["died"])
        self.assertTrue(q["blocked_next"])

    def test_parse_zhaixing_progress_in_battle(self):
        # 2026-12-04 实测（zhaixing.jsonl）：玩家手动/上一轮留下的进度，
        # 今日摘星显示「当前进度:第7层(战斗中)」→ 应识别为已在战斗中，
        # _run_zhaixing_tower 据此跳过重复「进入」、用 current_floor 填当前层。
        real = ("@龙霸天今日摘星开始时间:2026-12-0400:09:06今日挑战层数:7/50"
                "历史最高通关:第9层今日可扫最高:第8层"
                "当前进度:第7层(战斗中)轮回石额度:0/0(每层消耗10)")
        p = scheduler.parse_zhaixing_progress(real)
        self.assertTrue(p["in_battle"])
        self.assertEqual(p["current_floor"], 7)
        self.assertEqual(p["today_floor"], 7)
        self.assertFalse(p["died"])
        self.assertFalse(p["blocked_next"])
        # 「挑战中」不带「第N层(战斗中)」→ 不能误判为已在战斗中
        alive = scheduler.parse_zhaixing_progress(
            "@龙霸天今日挑战层数:3/50当前进度:挑战中轮回石额度:50/100")
        self.assertFalse(alive.get("in_battle"))
        # 已结束的回执 → 不能误判 in_battle
        done = scheduler.parse_zhaixing_progress(
            "@龙霸天今日挑战层数:8/50当前进度:今日挑战已结束(曾阵亡/退出),不可进下一层")
        self.assertFalse(done.get("in_battle"))
        self.assertTrue(done["blocked_next"])

    def test_parse_boss_not_in_group(self):
        # 2026-11-23 用户截图：本群没 boss 时攻击被拒 → 要自己发世界boss召唤
        self.assertTrue(scheduler.parse_boss_not_in_group(BOSS_NOT_IN_GROUP_BLOB))
        self.assertTrue(scheduler.parse_boss_not_in_group(
            "世界BOSS需在召唤它的群内战斗,请回到该群使用【boss#a】"))
        # 正常 boss 战/召唤回复不能误判
        self.assertFalse(scheduler.parse_boss_not_in_group(BOSS_HIT_BLOB))
        self.assertFalse(scheduler.parse_boss_not_in_group(BOSS_SUMMON_BLOB))
        self.assertFalse(scheduler.parse_boss_not_in_group(""))
        self.assertFalse(scheduler.parse_boss_not_in_group(MISSION_STATUS_BLOB))

    def test_parse_skill_board(self):
        self.assertEqual(scheduler.parse_skill_board(""), {})
        # 实测面板：数字是技能数值不是冷却，面板上列出的技能都能放（用户 2026-11-20）
        ready = scheduler.parse_skill_board(SKILL_BOARD_BLOB)
        self.assertEqual(ready, {"a": True, "q": True, "w": True, "e": True})
        ready = scheduler.parse_skill_board("【天帝之怒】可用【神威斩】可用")
        self.assertTrue(ready["q"])
        self.assertTrue(ready["a"])
        ready = scheduler.parse_skill_board("【神恩浩荡】300/538【天道裁决】500/938")
        self.assertTrue(ready["w"])
        self.assertTrue(ready["e"])
        # 数字反序（Y<X，OCR 噪声/冷却形态）保守判不能放
        ready = scheduler.parse_skill_board("【天帝之怒】338/100【神恩浩荡】538/300")
        self.assertFalse(ready["q"])
        self.assertFalse(ready["w"])
        # 面板里没出现的技能=未知，按能放处理（2026-12-04：不能只剩 a 可发）
        ready = scheduler.parse_skill_board("【神威斩】可用【回血】可用")
        self.assertEqual(ready, {"a": True, "q": True, "w": True, "e": True})

    def test_parse_skill_board_cd_format(self):
        """2026-11-23：技能带 cd:HH:MM:SS = 冷却中不可用；到点/可用 = 能放。"""
        # 墙钟 00:30:00：cd:00:26:44 已过=可用，cd:00:31:00 未到=不可用
        now = datetime(2026, 11, 23, 0, 30, 0).timestamp()
        blob = ("=====我的技能=====【神威斩】cd:00:26:44【天帝之怒】cd:00:31:00"
                "【神恩浩荡】可用【天道裁决】cd:00:27:12")
        ready = scheduler.parse_skill_board(blob, now=now)
        self.assertTrue(ready["a"])      # cd 时间已过
        self.assertFalse(ready["q"])     # cd 未到
        self.assertTrue(ready["w"])      # 可用
        self.assertTrue(ready["e"])      # cd 时间已过
        # 面板里常见的一个技能「可用」紧跟另一个技能的 cd，不能被前一个吞掉
        blob2 = "【天帝之怒】可用【神恩浩荡】cd:23:59:59"
        ready2 = scheduler.parse_skill_board(blob2, now=now)
        self.assertTrue(ready2["q"])
        self.assertFalse(ready2["w"])

    def test_reply_skill_cooling(self):
        """技能回复 CD 字样识别（用户 2026-11-23：有 CD 字样=不可用）。"""
        self.assertTrue(scheduler._reply_skill_cooling("【神威斩】cd:00:26:44"))
        self.assertTrue(scheduler._reply_skill_cooling("技能冷却中，还需等待"))
        self.assertTrue(scheduler._reply_skill_cooling("该技能 CD"))
        # 真打出伤害即使附带面板 cd 行也不算冷却
        self.assertFalse(scheduler._reply_skill_cooling("你施展【神威斩】造成24521点伤害【神威斩】cd:00:26:44"))
        self.assertFalse(scheduler._reply_skill_cooling("合欢#a 造成了伤害"))
        self.assertFalse(scheduler._reply_skill_cooling(""))

    def test_parse_hp(self):
        self.assertIsNone(scheduler.parse_hp(""))
        self.assertIsNone(scheduler.parse_hp("状态回复 界面加载中"))
        self.assertEqual(scheduler.parse_hp("生命：157770/157770"), (157770, 157770))
        self.assertEqual(scheduler.parse_hp("血量:40000/100000"), (40000, 100000))
        self.assertEqual(scheduler.parse_hp("气血 8000／16000"), (8000, 16000))
        self.assertEqual(scheduler.parse_hp("当前HP:123/456 回血冷却中"), (123, 456))

    def test_parse_heal_cd_at(self):
        # 2026-11-27 截图：回血成功回执带「技能冷却：07:29:00」，是墙钟不是倒计时
        import datetime as dt
        now = dt.datetime(2026, 11, 27, 7, 26, 0).timestamp()
        got = scheduler.parse_heal_cd_at("✅ 回血成功162770/162770 技能冷却：07:29:00", now=now)
        self.assertEqual(dt.datetime.fromtimestamp(got), dt.datetime(2026, 11, 27, 7, 29, 0))
        # 已过去的时间顺延到明天（昨天/上午的到点不能当成刚刚）
        got = scheduler.parse_heal_cd_at("回血成功 技能冷却:06:00:00", now=now)
        self.assertEqual(dt.datetime.fromtimestamp(got), dt.datetime(2026, 11, 28, 6, 0, 0))
        self.assertIsNone(scheduler.parse_heal_cd_at(""))
        self.assertIsNone(scheduler.parse_heal_cd_at("回血成功162770/162770"))
        self.assertIsNone(scheduler.parse_heal_cd_at("技能冷却：99:99:99"))

    def test_parse_xp_left(self):
        # 实测格式：双倍经验卡生效中(剩余113小时21分钟)
        self.assertEqual(scheduler.parse_xp_left("双倍经验卡生效中(剩余113小时21分钟)"), 113 * 60 + 21)
        self.assertEqual(scheduler.parse_xp_left("双倍经验卡 生效中 (剩余 5 小时)"), 300)
        self.assertEqual(scheduler.parse_xp_left("剩余59分钟"), 59)
        self.assertEqual(scheduler.parse_xp_left("剩余3天4小时"), 3 * 1440 + 240)
        self.assertEqual(scheduler.parse_xp_left("剩余0小时0分钟"), 0)
        self.assertIsNone(scheduler.parse_xp_left(""))
        self.assertIsNone(scheduler.parse_xp_left("当前血量:42685/157770 打怪冷19分58秒"))

    def test_parse_zhengba_board(self):
        # cd 是墙钟时间：过去=就绪，未来=冷却中；「可用」=无冷却
        now = time.time()
        board = zhengba_board(delta_a=-60, delta_q=120, delta_w=240, delta_e=360)
        ready, nxt_ts = scheduler.parse_zhengba_board(board, now)
        self.assertEqual(ready, {"a": True})
        self.assertAlmostEqual(nxt_ts, now + 120, delta=5)
        board = zhengba_board(delta_a=-60, delta_q=-30, delta_w=30, delta_e=60)
        ready, nxt_ts = scheduler.parse_zhengba_board(board, now)
        self.assertEqual(set(ready), {"a", "q"})
        self.assertAlmostEqual(nxt_ts, now + 30, delta=5)
        board = zhengba_board(avail=("a", "e"), delta_q=120, delta_w=240)
        ready, _ = scheduler.parse_zhengba_board(board, now)
        self.assertEqual(set(ready), {"a", "e"})
        self.assertEqual(scheduler.parse_zhengba_board(""), ({}, None))
        self.assertEqual(scheduler.parse_zhengba_board("界面加载中"), ({}, None))

    def test_parse_support_reply(self):
        self.assertIsNone(scheduler.parse_support_reply(""))
        self.assertEqual(scheduler.parse_support_reply("你本轮尚未应援"), "unsupported")
        self.assertEqual(scheduler.parse_support_reply("你当前阵营：妖族 累计应援金币：5000000"), "supported")
        # 回复里显示「已应援」就不用再应援（用户 2026-11-20）
        self.assertEqual(scheduler.parse_support_reply("你已应援妖族"), "supported")
        self.assertEqual(scheduler.parse_support_reply("本轮己应援"), "supported")
        self.assertEqual(scheduler.parse_support_reply("六界争霸应援阶段公告"), None)

    def test_parse_support_faction(self):
        self.assertIsNone(scheduler.parse_support_faction(""))
        self.assertEqual(scheduler.parse_support_faction("当前所属阵营:妖族本次累计应援金币:1000000"), "妖")
        self.assertEqual(scheduler.parse_support_faction("你当前阵营：巫族 累计应援金币：5000000"), "巫")
        self.assertEqual(scheduler.parse_support_faction("你已应援神族阵营"), "神")
        self.assertIsNone(scheduler.parse_support_faction("你已应援 累计金币5000000"))

    def test_mission_pick_skill(self):
        # 固定 a>q>w>e，冷却跳过，全没好才用无 CD 的 a 兜底
        self.assertEqual(mission.pick_skill({"a": True, "q": True, "w": True, "e": True}), "a")
        self.assertEqual(mission.pick_skill({"a": False, "q": True, "w": True, "e": True}), "q")
        self.assertEqual(mission.pick_skill({"a": False, "q": False, "w": True, "e": True}), "w")
        self.assertEqual(mission.pick_skill({"a": False, "q": False, "w": False, "e": True}), "e")
        self.assertEqual(mission.pick_skill({"a": False, "q": False, "w": False, "e": False}), "a")
        self.assertEqual(mission.pick_skill({}), "a")

    def test_mission_safe_commands_include_skill(self):
        from wxmacro import ocr
        self.assertIsNotNone(mission.SAFE_RE.match(ocr.normalize("技能")))
        self.assertIsNotNone(mission.SAFE_RE.match(ocr.normalize("状态")))
        self.assertIsNotNone(mission.SAFE_RE.match(ocr.normalize("回血")))
        for key in "aqwe":
            self.assertIsNotNone(mission.SAFE_RE.match(ocr.normalize("秘境#%s" % key)))

    def test_mission_accept_skill(self):
        self.assertTrue(mission._accept_skill("=====我的技能=====【神威斩】可用【天帝之怒】100/338"))
        self.assertTrue(mission._accept_skill("=====我的技能=====【天道裁决】500/938【神威斩】可用"))
        self.assertFalse(mission._accept_skill("秘境状态回复【当前位置】【探索地点】"))


class TestEffectiveTasks(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="routines_test_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _by_name(self, name):
        return next(t for t in scheduler.effective_tasks(self.cfg, self.state) if t["name"] == name)

    def test_config_enabled_flag(self):
        self.assertTrue(self._by_name("boss_a")["enabled"])
        self.assertFalse(self._by_name("off_task")["enabled"])

    def test_ui_toggle_override(self):
        self.state.set_task_cfg("boss_a", {"enabled": False})
        self.assertFalse(self._by_name("boss_a")["enabled"])
        self.state.set_task_cfg("boss_a", {"enabled": True})
        self.assertTrue(self._by_name("boss_a")["enabled"])

    def test_ui_at_override(self):
        self.state.set_task_cfg("off_task", {"at": ["10:00", "12:00"]})
        t = self._by_name("off_task")
        self.assertTrue(t["at_override"])
        self.assertEqual(t["at"], ["10:00", "12:00"])
        self.state.set_task_cfg("off_task", {"at": []})
        t = self._by_name("off_task")
        self.assertEqual(t["at"], [])

    def _disable_all(self):
        for t in self.cfg.tasks:
            self.state.set_task_cfg(t["name"], {"enabled": False})

    def test_run_loop_skips_disabled(self):
        self._disable_all()
        with mock.patch.object(capture, "find_window", return_value=object()), \
             mock.patch.object(capture, "capture", return_value=object()), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch("wxmacro.scheduler.ocr.recognize", return_value=[]), \
             mock.patch.object(scheduler, "execute_task") as boom:
            boom.side_effect = AssertionError("停用任务不该被执行")
            scheduler.run_loop(self.cfg, self.state, True, once=True, tick_sec=0)
            self.assertEqual(boom.call_count, 0)

    def test_run_loop_executes_enabled(self):
        self._disable_all()
        self.state.set_task_cfg("boss_a", {"enabled": True})
        with mock.patch.object(capture, "find_window", return_value=object()), \
             mock.patch.object(capture, "capture", return_value=object()), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch("wxmacro.scheduler.ocr.recognize", return_value=[]), \
             mock.patch.object(scheduler, "execute_task") as boom:
            boom.return_value = {"task": "boss_a", "status": "sent"}
            scheduler.run_loop(self.cfg, self.state, True, once=True, tick_sec=0)
            self.assertEqual(boom.call_count, 1)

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

    def test_run_loop_capture_error_surfaced_and_stops(self):
        # 截图权限缺失等致命错误：线程不再无声崩掉，原因写进 state 让页面显示
        self._disable_all()
        self.state.set_task_cfg("boss_a", {"enabled": True})
        with mock.patch.object(capture, "find_window", return_value=object()), \
             mock.patch.object(capture, "capture",
                               side_effect=capture.CaptureError("截图返回空，通常是屏幕录制权限未授予。")), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch("wxmacro.scheduler.ocr.recognize", return_value=[]), \
             mock.patch.object(scheduler, "execute_task") as boom:
            scheduler.run_loop(self.cfg, self.state, True, once=True, tick_sec=0)
        self.assertEqual(boom.call_count, 0)
        err = self.state.data.get("sched_error") or {}
        self.assertIn("屏幕录制权限", err.get("why", ""))

    def test_run_loop_capture_error_recovers_next_tick(self):
        import threading

        self._disable_all()
        stop = threading.Event()
        calls = []

        def flaky_capture(win):
            calls.append(1)
            if len(calls) == 1:
                raise capture.CaptureError("截图失败：could not create image from window")
            stop.set()
            return object()

        with mock.patch.object(capture, "find_window", return_value=object()), \
             mock.patch.object(capture, "capture", side_effect=flaky_capture), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch("wxmacro.scheduler.ocr.recognize", return_value=[]):
            scheduler.run_loop(self.cfg, self.state, True, stop_event=stop, tick_sec=0)
        self.assertEqual(len(calls), 2)
        self.assertNotIn("sched_error", self.state.data)
        path = os.path.join(self.cfg.state_dir, "logs",
                            time.strftime("%Y%m%d") + ".jsonl")
        with open(path, encoding="utf-8") as fh:
            events = [json.loads(line).get("event") for line in fh]
        self.assertIn("sched_capture_error", events)
        self.assertNotIn("sched_crash", events)

    def test_run_loop_task_error_does_not_stop_other_tasks(self):
        # 2026-11-21 18:00 六界应援抛 AttributeError，旧逻辑直接终止整条调度，
        # 20:00 的西行证道就全都不会跑了
        self._disable_all()
        for n in ("boss_a", "daguai"):
            self.state.set_task_cfg(n, {"enabled": True})
        calls = []

        def boom(cfg, state, task, execute, reason=""):
            calls.append(task["name"])
            if task["name"] == "boss_a":
                raise AttributeError("'NoneType' object has no attribute 'strftime'")
            return {"task": task["name"], "status": "sent"}

        with mock.patch.object(capture, "find_window", return_value=object()), \
             mock.patch.object(capture, "capture", return_value=object()), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch("wxmacro.scheduler.ocr.recognize", return_value=[]), \
             mock.patch.object(scheduler, "execute_task", side_effect=boom):
            scheduler.run_loop(self.cfg, self.state, True, once=True, tick_sec=0)
        self.assertEqual(calls, ["boss_a", "daguai"])
        self.assertNotIn("sched_error", self.state.data)

    def test_travel_request_set_and_consumed_once(self):
        # 秘境赶路只置标志；调度器消费一次后清空，同一请求不会连打两轮
        with mock.patch.object(scheduler, "_boss_request", 0.0):
            self.assertFalse(scheduler._take_worldboss_request(now=1000.0))
            self.assertTrue(scheduler.request_worldboss_from_mission("赶路"))
            self.assertTrue(scheduler._take_worldboss_request(now=1001.0))
            self.assertFalse(scheduler._take_worldboss_request(now=1001.1))

    def test_travel_request_expires_after_120s(self):
        # 秘境停了以后残留的标志不能隔很久补打
        with mock.patch.object(scheduler, "_boss_request", 0.0):
            scheduler.request_worldboss_from_mission("赶路")
            self.assertFalse(scheduler._take_worldboss_request(now=time.time() + 121))

    def test_travel_request_forces_worldboss_past_interval(self):
        # 世界boss interval 没到（due=False），赶路请求仍强制插一轮
        import threading

        self._disable_all()
        self.state.set_task_cfg("worldboss_loop", {"enabled": True})
        # 让 due 一律 False，模拟 interval 没到；赶路请求应能强制放行这一轮
        self.assertTrue(scheduler.request_worldboss_from_mission("赶路"))
        stop = threading.Event()
        calls = []

        def boom(cfg, state, task, execute, reason=""):
            calls.append(task["name"])
            if task["name"] == "worldboss_loop":
                stop.set()
            return {"task": task["name"], "status": "sent"}

        with mock.patch.object(capture, "find_window", return_value=object()), \
             mock.patch.object(capture, "capture", return_value=object()), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch("wxmacro.scheduler.ocr.recognize", return_value=[]), \
             mock.patch.object(self.state, "due", return_value=(False, "interval 未到")), \
             mock.patch.object(scheduler, "execute_task", side_effect=boom):
            scheduler.run_loop(self.cfg, self.state, True, once=False, tick_sec=0, stop_event=stop)
        self.assertIn("worldboss_loop", calls, "赶路请求应让世界boss 绕过 interval 跑一轮")

    def test_run_loop_pre_set_stop_skips_everything(self):
        # 停止按钮生效后：循环一进去就退出，一个任务都不执行
        import threading

        stop = threading.Event()
        stop.set()
        with mock.patch.object(capture, "find_window", return_value=object()), \
             mock.patch.object(capture, "capture", return_value=object()), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch("wxmacro.scheduler.ocr.recognize", return_value=[]), \
             mock.patch.object(scheduler, "execute_task") as boom:
            boom.side_effect = AssertionError("已停止不该执行任务")
            scheduler.run_loop(self.cfg, self.state, True, once=True, tick_sec=0, stop_event=stop)
            self.assertEqual(boom.call_count, 0)

    def test_run_loop_stop_during_task_halts_next(self):
        # 执行中途点停止：当前任务跑完，后续任务全部跳过
        import threading

        stop = threading.Event()
        calls = []

        def boom(cfg, state, task, execute, reason=""):
            calls.append(task["name"])
            stop.set()
            return {"task": task["name"], "status": "sent"}

        with mock.patch.object(capture, "find_window", return_value=object()), \
             mock.patch.object(capture, "capture", return_value=object()), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch("wxmacro.scheduler.ocr.recognize", return_value=[]), \
             mock.patch.object(scheduler, "execute_task", side_effect=boom):
            scheduler.run_loop(self.cfg, self.state, True, once=True, tick_sec=0, stop_event=stop)
        self.assertEqual(calls, ["boss_a"])

    def test_run_loop_halted_task_does_not_kill_scheduler(self):
        """2026-12-13 事故：乱斗散场返回 halted 不应退出整个调度循环，
        否则当晚 19:40 擂台报名、20:00 擂台进攻、世界boss、双修全被带走。
        halted 只停该任务当日（任务自身已写 task_halt 防重），后续任务照常。"""
        import threading

        self._disable_all()
        self.state.set_task_cfg("boss_a", {"enabled": True})
        self.state.set_task_cfg("daguai", {"enabled": True})
        stop = threading.Event()
        calls = []

        def boom(cfg, state, task, execute, reason=""):
            calls.append(task["name"])
            if task["name"] == "boss_a":
                return {"task": task["name"], "status": "halted", "why": "某活动散场"}
            return {"task": task["name"], "status": "sent"}

        with mock.patch.object(capture, "find_window", return_value=object()), \
             mock.patch.object(capture, "capture", return_value=object()), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch("wxmacro.scheduler.ocr.recognize", return_value=[]), \
             mock.patch.object(self.state, "due", return_value=(True, "test")), \
             mock.patch.object(scheduler, "_pending_window_task", return_value=None), \
             mock.patch.object(scheduler, "execute_task", side_effect=boom):
            scheduler.run_loop(self.cfg, self.state, True, once=True, tick_sec=0, stop_event=stop)
        self.assertIn("boss_a", calls)
        # 关键断言：halted 之后 daguai 仍必须被执行（旧行为会 return 把它跳过）
        self.assertIn("daguai", calls)

    def test_run_loop_worldboss_background_does_not_block_others(self):
        # 世界boss 一轮几分钟：在后台线程里跑，主循环不等它、其他任务照常执行
        import threading

        self._disable_all()
        self.state.set_task_cfg("worldboss_loop", {"enabled": True})
        self.state.set_task_cfg("boss_a", {"enabled": True})
        stop = threading.Event()
        blocked = threading.Event()
        released = threading.Event()
        done = threading.Event()
        calls = []
        boss_a_ran_while_blocked = []

        def boom(cfg, state, task, execute, reason=""):
            calls.append(task["name"])
            if task["name"] == "worldboss_loop":
                blocked.set()
                released.wait(timeout=10)
                done.set()
                return {"task": task["name"], "status": "sent"}
            # boss_a 只在世界boss 已派发后停循环（世界boss 不在首个位置）
            boss_a_ran_while_blocked.append(not released.is_set())
            if "worldboss_loop" in calls:
                stop.set()
            return {"task": task["name"], "status": "sent"}

        with mock.patch.object(capture, "find_window", return_value=object()), \
             mock.patch.object(capture, "capture", return_value=object()), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch("wxmacro.scheduler.ocr.recognize", return_value=[]), \
             mock.patch.object(scheduler, "execute_task", side_effect=boom):
            scheduler.run_loop(self.cfg, self.state, True, once=False, tick_sec=0, stop_event=stop)

        self.assertTrue(blocked.wait(timeout=5), "世界boss 应被派发到后台线程")
        self.assertEqual(calls.count("worldboss_loop"), 1, "世界boss 后台运行期间不该叠跑")
        # 主循环没等世界boss 结束就继续执行了 boss_a
        self.assertIn("boss_a", calls)
        self.assertTrue(boss_a_ran_while_blocked[0], "boss_a 应在世界boss 尚未结束时执行")
        released.set()
        self.assertTrue(done.wait(timeout=5), "世界boss 后台线程应正常结束")
        deadline = time.time() + 5
        while time.time() < deadline:
            with scheduler._bg_lock:
                if "worldboss_loop" not in scheduler._bg_inflight:
                    break
            time.sleep(0.05)
        with scheduler._bg_lock:
            self.assertNotIn("worldboss_loop", scheduler._bg_inflight)


WIN_YAML = """
window: {owner: 微信}
target: {title_contains: ["测试群"]}
regions:
  title: {x0: 0.0, y0: 0.0, x1: 1.0, y1: 0.06}
  messages: {x0: 0.0, y0: 0.06, x1: 1.0, y1: 0.8}
  composer: {x0: 0.0, y0: 0.82, x1: 1.0, y1: 0.95}
limits:
  per_day_max: 200
  min_interval_sec: 0
  jitter_pct: 0
  quiet_hours: []
  window_priority_grace_sec: 60
forbidden: []
zhengba: {skills: [a]}
tasks:
  - {name: dungeon_close, command: 结束副本, interval_sec: 600, routine: dungeon_close}
  - {name: zhengba_a, command: 争霸技能, interval_sec: 300, routine: zhengba, window: ["09:00-09:50", "11:00-11:50"]}
"""


class TestWindowPriority(unittest.TestCase):
    """窗口任务到点立即发：窗口开启优先执行、开窗前其他任务让路（2026-12-06）。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="winpri_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(WIN_YAML)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _task(self, name):
        return scheduler.find_effective(self.cfg, self.state, name)

    def _ts(self, hhmm):
        base = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        h, m = map(int, hhmm.split(":"))
        return (base + timedelta(hours=h, minutes=m)).timestamp()

    # --- _window_open_ts ---
    def test_window_open_ts_future_today(self):
        t = self._task("zhengba_a")
        open_ts, close_ts = scheduler._window_open_ts(t, self._ts("08:00"))
        self.assertEqual(datetime.fromtimestamp(open_ts).strftime("%H:%M"), "09:00")
        self.assertEqual(datetime.fromtimestamp(close_ts).strftime("%H:%M"), "09:50")

    def test_window_open_ts_current_window(self):
        t = self._task("zhengba_a")
        open_ts, _ = scheduler._window_open_ts(t, self._ts("09:30"))
        self.assertEqual(datetime.fromtimestamp(open_ts).strftime("%H:%M"), "09:00")

    def test_window_open_ts_next_span_same_day(self):
        t = self._task("zhengba_a")
        open_ts, _ = scheduler._window_open_ts(t, self._ts("10:00"))
        self.assertEqual(datetime.fromtimestamp(open_ts).strftime("%H:%M"), "11:00")

    def test_window_open_ts_cross_midnight(self):
        t = {"window": ["20:00-00:00"]}
        open_ts, close_ts = scheduler._window_open_ts(t, self._ts("23:00"))
        self.assertEqual(datetime.fromtimestamp(open_ts).strftime("%H:%M"), "20:00")
        self.assertEqual(datetime.fromtimestamp(close_ts).strftime("%H:%M"), "00:00")
        self.assertGreater(close_ts, open_ts)

    def test_window_open_ts_none_without_window(self):
        self.assertIsNone(scheduler._window_open_ts({"window": []}, self._ts("09:00")))
        self.assertIsNone(scheduler._window_open_ts({}, self._ts("09:00")))

    # --- _pending_window_task ---
    def test_pending_returns_not_yet_fired(self):
        p = scheduler._pending_window_task(self.cfg, self.state, self._ts("08:59"))
        self.assertIsNotNone(p)
        self.assertEqual(p[2]["name"], "zhengba_a")
        self.assertEqual(datetime.fromtimestamp(p[0]).strftime("%H:%M"), "09:00")

    def test_pending_skips_already_fired_this_window(self):
        # 本窗口已发过：不再抢占，pending 应为空（下个窗口到点前才重新 pending）
        self.state.data.setdefault("tasks", {})["zhengba_a"] = {"last_fire": self._ts("09:05")}
        p = scheduler._pending_window_task(self.cfg, self.state, self._ts("09:10"))
        self.assertIsNone(p)

    def test_pending_skips_disabled(self):
        self.state.set_task_cfg("zhengba_a", {"enabled": False})
        self.assertIsNone(scheduler._pending_window_task(self.cfg, self.state, self._ts("08:59")))

    # --- run_loop 集成 ---
    def _run_once(self):
        with mock.patch.object(capture, "find_window", return_value=object()), \
             mock.patch.object(capture, "capture", return_value=object()), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch("wxmacro.scheduler.ocr.recognize", return_value=[]), \
             mock.patch.object(scheduler, "execute_task",
                               return_value={"status": "sent"}) as run:
            scheduler.run_loop(self.cfg, self.state, True, once=True, tick_sec=0)
            return run

    def test_run_loop_fires_window_task_first_when_open(self):
        # zhengba_a 在配置里排在 dungeon_close 之后，窗口已开时应抢到最前
        zt = self._task("zhengba_a")
        now = time.time()
        with mock.patch.object(scheduler, "_pending_window_task",
                               return_value=(now - 1, now + 3000, zt)), \
             mock.patch.object(self.state, "due", return_value=(True, "ok")):
            run = self._run_once()
        names = [c.args[2]["name"] for c in run.call_args_list]
        self.assertEqual(names[0], "zhengba_a", "窗口开启时争霸应第一个执行")
        self.assertIn("dungeon_close", names)

    def test_run_loop_defers_others_when_window_imminent(self):
        # 开窗在即（30s 后，在 grace 60s 内）：dungeon_close 即使 due 也让路
        zt = self._task("zhengba_a")
        now = time.time()

        def fake_due(task, cfg):
            return (True, "ok") if task["name"] == "dungeon_close" else (False, "skip")

        with mock.patch.object(scheduler, "_pending_window_task",
                               return_value=(now + 30, now + 3000, zt)), \
             mock.patch.object(self.state, "due", side_effect=fake_due):
            run = self._run_once()
        names = [c.args[2]["name"] for c in run.call_args_list]
        self.assertNotIn("dungeon_close", names, "开窗在即 dungeon_close 应让路不执行")


class TestRoutines(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="routines_exec_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, name, query_replies=(), peeks=(), dual_open=True,
             enter_replies=()):
        task = next(t for t in self.cfg.tasks if t["name"] == name)
        sent = []
        query_cmds = []
        self.query_cmds = query_cmds

        def fake_send_plain(cfg, win, scale, text, wait=1.5):
            sent.append(text)
            return {"command": text, "ok": True, "verified": "ocr"}

        replies = iter(query_replies)

        def fake_query_reply(cfg, win, scale, text, accept, timeout=30,
                             changed=True, attempts=2, **kw):
            query_cmds.append(text)
            try:
                return next(replies)
            except StopIteration:
                return ""

        peek_iter = iter(peeks)

        def fake_peek(cfg, win, mark=None, wait=1.2):
            try:
                return next(peek_iter)
            except StopIteration:
                return ""

        enter_iter = iter(enter_replies)

        def fake_collect(cfg, win, pre_block, want=4, settle=1.2, timeout=5.0,
                         accept=None, tail=0):
            try:
                return next(enter_iter)
            except StopIteration:
                return ""

        def fake_burst(cfg, win, scale, commands, gap=0.8):
            # 打怪召唤回执读不到也会照发技能（2026-12-06 用户），这里兜住不落真发送
            return [{"command": c, "ok": True, "verified": "ocr"} for c in commands]

        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_send_plain", side_effect=fake_send_plain), \
             mock.patch.object(scheduler, "_query_reply", side_effect=fake_query_reply), \
             mock.patch.object(scheduler, "_peek_reply", side_effect=fake_peek), \
             mock.patch.object(scheduler, "_pre_sky_block", return_value=""), \
             mock.patch.object(scheduler, "_collect_burst_replies", side_effect=fake_collect), \
             mock.patch.object(scheduler, "_burst_send", side_effect=fake_burst), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True)
        return out, sent

    def test_garden_steps(self):
        # 2026-11-29 起改为完整灵植园流程：回执读不出不盲发收获提示，
        # 每日升级/炼丹仍查（query 发出）；旧 stub 的 收获/除虫 盲发已删
        out, sent = self._run("garden_care")
        self.assertEqual(out["status"], "sent")
        self.assertEqual(sent, [])
        steps = [s["step"] for s in out["steps"]]
        self.assertIn("upgraded", steps)
        self.assertIn("pill", steps)
        self.assertEqual(self.state.task_sent_today("garden_care"), 1)

    def _seed_dd(self, phase, elapsed_sec, daguai_today=0, hehuan_today=0):
        """构造状态机现场：phase 已持续 elapsed_sec，打怪/合欢今日已发次数。"""
        now = time.time()
        self.state.data["dual_dungeon"] = {"phase": phase, "started_at": now - elapsed_sec}
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        self.state.data.setdefault("daily_tasks", {}).setdefault("daguai", {})[day] = daguai_today
        self.state.data["daily_tasks"].setdefault("hehuan_mozhu", {})[day] = hehuan_today
        # 2026-11-26：合欢「做完」改用真实召唤次数 hehuan_day.summons（空转轮次不算）
        self.state.data["hehuan_day"] = {"date": day, "summons": hehuan_today}
        self.state.save()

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

    def test_dual_under_12h_never_ends(self):
        # 同一天内没满 12h 绝不结束双修；固定到中午，避免测试在凌晨被跨天规则放行。
        fixed_now = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
        with mock.patch.object(scheduler.time, "time", return_value=fixed_now):
            self._seed_dd("dual", 11 * 3600)
            out, sent = self._run("dungeon_loop", query_replies=(STATUS_DUAL_11H,))
        self.assertEqual(out["status"], "skipped")
        self.assertIn("未满 12 小时", out["why"])
        self.assertEqual(sent, [])

    def test_dual_cross_day_under_12h_with_tasks_opens_dungeon(self):
        # 2026-12-06 用户：双修跨天后，即使未满 12h，也可结束并做今日打怪/合欢。
        fixed_now = datetime.now().replace(hour=6, minute=0, second=0, microsecond=0).timestamp()
        with mock.patch.object(scheduler.time, "time", return_value=fixed_now):
            self._seed_dd("dual", 11 * 3600, daguai_today=3)
            out, sent = self._run("dungeon_loop",
                                  query_replies=(STATUS_DUAL_11H, ROLE_BLOB))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "dungeon")
        self.assertIn("跨天未满 12h", out["why"])
        self.assertEqual(sent, ["结束双修", "开始副本", "进入副本#10"])

    def test_dual_cross_day_under_12h_tasks_done_keeps_dual(self):
        # 跨天但今日打怪/合欢都完成时，不为做任务而提前结束双修。
        fixed_now = datetime.now().replace(hour=6, minute=0, second=0, microsecond=0).timestamp()
        with mock.patch.object(scheduler.time, "time", return_value=fixed_now):
            self._seed_dd("dual", 11 * 3600, daguai_today=8, hehuan_today=5)
            out, sent = self._run("dungeon_loop", query_replies=(STATUS_DUAL_11H,))
        self.assertEqual(out["status"], "skipped")
        self.assertIn("今日任务已完成", out["why"])
        self.assertEqual(sent, [])

    def test_dual_12h_with_daguai_left_opens_dungeon(self):
        # 满 12h 且打怪没做完 → 结束双修→开副本→进层（层数=等级÷10）
        self._seed_dd("dual", 13 * 3600, daguai_today=3)
        out, sent = self._run("dungeon_loop", query_replies=(STATUS_DUAL_13H, ROLE_BLOB))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "dungeon")
        self.assertEqual(out["level"], 105)
        self.assertEqual(out["layer"], 10)
        self.assertEqual(sent, ["结束双修", "开始副本", "进入副本#10"])
        self.assertEqual(self.state.data["dual_dungeon"]["phase"], "dungeon")

    def test_dual_full_12h_outside_morning_window_opens_dungeon(self):
        # 2026-12-03 用户：只要打怪/合欢任一未满，双修满 12h 后不限时段进副本。
        self._seed_dd("dual", 13 * 3600, daguai_today=3)
        out, sent = self._run("dungeon_loop",
                              query_replies=(STATUS_DUAL_13H, ROLE_BLOB), dual_open=False)
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "dungeon")
        self.assertEqual(sent, ["结束双修", "开始副本", "进入副本#10"])

    def test_dual_12h_only_hehuan_left_opens_dungeon(self):
        # 打怪已满 8、合欢未满 5 也属于任务未完，不能直接重新双修。
        self._seed_dd("dual", 13 * 3600, daguai_today=8, hehuan_today=4)
        out, sent = self._run("dungeon_loop",
                              query_replies=(STATUS_DUAL_13H, ROLE_BLOB), dual_open=False)
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "dungeon")
        self.assertEqual(sent, ["结束双修", "开始副本", "进入副本#10"])

    def test_dual_enter_too_simple_relearns_level(self):
        # 2026-12-03 用户截图：等级读不出时盲发第 1 层被「太简单」拦下。
        # 被拒后补查一次「角色」，按 106 级重算第 10 层重发并写回缓存。
        self._seed_dd("dual", 13 * 3600, daguai_today=3)
        self.state.data.pop("daguai_layer", None)
        self.state.save()
        too_simple = "@龙霸天徒弟 king ❌ 该副本对你来说太简单了，请挑战更高层数"
        out, sent = self._run(
            "dungeon_loop",
            query_replies=(STATUS_DUAL_13H, "", "等级：106"),
            enter_replies=(too_simple, ""))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "dungeon")
        self.assertEqual(out["layer"], 10)
        self.assertEqual(sent, ["结束双修", "开始副本", "进入副本#1", "进入副本#10"])
        self.assertEqual(self.state.data["daguai_layer"]["layer"], 10)

    def test_dual_enter_too_simple_without_level_escalates_by_five(self):
        # 补查也读不出等级 → 按 1→6→11 逐次抬 5 层，最多 3 次，不会死循环。
        self._seed_dd("dual", 13 * 3600, daguai_today=3)
        self.state.data.pop("daguai_layer", None)
        self.state.save()
        too_simple = "@龙霸天x该副本对你来说太简单了，请挑战更高层数"
        out, sent = self._run(
            "dungeon_loop", query_replies=(STATUS_DUAL_13H, "", ""),
            enter_replies=(too_simple, too_simple, ""))
        self.assertEqual(out["layer"], 11)
        self.assertEqual(sent, ["结束双修", "开始副本", "进入副本#1",
                                "进入副本#6", "进入副本#11"])

    def test_dual_enter_too_simple_uses_hint_layer(self):
        # 2026-12-19 新回执带「目前等级都102了，应该进入副本#10」→ 直接按提示进 #10。
        self._seed_dd("dual", 13 * 3600, daguai_today=3)
        self.state.data.pop("daguai_layer", None)
        self.state.save()
        hint = ("@龙霸天x该副本对你来说太简单了，请挑战更高层数，"
                "目前等级都102了，应该进入副本#10")
        out, sent = self._run(
            "dungeon_loop", query_replies=(STATUS_DUAL_13H, ""),
            enter_replies=(hint, ""))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "dungeon")
        self.assertEqual(out["layer"], 10)
        self.assertEqual(sent, ["结束双修", "开始副本", "进入副本#1", "进入副本#10"])
        self.assertEqual(self.state.data["daguai_layer"]["level"], 102)
        self.assertEqual(self.state.data["daguai_layer"]["layer"], 10)

    def test_dual_full_12h_morning_window_opens_dungeon(self):
        self._seed_dd("dual", 13 * 3600, daguai_today=3)
        out, sent = self._run("dungeon_loop", query_replies=(STATUS_DUAL_13H, ROLE_BLOB),
                              dual_open=True)
        self.assertEqual(out["status"], "sent")
        self.assertEqual(sent, ["结束双修", "开始副本", "进入副本#10"])

    def _run_daguai(self, query_replies=(), dual_open=True):
        # 测试 YAML 里的 daguai 没写 routine，这里补上走真打怪流程
        next(t for t in self.cfg.tasks if t["name"] == "daguai")["routine"] = "daguai"
        return self._run("daguai", query_replies=query_replies, dual_open=dual_open)

    def test_daguai_does_not_end_dual_before_12h(self):
        # 2026-12-02 实测事故：同一天未满 12h 时打怪必须整轮跳过、一条指令都不发。
        fixed_now = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
        dual_26m = STATUS_DUAL_11H.replace("持续时长11小时0分钟", "持续时长26分钟")
        with mock.patch.object(scheduler.time, "time", return_value=fixed_now):
            self._seed_dd("dual", 26 * 60, daguai_today=2)
            out, sent = self._run_daguai(query_replies=(dual_26m,))
        self.assertEqual(out["status"], "skipped")
        self.assertIn("未满 12 小时", out["why"])
        self.assertEqual(sent, [])

    def test_daguai_cross_day_ends_dual_before_12h(self):
        # 跨天后打怪入口自身也要放行，不能依赖状态机恰好先执行。
        fixed_now = datetime.now().replace(hour=6, minute=0, second=0, microsecond=0).timestamp()
        with mock.patch.object(scheduler.time, "time", return_value=fixed_now):
            self._seed_dd("dual", 11 * 3600, daguai_today=2)
            out, sent = self._run_daguai(query_replies=(STATUS_DUAL_11H, ROLE_BLOB))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(sent, ["结束双修", "进入副本#10", "打怪"])

    def test_daguai_ends_full_dual_outside_morning_window(self):
        # 2026-12-03 用户：打怪在双修满 12h 后不限时段执行；即使旧测试夹具
        # dual_open=False，也必须结束双修并进场打怪。
        self._seed_dd("dual", 13 * 3600, daguai_today=2)
        out, sent = self._run_daguai(
            query_replies=(STATUS_DUAL_13H, ROLE_BLOB), dual_open=False)
        self.assertEqual(out["status"], "sent")
        self.assertEqual(sent, ["结束双修", "进入副本#10", "打怪"])

    def test_daguai_runs_when_not_in_dual(self):
        # 不在双修（副本中）时打怪照常执行，不影响打怪配额。
        self._seed_dd("dungeon", 3600, daguai_today=2)
        out, sent = self._run_daguai()
        self.assertEqual(sent[0], "结束双修")
        self.assertIn("打怪", sent[-1])

    def test_dual_12h_layer_fallback(self):
        self._seed_dd("dual", 13 * 3600, daguai_today=3)
        out, sent = self._run("dungeon_loop", query_replies=(STATUS_DUAL_13H, ""))
        self.assertEqual(out["layer"], 1)
        self.assertEqual(sent[2], "进入副本#1")

    def test_dual_12h_both_tasks_done_reduals(self):
        # 满 12h 且打怪、合欢都做完 → 结束双修→再双修（重新计时 12h）
        self._seed_dd("dual", 13 * 3600, daguai_today=8, hehuan_today=5)
        out, sent = self._run("dungeon_loop", query_replies=(STATUS_DUAL_13H,))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "waiting_dual")
        self.assertEqual(sent, ["结束双修", "双修"])
        self.assertEqual(self.state.data["dual_dungeon"]["phase"], "dual")
        self.assertTrue(self.state.data["dual_dungeon"]["waiting_dual"])

    def test_dungeon_waits_until_daguai_and_hehuan_done(self):
        # 副本中：打怪/合欢任一没做完都不收尾，不挂 12h 也继续等
        self._seed_dd("dungeon", 1, daguai_today=6, hehuan_today=3)
        out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_SHORT,))
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(sent, [])

    def test_dungeon_ends_immediately_when_both_done(self):
        # 打怪+合欢当天都做完 → 立刻结束副本回双修（哪怕副本才 1 秒）
        self._seed_dd("dungeon", 1, daguai_today=8, hehuan_today=5)
        out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_SHORT,))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "waiting_dual")
        self.assertEqual(sent, ["结束副本", "双修"])
        self.assertEqual(self.state.data["dual_dungeon"]["phase"], "dungeon")
        self.assertTrue(self.state.data["dual_dungeon"]["waiting_dual"])
        self.assertLess(time.time() - self.state.data["dual_dungeon"]["started_at"], 60)

    def test_dungeon_full_12h_daguai_left_reenters(self):
        # 2026-11-26 用户定：副本满 12h 且当天打怪没做完 → 结束副本后立刻重开重进，
        # 不回双修（否则新开的 12h 双修档期里今天的打怪次数就废了）
        self._seed_dd("dungeon", 13 * 3600, daguai_today=2, hehuan_today=5)
        out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_13H, ROLE_BLOB))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "dungeon")
        self.assertEqual(out["layer"], 10)
        self.assertEqual(sent, ["结束副本", "开始副本", "进入副本#10"])
        self.assertEqual(self.state.data["dual_dungeon"]["phase"], "dungeon")
        # 重新进副本要重新计时，否则下一轮立刻又判「满 12h」死循环
        self.assertLess(time.time() - self.state.data["dual_dungeon"]["started_at"], 60)

    def test_dungeon_full_12h_only_hehuan_left_reenters(self):
        # 打怪已满但合欢未满：副本满 12h 后仍重进副本做合欢，不能回双修。
        self._seed_dd("dungeon", 13 * 3600, daguai_today=8, hehuan_today=4)
        out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_13H, ROLE_BLOB))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "dungeon")
        self.assertEqual(sent, ["结束副本", "开始副本", "进入副本#10"])

    def test_dungeon_full_12h_daguai_done_duals(self):
        # 满 12h 且打怪、合欢都已做完 → 结束副本回双修
        self._seed_dd("dungeon", 13 * 3600, daguai_today=8, hehuan_today=5)
        out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_13H,))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "waiting_dual")
        self.assertEqual(sent, ["结束副本", "双修"])
        self.assertTrue(self.state.data["dual_dungeon"]["waiting_dual"])

    def test_dungeon_close_halts_by_halt_flag(self):
        # hehuan_halt（召唤次数用尽标记）也算合欢已做完
        self._seed_dd("dungeon", 1, daguai_today=8, hehuan_today=0)
        self.state.data["hehuan_halt"] = time.strftime("%Y-%m-%d")
        out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_SHORT,))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(sent, ["结束副本", "双修"])

    def test_parse_dd_status_from_real_replies(self):
        d = scheduler.parse_dd_status(STATUS_DUNGEON_13H)
        self.assertEqual(d["mode"], "dungeon")
        self.assertEqual(d["minutes"], 13 * 60)
        d = scheduler.parse_dd_status(STATUS_DUAL_11H)
        self.assertEqual(d["mode"], "dual")
        self.assertEqual(d["minutes"], 11 * 60)
        d = scheduler.parse_dd_status(STATUS_NONE)
        self.assertEqual(d["mode"], "none")
        self.assertIsNone(d["minutes"])
        self.assertIsNone(scheduler.parse_dd_status("随便一段读不懂的回复")["mode"])

    def test_status_none_starts_dual(self):
        # 状态明确说「当前未在副本中」→ 满额时只发双修，并等待游戏状态确认。
        self._seed_dd("dungeon", 13 * 3600, daguai_today=8, hehuan_today=5)
        out, sent = self._run("dungeon_loop", query_replies=(STATUS_NONE,))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "waiting_dual")
        self.assertEqual(sent, ["双修"])
        self.assertTrue(self.state.data["dual_dungeon"]["waiting_dual"])

    def test_dual_dungeon_independent_while_mission_running(self):
        # 秘境与副本/双修任务相互独立，秘境运行中仍按游戏状态正常推进。
        self._seed_dd("dungeon", 13 * 3600, daguai_today=8, hehuan_today=5)
        self.state.mission = mock.Mock()
        self.state.mission.snapshot.return_value = {"running": True, "phase": "采集任务"}
        out, sent = self._run("dungeon_loop", query_replies=(STATUS_NONE,))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(sent, ["双修"])
        self.assertTrue(self.state.data["dual_dungeon"]["waiting_dual"])

    def test_parse_dd_busy(self):
        self.assertTrue(scheduler.parse_dd_busy(DD_BUSY_BLOB))
        self.assertFalse(scheduler.parse_dd_busy(STATUS_DUNGEON_13H))
        self.assertFalse(scheduler.parse_dd_busy(STATUS_NONE))
        self.assertFalse(scheduler.parse_dd_busy(""))

    def test_status_none_but_busy_goes_dungeon_when_daguai_left(self):
        # 状态读成「未在副本中」，双修被「正在副本中，请先结束副本」拦住 →
        # 结束旧副本后进副本继续打怪（用户 2026-11-26）
        self._seed_dd("dungeon", 1, daguai_today=3, hehuan_today=5)
        out, sent = self._run("dungeon_loop",
                              query_replies=(STATUS_NONE, ROLE_BLOB),
                              peeks=(DD_BUSY_BLOB,))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "dungeon")
        self.assertEqual(sent, ["双修", "结束副本", "开始副本", "进入副本#10"])
        self.assertEqual(self.state.data["dual_dungeon"]["phase"], "dungeon")

    def test_status_none_but_busy_enters_dungeon_when_tasks_done(self):
        # 2026-12-08 用户：本号任务做完也不空等双修，转副本挂机 1h 后再试。
        self._seed_dd("dungeon", 1, daguai_today=8, hehuan_today=5)
        out, sent = self._run("dungeon_loop", query_replies=(STATUS_NONE, ROLE_BLOB),
                              peeks=(DD_BUSY_BLOB,))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "dungeon")
        self.assertEqual(sent, ["双修", "结束副本", "开始副本", "进入副本#10"])
        dd = self.state.data["dual_dungeon"]
        self.assertTrue(dd["busy_enter"])
        self.assertTrue(dd["busy_dual_tried"])
        self.assertFalse(dd["waiting_dual"])

    def test_waiting_dungeon_only_sends_end_dungeon(self):
        self._seed_dd("dungeon", 3600, daguai_today=8, hehuan_today=5)
        scheduler._dd_mark_waiting(self.state)
        out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_SHORT,))
        self.assertEqual(sent, ["结束副本"])
        self.assertNotIn("开始副本", sent)
        self.assertTrue(self.state.data["dual_dungeon"]["waiting_dual"])
        self.assertIn("等待对方结束副本", out["why"])

    def test_waiting_none_busy_enters_dungeon(self):
        # 2026-12-08 用户：等待中双修仍被对方副本占用 → 进副本挂机，不再空等。
        self._seed_dd("dungeon", 3600, daguai_today=8, hehuan_today=5)
        scheduler._dd_mark_waiting(self.state)
        out, sent = self._run("dungeon_close", query_replies=(STATUS_NONE, ROLE_BLOB),
                              peeks=(DD_BUSY_BLOB,))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "dungeon")
        self.assertEqual(sent, ["双修", "结束副本", "开始副本", "进入副本#10"])
        dd = self.state.data["dual_dungeon"]
        self.assertTrue(dd["busy_dual_tried"])
        self.assertFalse(dd["waiting_dual"])

    def test_waiting_dual_observation_clears_marker(self):
        self._seed_dd("dungeon", 3600, daguai_today=8, hehuan_today=5)
        scheduler._dd_mark_waiting(self.state)
        out, sent = self._run("dungeon_close", query_replies=(STATUS_DUAL_11H,))
        self.assertEqual(out["status"], "skipped")
        self.assertIn("未满 12 小时", out["why"])
        self.assertEqual(sent, [])
        self.assertFalse(self.state.data["dual_dungeon"]["waiting_dual"])
        self.assertEqual(self.state.data["dual_dungeon"]["phase"], "dual")

    def test_waiting_unreadable_status_resends_finish(self):
        # 2026-12-17：状态读不出时不再空等——本号打怪+合欢已满且本地记录在副本，
        # 按「等待双修只补发必要的结束副本/双修」补发一次（10 分钟内不重复）。
        self._seed_dd("dungeon", 3600, daguai_today=8, hehuan_today=5)
        scheduler._dd_mark_waiting(self.state)
        out, sent = self._run("dungeon_close", query_replies=("",))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(sent, ["结束副本", "双修"])
        self.assertTrue(self.state.data["dual_dungeon"]["waiting_dual"])
        out2, sent2 = self._run("dungeon_close", query_replies=("",))
        self.assertEqual(out2["status"], "skipped")
        self.assertEqual(sent2, [])

    def test_initial_full_dungeon_waits_for_dual_confirmation(self):
        self._seed_dd("dungeon", 3600, daguai_today=8, hehuan_today=5)
        out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_SHORT,))
        self.assertEqual(sent, ["结束副本", "双修"])
        self.assertNotIn("开始副本", sent)
        self.assertTrue(self.state.data["dual_dungeon"]["waiting_dual"])
        self.assertIn("待游戏状态确认", out["why"])

    def test_busy_entered_dungeon_closes_when_both_done(self):
        # 2026-12-01 用户改规则：双修被拒转入的副本挂机档，照常检查打怪+合欢，
        # 当天都做完就结束副本回双修（不再一律挂满 12h）。
        self._seed_dd("dungeon", 2 * 3600, daguai_today=8, hehuan_today=5)
        self.state.data["dual_dungeon"]["busy_enter"] = True
        self.state.save()
        out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_SHORT,))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(sent, ["结束副本", "双修"])
        self.assertIn("打怪+合欢做完", out["why"])

    def test_busy_entered_dungeon_dual_busy_reenters_for_1h(self):
        # 2026-12-08 用户：打怪/合欢满额后结束副本回双修；双修仍被对方副本占用时
        # 不空等，重新进副本挂机 1h 后再试。
        self._seed_dd("dungeon", 13 * 3600, daguai_today=8, hehuan_today=5)
        self.state.data["dual_dungeon"]["busy_enter"] = True
        self.state.save()
        out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_13H, ROLE_BLOB),
                              peeks=(DD_BUSY_BLOB,))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "dungeon")
        self.assertEqual(sent, ["结束副本", "双修", "开始副本", "进入副本#10"])
        dd = self.state.data["dual_dungeon"]
        self.assertTrue(dd["busy_dual_tried"])
        self.assertFalse(dd["waiting_dual"])

    def test_busy_retry_segment_waits_1h_even_when_tasks_done(self):
        # 收尾双修被拒后转入的挂机段：1h 内即使打怪+合欢都做完也不结束副本。
        self._seed_dd("dungeon", 10 * 60, daguai_today=8, hehuan_today=5)
        self.state.data["dual_dungeon"].update(busy_enter=True, busy_dual_tried=True)
        self.state.save()
        out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_SHORT,))
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(sent, [])
        self.assertIn("满 1h", out["why"])

    def test_busy_retry_segment_retries_dual_after_1h(self):
        # 挂够 1h（示例 2h）→ 结束副本重试双修；对方已结束副本则回到等待确认。
        self._seed_dd("dungeon", 2 * 3600, daguai_today=8, hehuan_today=5)
        self.state.data["dual_dungeon"].update(busy_enter=True, busy_dual_tried=True)
        self.state.save()
        status_2h = STATUS_DUNGEON_SHORT.replace("持续时长1分钟", "持续时长2小时0分钟")
        out, sent = self._run("dungeon_close", query_replies=(status_2h,))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(sent, ["结束副本", "双修"])
        self.assertTrue(self.state.data["dual_dungeon"]["waiting_dual"])

    def test_busy_retry_segment_still_busy_after_1h_reenters(self):
        # 1h 后重试仍被对方副本占用 → 再转副本挂机重新计 1h，不空等。
        self._seed_dd("dungeon", 2 * 3600, daguai_today=8, hehuan_today=5)
        self.state.data["dual_dungeon"].update(busy_enter=True, busy_dual_tried=True)
        self.state.save()
        status_2h = STATUS_DUNGEON_SHORT.replace("持续时长1分钟", "持续时长2小时0分钟")
        out, sent = self._run("dungeon_close", query_replies=(status_2h, ROLE_BLOB),
                              peeks=(DD_BUSY_BLOB,))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "dungeon")
        self.assertEqual(sent, ["结束副本", "双修", "开始副本", "进入副本#10"])
        dd = self.state.data["dual_dungeon"]
        self.assertTrue(dd["busy_dual_tried"])
        self.assertFalse(dd["waiting_dual"])
        self.assertLess(time.time() - dd["started_at"], 60)

    def test_dd_layer_uses_cached_level_when_role_unreadable(self):
        # 2026-11-30 截图实测：角色在秘境战斗中「角色」回执被播报顶掉读不出，
        # 100+ 级却发「进入副本#1」被拒「太简单了」。等级读不出时改用
        # daguai_layer 缓存（107 级 → #10），不再回第 1 层。
        # 副本满 12h 且打怪还没做完 → 结束副本后重新进副本，等级读不出用缓存层数
        self._seed_dd("dungeon", 13 * 3600, daguai_today=3, hehuan_today=5)
        self.state.data["daguai_layer"] = {"layer": 10, "level": 107,
                                           "at": time.time()}
        self.state.save()
        out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_13H, ""))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "dungeon")
        self.assertEqual(out["layer"], 10)
        self.assertIn("进入副本#10", sent)

    def test_dual_12h_redual_rejected_enters_dungeon_for_1h(self):
        # 2026-12-08 用户：两项任务完成后，重开双修被对方副本占用也转入副本挂机
        # 1h 后再试，不再 waiting_dual 空等。
        self._seed_dd("dual", 13 * 3600, daguai_today=8, hehuan_today=5)
        out, sent = self._run("dungeon_loop", query_replies=(STATUS_DUAL_13H, ROLE_BLOB),
                              peeks=(DD_BUSY_BLOB,))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "dungeon")
        self.assertEqual(sent, ["结束双修", "双修", "开始副本", "进入副本#10"])
        dd = self.state.data["dual_dungeon"]
        self.assertTrue(dd["busy_enter"])
        self.assertTrue(dd["busy_dual_tried"])
        self.assertFalse(dd["waiting_dual"])

    def test_dual_12h_enter_dungeon_retries_after_ending_leftover(self):
        # 满 12h 开副本，但「进入副本」被旧副本拦住 →
        # 结束副本 → 重新开始副本 → 重进同一层（用户 2026-11-26）
        self._seed_dd("dual", 13 * 3600, daguai_today=3)
        out, sent = self._run("dungeon_loop",
                              query_replies=(STATUS_DUAL_13H, ROLE_BLOB),
                              peeks=(DD_BUSY_BLOB,))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["phase"], "dungeon")
        self.assertEqual(out["layer"], 10)
        self.assertEqual(sent, ["结束双修", "开始副本", "进入副本#10",
                                "结束副本", "开始副本", "进入副本#10"])

    def test_dungeon_12h_ends_even_if_tasks_left(self):
        # 用户 2026-11-25：满 12h 也要结束副本，不再无限等打怪+合欢。
        # 2026-11-26 补充：打怪还没做完就结束副本后直接重进，不空转回双修。
        self._seed_dd("dungeon", 13 * 3600, daguai_today=3, hehuan_today=3)
        out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_13H, ROLE_BLOB))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(sent, ["结束副本", "开始副本", "进入副本#10"])
        self.assertIn("副本满 12h", out["why"])

    def test_game_status_overrides_stored_phase(self):
        # 本地以为在双修，游戏实际在副本且当天打完 → 仍按游戏状态收尾
        self._seed_dd("dual", 1, daguai_today=8, hehuan_today=5)
        out, sent = self._run("dungeon_close", query_replies=(STATUS_DUNGEON_SHORT,))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(sent, ["结束副本", "双修"])
        self.assertIn("纠正本地记录", out["why"])

    def test_unreadable_status_does_nothing(self):
        # 状态读不出时保守停手，不能凭旧 phase 发「结束双修/结束副本」
        self._seed_dd("dual", 13 * 3600, daguai_today=3)
        out, sent = self._run("dungeon_loop", query_replies=("",))
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(sent, [])
        self.assertIn("状态读不出", out["why"])

    def test_hehuan_kill_loop(self):
        out, _ = self._run("hehuan_mozhu", query_replies=(
            "合欢魔主已召唤",
            "合欢#a 造成了伤害",
            "击杀！结算奖励",
        ))
        self.assertEqual(out["status"], "sent")
        self.assertTrue(out["summon_replied"])
        self.assertEqual(out["killed_in"], 2)

    def test_hehuan_summon_failed_no_attacks(self):
        # 召唤冷却/失败时绝不空打：游戏会回「当前没有你召唤的合欢魔主」
        out, sent = self._run("hehuan_mozhu", query_replies=("召唤冷却中，请稍后再试",))
        self.assertEqual(out["status"], "skipped")
        self.assertIn("冷却", out["why"])
        self.assertEqual(sent, [])

    def test_hehuan_summon_unreadable_still_attacks_immediately(self):
        # 2026-12-20 用户：「合欢魔主发完立马发合欢技能」。召唤回执读不出（刷屏/OCR
        # 漏识别）不再整轮跳过——boss 白站 30 分钟、下一轮再发「合欢魔主」会撞
        # 「你已有合欢魔主，请先完成当前战斗！」。改为立刻发合欢技能，读不到战报再停。
        out, sent = self._run("hehuan_mozhu", query_replies=("",))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(sent, [])
        cmds = getattr(self, "query_cmds", [])
        self.assertEqual(cmds[0], "合欢魔主")
        self.assertIn("合欢#a", cmds)
        self.assertIn("合欢#q", cmds)
        self.assertIsNone(out["killed_in"])

    def test_hehuan_boss_gone_stops_and_counts_resummon(self):
        # 2026-12-01：boss 消散/没有你召唤的 → 立刻停技能、清存活标记、当场重召；
        # 重召后仍是「没有你召唤」则本轮结束，并记空回执（累计 3 次当天停发）。
        out, _ = self._run("hehuan_mozhu", query_replies=(
            "合欢魔主已召唤",
            "当前没有你召唤的合欢魔主",
            "",
            "当前没有你召唤的合欢魔主",
        ))
        self.assertNotIn("killed_in", out)
        self.assertIsNone(self.state.data.get("hehuan_boss_alive"))
        self.assertGreaterEqual((self.state.data.get("hehuan_gone") or {}).get("n"), 1)

    def test_hehuan_gone_uses_local_count_not_shared(self):
        # 2026-12-06：每号独立、不查共享台账。boss 不在时只看本地计数：
        # 本地已满 5 → 当天停发；共享库写着别的值（甚至 0）也不影响。
        day = datetime.now().strftime("%Y-%m-%d")
        self.state.data["hehuan_day"] = {"date": day, "summons": 5}
        self.state.data["hehuan_boss_alive"] = day
        with mock.patch.object(scheduler.ledgerdb, "counters",
                               return_value=[{"instance": "龙霸天", "task": "hehuan",
                                              "value": 0, "cap": 5}]):
            out, _ = self._run("hehuan_mozhu", query_replies=(
                "当前没有你召唤的合欢魔主",
            ))
        self.assertEqual(out["status"], "skipped")
        self.assertIn("5/5", out["why"])
        self.assertEqual(scheduler._hehuan_summons(self.state, day), 5)
        self.assertEqual(self.state.data.get("hehuan_halt"), day)

    def test_hehuan_gone_allows_resummon_when_local_below_cap(self):
        # 本地 4/5、boss 不在 → 允许当场重召；共享库就算写 5 也不拦（不查共享）。
        day = datetime.now().strftime("%Y-%m-%d")
        self.state.data["hehuan_day"] = {"date": day, "summons": 4}
        self.state.data["hehuan_boss_alive"] = day
        with mock.patch.object(scheduler.ledgerdb, "counters",
                               return_value=[{"instance": "龙霸天", "task": "hehuan",
                                              "value": 5, "cap": 5}]):
            out, _ = self._run("hehuan_mozhu", query_replies=(
                "当前没有你召唤的合欢魔主",
                "合欢魔主已召唤",
                "击杀！结算奖励",
            ))
        # 未满额允许重召：4→5，且本轮正常击杀收尾（没被共享 5 拦住）。
        self.assertEqual(out["status"], "sent")
        self.assertEqual(scheduler._hehuan_summons(self.state, day), 5)

    def test_hehuan_counting_works_without_shared_db(self):
        # 2026-12-06：VM 连不上共享库时，纯靠本地 state 计数也能在满 5 次后停发，
        # 不再发召唤、不再被游戏回执「次数已用尽」刷屏。
        day = datetime.now().strftime("%Y-%m-%d")
        self.state.data["hehuan_day"] = {"date": day, "summons": 5}
        with mock.patch.object(scheduler.ledgerdb, "counters",
                               side_effect=RuntimeError("连接失败")):
            out, sent = self._run("hehuan_mozhu", query_replies=())
        self.assertEqual(out["status"], "skipped")
        self.assertIn("5/5", out["why"])
        self.assertEqual(sent, [])

    def test_hehuan_unrelated_status_is_not_summon_success(self):
        # 「我的状态」里的世界boss等字样不是合欢召唤成功，不得计数或进入攻击循环。
        day = datetime.now().strftime("%Y-%m-%d")
        out, _ = self._run("hehuan_mozhu", query_replies=(STATUS_NONE,))
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(scheduler._hehuan_summons(self.state, day), 0)
        self.assertNotIn("hehuan_boss_alive", self.state.data)

    def test_hehuan_damage_reply_confirms_summon(self):
        # 实测召唤成功可能直接返回合欢技能战报，没有「已召唤」字样。
        day = datetime.now().strftime("%Y-%m-%d")
        battle = ("@龙霸天x【神威斩】造成250280点伤害!敌人:5430976/10000000"
                  "你对boss累计伤害:4569024(100.0%)")
        out, _ = self._run("hehuan_mozhu", query_replies=(battle, "击杀！结算奖励"))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["killed_in"], 1)
        self.assertEqual(scheduler._hehuan_summons(self.state, day), 1)

    def test_hehuan_summon_quota_exhausted_halts_day(self):
        # 游戏明确回今日次数用尽：先对齐共享台账，再校准到 cap 并回写共享库，
        # 不能只写 halt 导致控制台/其他入口仍显示旧次数。
        day = datetime.now().strftime("%Y-%m-%d")
        self.state.data["hehuan_day"] = {"date": day, "summons": 3}
        rows = [{"instance": "龙霸天徒弟king", "task": "hehuan", "value": 4, "cap": 5}]
        with mock.patch.object(scheduler, "counter_instance", return_value="龙霸天徒弟king"), \
             mock.patch.object(scheduler.ledgerdb, "counters", return_value=rows), \
             mock.patch.object(scheduler, "_sync_counter") as sync, \
             mock.patch.object(scheduler, "record_ledger") as ledger:
            out, _ = self._run("hehuan_mozhu", query_replies=(
                "@龙霸天徒弟king ❌ ⚠️今日合欢魔主召唤次数已用尽（上限5次），请明日0点重置后再来！",
            ))
        self.assertEqual(out["status"], "skipped")
        self.assertIn("5/5", out["why"])
        self.assertEqual(scheduler._hehuan_summons(self.state, day), 5)
        self.assertEqual(self.state.data.get("hehuan_halt"), day)
        sync.assert_any_call(self.cfg, self.state, name="hehuan_mozhu")
        self.assertTrue(any(c.kwargs.get("event") == "exhausted"
                            for c in ledger.call_args_list))
        out2, sent2 = self._run("hehuan_mozhu", query_replies=())
        self.assertEqual(out2["status"], "skipped")
        self.assertIn("用尽", out2["why"])
        self.assertEqual(sent2, [])

    def test_hehuan_exhausted_clears_stale_alive_flag_so_no_repeat_send(self):
        # 2026-12-08 用户：台账明明已满 5 次，却还在发「合欢魔主」撞「已用尽」。
        # 根因是旧的待打标记未清，flagged 绕过 halt 闸门每轮再发一次；用尽回执
        # 说明当前没有 boss（有 boss 会回面板/你已有合欢魔主），必须同时清标记。
        day = datetime.now().strftime("%Y-%m-%d")
        self.state.data["hehuan_day"] = {"date": day, "summons": 4}
        self.state.data["hehuan_boss_alive"] = day
        self.state.save()
        with mock.patch.object(scheduler, "_sync_counter"), \
             mock.patch.object(scheduler, "record_ledger"):
            out, _ = self._run("hehuan_mozhu", query_replies=(
                "@龙霸天徒弟king ❌ ⚠️今日合欢魔主召唤次数已用尽（上限5次），请明日0点重置后再来！",
            ))
        self.assertEqual(out["status"], "skipped")
        self.assertNotIn("hehuan_boss_alive", self.state.data)
        self.assertEqual(scheduler._hehuan_summons(self.state, day), 5)
        self.assertEqual(self.state.data.get("hehuan_halt"), day)
        out2, sent2 = self._run("hehuan_mozhu", query_replies=())
        self.assertEqual(out2["status"], "skipped")
        self.assertEqual(sent2, [])

    def test_hehuan_halt_with_stale_alive_flag_does_not_send(self):
        # 游戏已确认次数用尽后，遗留的待打标记直接作废：不得再发召唤指令。
        day = datetime.now().strftime("%Y-%m-%d")
        self.state.data["hehuan_day"] = {"date": day, "summons": 5}
        self.state.data["hehuan_halt"] = day
        self.state.data["hehuan_boss_alive"] = day
        self.state.save()
        out, sent = self._run("hehuan_mozhu", query_replies=())
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(sent, [])
        self.assertIn("用尽", out["why"])
        self.assertNotIn("hehuan_boss_alive", self.state.data)

    def test_hehuan_legacy_halt_backfills_counter(self):
        # 旧版收到次数用尽只写 halt、没改 summons；升级后首轮应补齐历史台账。
        day = datetime.now().strftime("%Y-%m-%d")
        self.state.data["hehuan_day"] = {"date": day, "summons": 3}
        self.state.data["hehuan_halt"] = day
        with mock.patch.object(scheduler, "_sync_counter") as sync, \
             mock.patch.object(scheduler, "record_ledger") as ledger:
            out, sent = self._run("hehuan_mozhu", query_replies=())
        self.assertEqual(out["status"], "skipped")
        self.assertIn("5/5", out["why"])
        self.assertEqual(sent, [])
        self.assertEqual(scheduler._hehuan_summons(self.state, day), 5)
        sync.assert_any_call(self.cfg, self.state, name="hehuan_mozhu")
        self.assertTrue(any(c.kwargs.get("event") == "exhausted"
                            and c.kwargs.get("source") == "legacy_halt"
                            for c in ledger.call_args_list))

    def test_hehuan_panel_with_cooldown_line_attacks(self):
        # 2026-11-26 用户：boss 面板里就写着「下次召唤冷却：30分钟」，旧逻辑当成
        # 召唤失败整晚只查不打 → 面板=boss 在场，必须直接进技能循环。
        panel = ("@龙霸天======双修•合欢魔主======boss:合欢魔主hp:53,000"
                 "规则:每人召唤自己的合欢魔主今日剩余召唤次数:4/5"
                 "BOSS剩余存活:30分0秒下次召唤冷却:30分钟战斗指令:【合欢#a/q/w/e】")
        out, _ = self._run("hehuan_mozhu", query_replies=(
            panel, "合欢#a 造成伤害", "击杀！结算奖励",
        ))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["killed_in"], 2)
        # 面板=已有 boss，不重召；剩余 4/5 同时校准出今天已真实召唤 1 次。
        self.assertEqual(scheduler._hehuan_summons(self.state, datetime.now().strftime("%Y-%m-%d")), 1)

    def test_hehuan_battle_in_progress_attacks_without_summoning(self):
        # 「⚠️你已有合欢魔主，请先完成当前战斗！」→ 不重召唤，直接打，且不占召唤额度
        out, sent = self._run("hehuan_mozhu", query_replies=(
            "⚠️你已有合欢魔主，请先完成当前战斗！", "合欢#a 造成伤害", "击杀 结算奖励",
        ))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["killed_in"], 2)
        day = datetime.now().strftime("%Y-%m-%d")
        self.assertEqual(scheduler._hehuan_summons(self.state, day), 0)
        self.assertNotIn("hehuan_boss_alive", self.state.data)

    def test_hehuan_skipped_rounds_do_not_eat_summon_quota(self):
        # 旧实现拿 task_sent_today 计「今日召唤次数」，4 次空转就把 5 次额度烧完；
        # 现在只数真实召唤成功。
        day = datetime.now().strftime("%Y-%m-%d")
        self.state.data.setdefault("daily_tasks", {}).setdefault("hehuan_mozhu", {})[day] = 5
        self.state.data["hehuan_day"] = {"date": day, "summons": 2}
        self.state.save()
        out, _ = self._run("hehuan_mozhu", query_replies=("合欢魔主已召唤", "击杀 结算奖励"))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(scheduler._hehuan_summons(self.state, day), 3)

    def test_hehuan_full_quota_still_finishes_alive_boss(self):
        # 召唤次数满了但 boss 还活着（上一轮没打死）→ 直接发技能补打，不再发
        # 「合欢魔主」探测（游戏会回「你已有合欢魔主，请先完成当前战斗！」）。
        day = datetime.now().strftime("%Y-%m-%d")
        self.state.data["hehuan_day"] = {"date": day, "summons": 5}
        self.state.data["hehuan_boss_alive"] = day
        out, sent = self._run("hehuan_mozhu", query_replies=("击杀 结算奖励",))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["killed_in"], 1)
        self.assertEqual(scheduler._hehuan_summons(self.state, day), 5)   # 没多召唤
        self.assertNotIn("hehuan_boss_alive", self.state.data)
        self.assertEqual(getattr(self, "query_cmds", [])[0], "合欢#a")

    def test_hehuan_flagged_direct_attack_skips_summon_command(self):
        # 2026-12-20 用户：待打 boss 还在时别再发「合欢魔主」撞「你已有合欢魔主」，
        # 直接连发合欢技能打完。
        day = datetime.now().strftime("%Y-%m-%d")
        self.state.data["hehuan_day"] = {"date": day, "summons": 1}
        self.state.data["hehuan_boss_alive"] = day
        out, _ = self._run("hehuan_mozhu", query_replies=(
            "合欢#a 造成伤害", "击杀 结算奖励",
        ))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["killed_in"], 2)
        cmds = getattr(self, "query_cmds", [])
        self.assertEqual(cmds[:2], ["合欢#a", "合欢#q"])
        self.assertNotIn("合欢魔主", cmds)

    def test_hehuan_unreadable_summon_counts_from_skill_battle_report(self):
        # 召唤回执读不出时先照常发技能；技能战报带「boss累计伤害」再补记真实召唤。
        day = datetime.now().strftime("%Y-%m-%d")
        battle = ("【伏魔掌】造成250280点伤害!敌人:5430976/10000000"
                  "你对boss累计伤害:4569024(100.0%)")
        out, _ = self._run("hehuan_mozhu", query_replies=(
            "", battle, "击杀 结算奖励",
        ))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["killed_in"], 2)
        self.assertEqual(scheduler._hehuan_summons(self.state, day), 1)

    def test_hehuan_unsettled_boss_flagged_for_next_round(self):
        # 10 轮都没结算（技能全在冷却）→ 挂待打标记，下一轮即使额度满了也要接着打
        day = datetime.now().strftime("%Y-%m-%d")
        self.state.data["hehuan_day"] = {"date": day, "summons": 5}
        self.state.data["hehuan_boss_alive"] = day
        self.state.save()
        panel = "boss:合欢魔主 hp:12,000 BATTLE 战斗指令【合欢#a/q】"
        replies = [panel] + ["合欢技能冷却中 cd:00:00:30"] * 10
        out, _ = self._run("hehuan_mozhu", query_replies=tuple(replies))
        self.assertEqual(out["status"], "sent")
        self.assertIsNone(out["killed_in"])
        self.assertEqual(self.state.data.get("hehuan_boss_alive"), day)
        self.assertFalse(scheduler._dd_hehuan_done(self.cfg, self.state))

    def test_hehuan_silent_probe_keeps_attacking_when_boss_alive(self):
        # 2026-12-05 用户：「你已有合欢魔主，请先完成当前战斗」后不发技能——技能回复被
        # 刷屏顶掉/深夜 OCR 漏识别，旧逻辑连续 2 次读不到就停，boss 还活着却不打。
        # 修复：silent 达 3 次插「合欢魔主」探针，boss 还在就清零继续打，直到击杀。
        panel = "boss:合欢魔主 hp:12,000 战斗指令【合欢#a/q】"
        out, _ = self._run("hehuan_mozhu", query_replies=(
            "⚠️你已有合欢魔主，请先完成当前战斗！",  # 召唤查询：alive，进技能循环
            "", "", "",                              # 合欢#a/#q/#a 三次读不到 → silent=3
            panel,                                   # 探针：boss 还活着 → 清零继续
            "合欢#q 造成伤害",                        # 继续打（非击杀、非冷却）
            "击杀 结算奖励",                          # 击杀
        ))
        self.assertEqual(out["status"], "sent")
        self.assertIsNotNone(out["killed_in"], "boss 还活着时不该因读不到回复停手")
        self.assertNotIn("hehuan_boss_alive", self.state.data)

    def test_hehuan_silent_probe_gone_triggers_resummon(self):
        # 连续读不到回复后探针确认 boss 已消散 → 走 gone 当场重召，而不是停手空等下一轮。
        out, _ = self._run("hehuan_mozhu", query_replies=(
            "合欢魔主已召唤",
            "", "", "",                              # 三次技能回复读不到 → silent=3
            "当前没有你召唤的合欢魔主",               # 探针：gone → 当场重召
            "合欢魔主已召唤", "击杀 结算奖励",
        ))
        self.assertEqual(out["status"], "sent")
        self.assertIsNotNone(out["killed_in"])

    def test_routine_dry_run_sends_nothing(self):
        task = next(t for t in self.cfg.tasks if t["name"] == "garden_care")
        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "x", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_send_plain") as boom:
            boom.side_effect = AssertionError("dry-run 不该发指令")
            out = scheduler.execute_task(self.cfg, self.state, task, False)
        self.assertEqual(out["status"], "dry-run")

    def test_unknown_routine_raises(self):
        with self.assertRaises(ValueError):
            scheduler._run_routine(None, None, None, "nope")

    def test_at_task_consumes_slot_after_send(self):
        # 应援 double-fire 回归（2026-11-20 08:00:28/08:00:59 连发两次）：
        # at 任务发送成功后没占掉时点，同一分钟下一次 tick 又命中 due() 重发。
        # 修复：成功后 consume_slot，due() 同分钟不再放行。
        from wxmacro import act
        from datetime import datetime

        fixed = datetime(2026, 11, 20, 8, 0, 15).timestamp()
        task = {"name": "once_at", "command": "签到", "at": ["08:00"]}
        with mock.patch("wxmacro.scheduler.time.time", return_value=fixed), \
             mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(act, "type_into_composer",
                               return_value={"verified": "ocr"}), \
             mock.patch.object(act, "confirm_sent", return_value={"ok": True}), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True,
                                         now=datetime(2026, 11, 20, 8, 0, 15))
        self.assertEqual(out["status"], "sent")
        due, why = self.state.due(task, self.cfg, now=fixed)
        self.assertFalse(due, "同一分钟不该再放行（上次就是这里重发了应援）")

    def test_support_with_default_now_does_not_crash(self):
        # 调度循环调 execute_task 时不传 now，六界应援分支的 now.strftime
        # 在 2026-11-21 18:00 抛 AttributeError 把整条调度带停
        from wxmacro import act
        task = {"name": "lj_s", "command": "应援妖族#1000000",
                "liujie_action": "support", "at": ["18:00"], "log_to": "liujie"}
        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "x", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(act, "type_into_composer",
                               return_value={"verified": "ocr"}), \
             mock.patch.object(act, "confirm_sent", return_value={"ok": True}), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"), \
             mock.patch.object(scheduler, "_query_reply",
                               return_value="六界争霸应援阶段公告"):
            out = scheduler.execute_task(self.cfg, self.state, task, True)
        # 2026-11-25 起「读不出阵营也照押」，这里不再 skipped；关键是别抛 AttributeError
        self.assertIn(out["status"], ("sent", "sent-unconfirmed", "skipped"))

    def test_support_check_appends_when_already_supported(self):
        # 我的阵营回「已应援」→ 双数点自动应援（用户 2026-11-21）：追加同阵营
        # append_amount，可追加不可换阵
        from wxmacro import act
        from datetime import datetime
        fixed = datetime(2026, 11, 20, 10, 0, 15)
        task = {"name": "lj_s", "command": "应援妖族#1000000",
                "liujie_action": "support", "at": ["10:00"]}
        with mock.patch("wxmacro.scheduler.time.time",
                        return_value=fixed.timestamp()), \
             mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_query_reply",
                               return_value="你当前阵营：妖族 累计应援金币：5000000"), \
             mock.patch.object(act, "type_into_composer",
                               return_value={"verified": "ocr"}) as typed, \
             mock.patch.object(act, "confirm_sent", return_value={"ok": True}), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True, now=fixed)
        self.assertEqual(out["status"], "sent")
        typed.assert_called_once()
        self.assertEqual(typed.call_args[0][3], "应援妖族#1000000")
        bet = self.state.data["liujie_bet"]
        self.assertEqual((bet["faction"], bet["amount"], bet["date"]), ("妖", 1000000, "2026-11-20"))
        self.assertEqual(self.state.data["liujie_day_bet"]["total"], 1000000)

    def test_support_append_falls_back_when_faction_unreadable(self):
        # 已应援但阵营读不出 → 2026-11-25 用户改「照押兜底阵营」，不能漏场
        from wxmacro import act
        from datetime import datetime
        fixed = datetime(2026, 11, 20, 12, 0, 15)
        task = {"name": "lj_s", "command": "应援妖族#1000000",
                "liujie_action": "support", "at": ["12:00"]}
        with mock.patch("wxmacro.scheduler.time.time",
                        return_value=fixed.timestamp()), \
             mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_query_reply",
                               return_value="你已应援 累计应援金币：5000000"), \
             mock.patch.object(act, "type_into_composer",
                               return_value={"verified": "ocr"}) as typed, \
             mock.patch.object(act, "confirm_sent", return_value={"ok": True}), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True, now=fixed)
        self.assertIn(out["status"], ("sent", "sent-unconfirmed"))
        typed.assert_called_once()
        self.assertIn("应援", typed.call_args[0][3])

    def test_support_append_over_budget_still_bets(self):
        # 2026-11-25 用户：每场都要参加，daily_budget 只记台账不拦发送
        # （enforce_daily_budget 打开时才恢复「超预算跳过」）
        from wxmacro import act
        from datetime import datetime
        fixed = datetime(2026, 11, 20, 14, 0, 15)
        self.state.data["liujie_day_bet"] = {"date": "2026-11-20", "total": 19500000}
        task = {"name": "lj_s", "command": "应援妖族#1000000",
                "liujie_action": "support", "at": ["14:00"]}
        with mock.patch("wxmacro.scheduler.time.time",
                        return_value=fixed.timestamp()), \
             mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_query_reply",
                               return_value="你当前阵营：妖族 累计应援金币：5000000"), \
             mock.patch.object(act, "type_into_composer",
                               return_value={"verified": "ocr"}) as typed, \
             mock.patch.object(act, "confirm_sent", return_value={"ok": True}), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True, now=fixed)
        self.assertIn(out["status"], ("sent", "sent-unconfirmed"))
        typed.assert_called_once()

    def test_support_append_accumulates_same_day_bet(self):
        # 同日同阵营追加 → liujie_bet.amount 累加、liujie_day_bet.total 累加
        from wxmacro import act
        from datetime import datetime
        fixed = datetime(2026, 11, 20, 16, 0, 15)
        self.state.data["liujie_bet"] = {"faction": "妖", "amount": 8000000,
                                         "date": "2026-11-20", "at": 1}
        self.state.data["liujie_day_bet"] = {"date": "2026-11-20", "total": 8000000}
        task = {"name": "lj_s", "command": "应援妖族#1000000",
                "liujie_action": "support", "at": ["16:00"]}
        with mock.patch("wxmacro.scheduler.time.time",
                        return_value=fixed.timestamp()), \
             mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_query_reply",
                               return_value="你当前阵营：妖族 累计应援金币：9000000"), \
             mock.patch.object(act, "type_into_composer",
                               return_value={"verified": "ocr"}) as typed, \
             mock.patch.object(act, "confirm_sent", return_value={"ok": True}), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True, now=fixed)
        self.assertEqual(out["status"], "sent")
        typed.assert_called_once()
        self.assertEqual(self.state.data["liujie_bet"]["amount"], 9000000)
        self.assertEqual(self.state.data["liujie_day_bet"]["total"], 9000000)

    def test_support_check_bets_when_unsupported(self):
        from wxmacro import act
        from datetime import datetime
        fixed = datetime(2026, 11, 20, 8, 0, 15)
        task = {"name": "lj_s", "command": "应援妖族#1000000",
                "liujie_action": "support", "at": ["08:00"]}
        with mock.patch("wxmacro.scheduler.time.time",
                        return_value=fixed.timestamp()), \
             mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_query_reply",
                               return_value="你本轮尚未应援"), \
             mock.patch.object(act, "type_into_composer",
                               return_value={"verified": "ocr"}) as typed, \
             mock.patch.object(act, "confirm_sent", return_value={"ok": True}), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True, now=fixed)
        self.assertEqual(out["status"], "sent")
        typed.assert_called_once()
        self.assertIn("应援", typed.call_args[0][3])

    def test_support_success_clears_zhengba_halt(self):
        # 2026-11-23 用户：补应援成功后当天争霸应自动恢复，不必等跨天。
        # 现场：13:01 争霸回「未应援」写了 zhengba_halt，14:00 补应援。
        from wxmacro import act
        from datetime import datetime
        fixed = datetime(2026, 11, 20, 14, 0, 15)
        self.state.data["zhengba_halt"] = "2026-11-20"
        self.state.save()
        task = {"name": "lj_s", "command": "应援巫教#10000000",
                "liujie_action": "support", "at": ["14:00"]}
        with mock.patch("wxmacro.scheduler.time.time",
                        return_value=fixed.timestamp()), \
             mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_query_reply",
                               return_value="你本轮尚未应援"), \
             mock.patch.object(act, "type_into_composer",
                               return_value={"verified": "ocr"}), \
             mock.patch.object(act, "confirm_sent", return_value={"ok": True}), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True, now=fixed)
        self.assertEqual(out["status"], "sent")
        self.assertNotIn("zhengba_halt", self.state.data)
        # 落盘也要生效，不能只在内存里 pop（进程重启后才读 state.json）
        self.assertNotIn("zhengba_halt", safety.State(self.cfg).data)

    def test_support_unconfirmed_keeps_zhengba_halt(self):
        # 应援指令没确认成功（OCR 没匹配上）不能误清熔断，否则会白刷一整场争霸
        from wxmacro import act
        from datetime import datetime
        fixed = datetime(2026, 11, 20, 14, 0, 15)
        self.state.data["zhengba_halt"] = "2026-11-20"
        self.state.save()
        task = {"name": "lj_s", "command": "应援巫教#10000000",
                "liujie_action": "support", "at": ["14:00"]}
        with mock.patch("wxmacro.scheduler.time.time",
                        return_value=fixed.timestamp()), \
             mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_query_reply",
                               return_value="你本轮尚未应援"), \
             mock.patch.object(act, "type_into_composer",
                               return_value={"verified": "ocr"}), \
             mock.patch.object(act, "confirm_sent", return_value={"ok": False}), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            scheduler.execute_task(self.cfg, self.state, task, True, now=fixed)
        self.assertEqual(self.state.data.get("zhengba_halt"), "2026-11-20")

    def test_support_check_unreadable_falls_back(self):
        # 我的阵营读不出 → 2026-11-25 用户改「用兜底阵营照押」，不再空过一场
        from wxmacro import act
        from datetime import datetime
        fixed = datetime(2026, 11, 20, 8, 0, 15)
        task = {"name": "lj_s", "command": "应援妖族#1000000",
                "liujie_action": "support", "at": ["08:00"]}
        with mock.patch("wxmacro.scheduler.time.time",
                        return_value=fixed.timestamp()), \
             mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_query_reply", return_value=""), \
             mock.patch.object(act, "type_into_composer",
                               return_value={"verified": "ocr"}) as typed, \
             mock.patch.object(act, "confirm_sent", return_value={"ok": True}), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True, now=fixed)
        self.assertIn(out["status"], ("sent", "sent-unconfirmed"))
        typed.assert_called_once()
        due, _ = self.state.due(task, self.cfg, now=fixed.timestamp())
        self.assertFalse(due, "押出去后要占时点，别同分钟重复押")


class TestWorldbossRoutine(unittest.TestCase):
    """世界boss 24 小时循环（用户 2026-11-20/21/22/23 规则）：死后半小时才召唤、
    活着每轮查「状态」（低血回血+记召唤额度），再按世界boss 独立冷却池把到点的
    e>w>q 连发、a 无 CD 必发；发过的技能写进独立池（本地 600 秒兜底），
    再用连发回复里的技能面板 cd:HH:MM:SS 覆盖，CD 一过就四个技能全发。
    共用 skill_cd 只属于争霸/乱斗，不再连坐世界boss。
    今日已进攻 24/24 后停止技能攻击，次日自动恢复。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="worldboss_exec_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, query_replies=(), wb=None, status_reply=None,
             burst_blob=BOSS_HIT_BLOB, burst_blobs=None, switch_failures=()):
        task = next(t for t in self.cfg.tasks if t["name"] == "worldboss_loop")
        today = time.strftime("%Y-%m-%d")
        if wb is not None or "worldboss" not in self.state.data:
            self.state.data["worldboss"] = wb if wb is not None else {
                "day": today, "alive": None, "ticks": 0,
                "attacks": {"day": today, "count": 0},
            }
        self.state.save()
        replies = iter(query_replies)
        burst_reply_iter = iter(burst_blobs) if burst_blobs is not None else None
        self.bursts = []
        self.switched = []
        self.collect_accepts = []
        self.query_commands = []

        def fake_switch(cfg, win, name):
            self.switched.append(name)
            if name in switch_failures:
                raise RuntimeError("模拟切群失败")
            return True

        def fake_query_reply(cfg, win, scale, text, accept, timeout=30,
                             changed=True, attempts=2, **kw):
            self.query_commands.append(text)
            # 「状态」查询默认回满血（不触发回血），回血场景由 status_reply 覆盖
            if text == "状态":
                return status_reply if status_reply is not None else "生命:157770/157770"
            try:
                return next(replies)
            except StopIteration:
                return ""

        def fake_burst(cfg, win, scale, commands, gap=0.8):
            self.bursts.append(list(commands))
            return [{"command": c, "ok": True, "verified": True} for c in commands]

        def fake_collect(*args, **kwargs):
            self.collect_accepts.append(kwargs.get("accept"))
            if burst_reply_iter is not None:
                return next(burst_reply_iter, "")
            return burst_blob

        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_query_reply", side_effect=fake_query_reply), \
             mock.patch.object(scheduler, "_pre_sky_block", return_value=""), \
             mock.patch.object(scheduler, "_burst_send", side_effect=fake_burst), \
             mock.patch.object(scheduler, "_collect_burst_replies", side_effect=fake_collect), \
             mock.patch.object(scheduler.act, "switch_chat", side_effect=fake_switch), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            return scheduler.execute_task(self.cfg, self.state, task, True)

    def _alive_state(self, ticks=0):
        today = time.strftime("%Y-%m-%d")
        return {"day": today, "alive": True, "ticks": ticks,
                "attacks": {"day": today, "count": 0}}

    def test_probe_alive_then_next_tick_attacks(self):
        # 状态未知（首轮）：发「世界boss」查询，召唤成功回复 → alive
        out = self._run(query_replies=(BOSS_SUMMON_BLOB,))
        self.assertEqual(out["probe"], "alive")
        wb = self.state.data["worldboss"]
        self.assertTrue(wb["alive"])
        # 下一轮：不再查「技能」面板，四个技能直接连发（e>w>q + 无 CD 的 a）
        out = self._run()
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["command"], "boss#e,boss#w,boss#q,boss#a")
        self.assertEqual(out["count"], 4)
        self.assertEqual(self.bursts, [["boss#e", "boss#w", "boss#q", "boss#a"]])

    def test_shared_pool_cooling_does_not_block_worldboss(self):
        # 2026-11-23：争霸/乱斗写进共用 skill_cd 不再连坐世界boss，四个技能照发
        self.state.data["skill_cd"] = {"e": time.time() + 600,
                                       "w": time.time() + 600,
                                       "q": time.time() + 600}
        out = self._run(wb=self._alive_state(ticks=1))
        self.assertEqual(out["command"], "boss#e,boss#w,boss#q,boss#a")
        self.assertEqual(out["count"], 4)

    def test_independent_pool_cooling_skips_only_that_skill(self):
        # 2026-11-25 起世界boss 与秘境共用 skill_cd_shared.json：共用池里 e 没到点
        # → 本轮只连发 w/q/a（乱斗的 state.json skill_cd 不再连坐世界boss）
        scheduler._save_shared_skill_pool(self.cfg, {"e": time.time() + 600})
        out = self._run(wb=self._alive_state(ticks=1))
        self.assertEqual(out["command"], "boss#w,boss#q,boss#a")
        self.assertEqual(out["count"], 3)

    def test_cast_writes_independent_pool_and_leaves_shared_untouched(self):
        # 世界boss 写共用文件 skill_cd_shared.json（本地兜底），乱斗的 skill_cd 不动
        now = time.time()
        self.state.data["skill_cd"] = {"q": now + 999}
        self._run(wb=self._alive_state(ticks=1))
        pool = scheduler._shared_skill_pool(self.cfg)
        cd = scheduler._skill_cd_sec(self.cfg, "worldboss")
        for key in ("e", "w", "q"):
            self.assertGreater(pool[key], now + cd - 5)
            self.assertLess(pool[key], now + cd + 5)
        self.assertNotIn("a", pool)
        self.assertEqual(self.state.data["skill_cd"], {"q": now + 999})
        # 下一轮：e/w/q 都在冷却，只剩 a 必发
        out = self._run(wb=self._alive_state(ticks=2))
        self.assertEqual(out["command"], "boss#a")

    def test_board_available_clears_pool_next_round_all_four(self):
        # 用户 2026-11-23：CD 过了就打四个技能。连发回复面板显示「可用/数值」
        # → 清掉共用池，下一轮四个技能立刻连发，不再锁 10 分钟。
        self._run(wb=self._alive_state(ticks=1),
                  burst_blob=BOSS_HIT_BLOB + SKILL_BOARD_BLOB)
        self.assertEqual(scheduler._shared_skill_pool(self.cfg), {})
        out = self._run(wb=self._alive_state(ticks=2))
        self.assertEqual(out["command"], "boss#e,boss#w,boss#q,boss#a")
        self.assertEqual(out["count"], 4)

    def test_real_cd_board_shortens_fallback_to_seconds(self):
        # 面板 cd:HH:MM:SS 是墙钟到点时刻，实测只差几十秒，不是 600 秒
        now = time.time()
        blob = ("=====我的技能=====【神威斩】cd:00:26:44【天帝之怒】cd:00:26:50"
                "【神恩浩荡】cd:00:27:06【天道裁决】cd:00:27:12【回血】可用")
        self._run(wb=self._alive_state(ticks=1),
                  burst_blob=BOSS_HIT_BLOB + blob)
        pool = scheduler._shared_skill_pool(self.cfg)
        cd = scheduler._skill_cd_sec(self.cfg, "worldboss")
        for key in ("q", "w", "e"):
            # 面板的墙钟得数覆盖了本地兜底（值不再是 now+兜底秒数）
            self.assertNotAlmostEqual(pool[key], now + cd, delta=5)
        self.assertNotIn("a", pool)

    def test_not_in_group_after_retry_marks_unknown_no_summon(self):
        # 2026-12-14：「需在召唤它的群内战斗」= boss 活在别的群。切回 boss 群
        # 仍被拒 → 状态未知、不写召唤冷却（旧逻辑曾把活 boss 误判成「召唤冷却
        # 34 分钟」，半个多小时没人打）。
        # 2026-12-19 用户：各群都没可打 Boss 时不能干等，下轮直接发「世界boss」召唤。
        out = self._run(wb=self._alive_state(ticks=1), burst_blob=BOSS_NOT_IN_GROUP_BLOB,
                        query_replies=(BOSS_SUMMON_BLOB,))
        self.assertEqual(out["status"], "sent")
        self.assertIn("下轮重新探测", out["why"])
        wb = self.state.data["worldboss"]
        self.assertIsNone(wb["alive"])
        self.assertEqual(wb.get("need_summon"), 1)
        self.assertIsNone(wb.get("dead_at"))
        self.assertFalse(wb.get("summon_at"))
        # 重探到 boss 存活 → 恢复攻击
        out2 = self._run(wb=wb, query_replies=(BOSS_SUMMON_BLOB,))
        self.assertEqual(out2["probe"], "alive")
        self.assertEqual(self.query_commands.count("世界boss"), 1)
        out3 = self._run(wb=self.state.data["worldboss"])
        self.assertEqual(out3["command"], "boss#e,boss#w,boss#q,boss#a")

    def test_not_in_group_rotates_other_groups_then_summons(self):
        # 2026-12-19 用户：被拒要么切换其他群发技能，要么发「世界boss」。
        # 先把没试过的白名单群挨个切过去打，全都没 Boss 就放下 need_summon，
        # 下一轮发「世界boss」召唤/查询。
        first = "部落4~15本①群"
        old = dict(scheduler._GROUP_STATE)
        self.addCleanup(scheduler._GROUP_STATE.update, old)
        scheduler._GROUP_STATE.update(name=first, silent_since=time.time())
        with mock.patch.object(scheduler.safety, "target_needles",
                               return_value=[first, "群2", "群3"]):
            out = self._run(wb=self._alive_state(ticks=1),
                            burst_blob=BOSS_NOT_IN_GROUP_BLOB)
        self.assertEqual(self.switched, [first, "群2", "群3"])
        self.assertEqual(len(self.bursts), 4)
        self.assertEqual(self.query_commands.count("世界boss"), 0)
        wb = self.state.data["worldboss"]
        self.assertIsNone(wb["alive"])
        self.assertEqual(wb.get("need_summon"), 1)
        self.assertFalse(wb["rotation_active"])
        self.assertIn("下轮重新探测并召唤世界boss", out["why"])
        # 下一轮立刻发「世界boss」，回复存活 → 开始攻击
        out2 = self._run(wb=wb, query_replies=(BOSS_SUMMON_BLOB,))
        self.assertEqual(out2["probe"], "alive")
        self.assertEqual(self.query_commands.count("世界boss"), 1)
        self.assertEqual(self.bursts, [])

    def test_not_in_group_summons_even_on_travel_round(self):
        # 各群都没 Boss 放下 need_summon 后，赶路轮也不能再盲发一轮空技能，
        # 必须先发「世界boss」。
        wb = self._alive_state(ticks=1)
        wb.update(alive=None, need_summon=1)
        token = scheduler._worldboss_travel_ctx.set(True)
        try:
            out = self._run(wb=wb, query_replies=(BOSS_SUMMON_BLOB,))
        finally:
            scheduler._worldboss_travel_ctx.reset(token)
        self.assertEqual(self.bursts, [])
        self.assertEqual(self.query_commands, ["世界boss"])
        self.assertEqual(out["probe"], "alive")

    def test_not_in_group_does_not_wait_summon_min(self):
        # 关键：本群无 boss ≠ 我打死了 boss，不该等半小时召唤冷却
        wb = self._alive_state(ticks=1)
        wb["dead_at"] = None
        out = self._run(wb=wb, burst_blob=BOSS_NOT_IN_GROUP_BLOB)
        self.assertNotEqual(out["status"], "skipped")
        self.assertIsNone(self.state.data["worldboss"].get("dead_at"))

    def test_not_in_group_retries_after_switching_to_default_group(self):
        """2026-12-13 用户「怎么不打世界boss」：被拒常是停在榜单群/百级群，
        boss 其实活在默认群 —— 先切回默认群重打一轮，别直接判本群无 boss。"""
        wb = self._alive_state(ticks=1)
        out = self._run(wb=wb, burst_blob=BOSS_NOT_IN_GROUP_BLOB,
                        query_replies=(BOSS_SUMMON_BLOB,))
        self.assertEqual(self.switched, ["部落4~15本①群"])
        self.assertEqual(len(self.bursts), 2)        # 切群后重打一次才走召唤
        self.assertEqual(self.state.data["worldboss"].get("group_retry"), 0)

    def test_retry_uses_remembered_boss_group(self):
        # 记下的 boss 群优先于默认群（boss 可能召唤在非默认群）；
        # 仍被拒再轮换其他白名单群（2026-12-19 用户：切换其他群发）。
        wb = self._alive_state(ticks=1)
        wb["boss_group"] = "柴鸡部落宗门群"
        self._run(wb=wb, burst_blob=BOSS_NOT_IN_GROUP_BLOB)
        self.assertEqual(self.switched[0], "柴鸡部落宗门群")
        self.assertEqual(self.switched, ["柴鸡部落宗门群", "部落4~15本①群"])
        wb2 = self.state.data["worldboss"]
        self.assertIsNone(wb2["alive"])
        self.assertEqual(wb2.get("need_summon"), 1)

    def test_group_retry_resets_silence_timer(self):
        # 2026-12-14：切回 boss 群必须重置 180 秒沉默计时，否则几秒后就被旧计时切走
        old = dict(scheduler._GROUP_STATE)
        self.addCleanup(scheduler._GROUP_STATE.update, old)
        scheduler._GROUP_STATE.update(name="某榜单群", silent_since=time.time() - 999)
        wb = self._alive_state(ticks=1)
        wb["boss_group"] = "柴鸡部落宗门群"
        with mock.patch.object(scheduler.safety, "target_needles",
                               return_value=["柴鸡部落宗门群"]):
            self._run(wb=wb, burst_blob=BOSS_NOT_IN_GROUP_BLOB)
        self.assertEqual(scheduler._GROUP_STATE.get("name"), "柴鸡部落宗门群")
        self.assertGreater(scheduler._GROUP_STATE.get("silent_since") or 0, time.time() - 30)

    def test_auto_switch_suppressed_during_worldboss_round(self):
        # 世界boss 轮次内禁止 180 秒沉默自动切群
        token = scheduler._worldboss_round_ctx.set(True)
        try:
            self.assertFalse(scheduler._note_group_silent(self.cfg))
        finally:
            scheduler._worldboss_round_ctx.reset(token)

    def test_probe_returns_to_boss_group(self):
        # 状态未知重探时先回 boss 群，避免在榜单群把活 boss 误读成召唤冷却
        old = dict(scheduler._GROUP_STATE)
        self.addCleanup(scheduler._GROUP_STATE.update, old)
        scheduler._GROUP_STATE.update(name="某榜单群", silent_since=time.time())
        today = time.strftime("%Y-%m-%d")
        wb = {"day": today, "alive": None, "ticks": 0,
              "attacks": {"day": today, "count": 0}, "boss_group": "柴鸡部落宗门群"}
        out = self._run(wb=wb, query_replies=(BOSS_SUMMON_BLOB,))
        self.assertIn("柴鸡部落宗门群", self.switched)
        self.assertEqual(out["probe"], "alive")

    def test_attack_uses_worldboss_specific_reply_filter(self):
        self._run(wb=self._alive_state(ticks=1))
        self.assertIs(self.collect_accepts[-1], scheduler._is_worldboss_attack_reply)
        self.assertFalse(scheduler._is_worldboss_attack_reply("任务灵材已采齐，发送【提交任务】"))
        self.assertFalse(scheduler._is_worldboss_attack_reply("已拥有称号[12]，佩戴#称号名称"))
        self.assertTrue(scheduler._is_worldboss_attack_reply(BOSS_HIT_BLOB))
        self.assertTrue(scheduler._is_worldboss_attack_reply(BOSS_NOT_IN_GROUP_BLOB))

    def test_all_skills_silent_reprobes(self):
        # 连发后一条回复都没读到（boss 可能已死/刷屏顶掉）→ 不判死，转查询重探
        out = self._run(wb=self._alive_state(ticks=1), burst_blob="")
        self.assertIsNone(self.state.data["worldboss"]["alive"])
        self.assertIn("转查询", out["why"])
        self.assertEqual(out["count"], 4)  # 四条指令都发出去了

    def test_low_hp_heals_before_attack(self):
        # 「状态」血量 40% < 50% 阈值 → 先发「回血」再连发技能
        now = time.time()
        out = self._run(query_replies=("回血成功",),
                        wb=self._alive_state(ticks=1),
                        status_reply="生命:40000/100000")
        self.assertEqual(out["command"], "boss#e,boss#w,boss#q,boss#a")
        wb = self.state.data["worldboss"]
        self.assertGreater(wb["heal_cast"], now)
        self.assertEqual(wb["attacks"]["count"], 4)

    def test_healthy_hp_skips_heal(self):
        out = self._run(wb=self._alive_state(ticks=1),
                        status_reply="生命:90000/100000")
        self.assertEqual(out["command"], "boss#e,boss#w,boss#q,boss#a")
        self.assertNotIn("heal_cast", self.state.data["worldboss"])

    def test_hp_unreadable_skips_heal(self):
        out = self._run(wb=self._alive_state(ticks=1),
                        status_reply="状态回复 今日进攻:5/24")
        self.assertEqual(out["command"], "boss#e,boss#w,boss#q,boss#a")
        self.assertNotIn("heal_cast", self.state.data["worldboss"])

    def test_heal_cooling_skips_recast(self):
        # 回血冷却内「状态」仍每轮查（额度/血量），但不再重复发「回血」
        now = time.time()
        wb = self._alive_state(ticks=1)
        wb["heal_cast"] = now + 600
        out = self._run(wb=wb, status_reply="生命:40000/100000")
        self.assertEqual(out["command"], "boss#e,boss#w,boss#q,boss#a")
        self.assertEqual(self.state.data["worldboss"]["heal_cast"], now + 600)

    def test_kill_then_existing_boss_stays_and_attacks(self):
        # 2026-12-17：击杀后先原地发一次「世界boss」；已有 Boss 就原地续打。
        first = "部落4~15本①群"
        old = dict(scheduler._GROUP_STATE)
        self.addCleanup(scheduler._GROUP_STATE.update, old)
        scheduler._GROUP_STATE.update(name=first, silent_since=time.time())
        out = self._run(wb=self._alive_state(ticks=1),
                        query_replies=(BOSS_ALIVE_BLOB,),
                        burst_blobs=(BOSS_KILL_BLOB, BOSS_HIT_BLOB))
        self.assertEqual(self.query_commands.count("世界boss"), 1)
        self.assertEqual(self.switched, [])
        self.assertEqual(self.bursts[-1], ["boss#a"])
        self.assertEqual(out["hp"], 9725030)
        self.assertTrue(self.state.data["worldboss"]["alive"])

    def test_kill_then_summon_success_stays_and_attacks(self):
        # 成功召唤同样是 alive：不得重复召唤，留在本群继续发技能。
        first = "部落4~15本①群"
        old = dict(scheduler._GROUP_STATE)
        self.addCleanup(scheduler._GROUP_STATE.update, old)
        scheduler._GROUP_STATE.update(name=first, silent_since=time.time())
        out = self._run(wb=self._alive_state(ticks=1),
                        query_replies=(BOSS_SUMMON_BLOB,),
                        burst_blobs=(BOSS_KILL_BLOB, BOSS_HIT_BLOB))
        self.assertEqual(self.query_commands.count("世界boss"), 1)
        self.assertEqual(self.switched, [])
        self.assertEqual(out["hp"], 9725030)
        self.assertFalse(self.state.data["worldboss"]["rotation_active"])

    def test_kill_then_cooldown_switches_group_and_preserves_retry(self):
        # 明确召唤冷却才切下一群；换群不清技能 CD，所以补发无 CD 的 a。
        first = "部落4~15本①群"
        old = dict(scheduler._GROUP_STATE)
        self.addCleanup(scheduler._GROUP_STATE.update, old)
        scheduler._GROUP_STATE.update(name=first, silent_since=time.time())
        with mock.patch.object(scheduler.safety, "target_needles",
                               return_value=[first, "群2"]):
            out = self._run(wb=self._alive_state(ticks=1),
                            query_replies=("世界 BOSS 召唤冷却中，剩余 39分9秒",),
                            burst_blobs=(BOSS_KILL_BLOB, BOSS_HIT_BLOB))
        self.assertEqual(self.query_commands.count("世界boss"), 1)
        self.assertEqual(self.switched, ["群2"])
        self.assertEqual(self.bursts[-1], ["boss#a"])
        self.assertEqual(out["hp"], 9725030)

    def test_kill_then_unknown_reply_waits_without_switch(self):
        # 读不到有效状态时不盲目再召唤或切群，下一轮按节流重探。
        out = self._run(wb=self._alive_state(ticks=1),
                        query_replies=("无法识别的回执",),
                        burst_blob=BOSS_KILL_BLOB)
        self.assertEqual(out["probe"], "unclear")
        self.assertEqual(self.query_commands.count("世界boss"), 1)
        self.assertEqual(self.switched, [])
        self.assertIsNone(self.state.data["worldboss"]["alive"])

    def test_kill_then_cooldown_without_other_groups_keeps_summon_at(self):
        # 没有其他群可切时也要保留真实冷却，不能退回固定半小时等待。
        first = "部落4~15本①群"
        old = dict(scheduler._GROUP_STATE)
        self.addCleanup(scheduler._GROUP_STATE.update, old)
        scheduler._GROUP_STATE.update(name=first, silent_since=time.time())
        before = time.time()
        with mock.patch.object(scheduler.safety, "target_needles", return_value=[first]):
            self._run(wb=self._alive_state(ticks=1),
                      query_replies=("世界 BOSS 召唤冷却中，剩余 39分9秒",),
                      burst_blob=BOSS_KILL_BLOB)
        wb = self.state.data["worldboss"]
        self.assertEqual(self.switched, [])
        self.assertFalse(wb["alive"])
        self.assertIsNone(wb["dead_at"])
        self.assertGreaterEqual(wb["summon_at"], before + 39 * 60 + 9 + 5)
        self.assertLess(wb["summon_at"], time.time() + 39 * 60 + 9 + 6)

    def test_kill_then_dead_without_countdown_uses_fallback(self):
        # 死亡回执没有剩余时间时保留原有 dead_at + summon_min 兜底。
        first = "部落4~15本①群"
        old = dict(scheduler._GROUP_STATE)
        self.addCleanup(scheduler._GROUP_STATE.update, old)
        scheduler._GROUP_STATE.update(name=first, silent_since=time.time())
        before = time.time()
        with mock.patch.object(scheduler.safety, "target_needles", return_value=[first]):
            self._run(wb=self._alive_state(ticks=1),
                      query_replies=("每日魔王已消失",),
                      burst_blob=BOSS_KILL_BLOB)
        wb = self.state.data["worldboss"]
        self.assertFalse(wb["alive"])
        self.assertIsNone(wb["summon_at"])
        self.assertGreaterEqual(wb["dead_at"], before)

    def test_kill_switches_next_group_and_attacks(self):
        # 本群击杀后先查询/召唤；回复冷却才自动切下一个群继续发技能。
        first = "部落4~15本①群"
        old = dict(scheduler._GROUP_STATE)
        self.addCleanup(scheduler._GROUP_STATE.update, old)
        scheduler._GROUP_STATE.update(name=first, silent_since=time.time())
        with mock.patch.object(scheduler.safety, "target_needles",
                               return_value=[first, "群2", "群3"]):
            out = self._run(wb=self._alive_state(ticks=1),
                            query_replies=("世界 BOSS 召唤冷却中，剩余 39分9秒",),
                            burst_blobs=(BOSS_KILL_BLOB, BOSS_HIT_BLOB))
        self.assertEqual(self.switched, ["群2"])
        self.assertEqual(self.bursts, [
            ["boss#e", "boss#w", "boss#q", "boss#a"],
            ["boss#a"],  # 换群不清共用冷却，只补发无 CD 的 a
        ])
        wb = self.state.data["worldboss"]
        self.assertTrue(wb["alive"])
        self.assertEqual(wb["boss_group"], "群2")
        self.assertFalse(wb["rotation_active"])
        self.assertEqual(wb["rotation_queue"], [])
        self.assertEqual(out["hp"], 9725030)

    def test_kill_reply_with_beaten_wording_switches_group(self):
        # 2026-12-15 实测击杀回执是「被击败/群内boss战已结束」，同一块还有
        # 「造成伤害」。旧逻辑判 alive → 原群空发技能被机器人拒，白等 7 分钟。
        first = "部落4~15本①群"
        old = dict(scheduler._GROUP_STATE)
        self.addCleanup(scheduler._GROUP_STATE.update, old)
        scheduler._GROUP_STATE.update(name=first, silent_since=time.time())
        with mock.patch.object(scheduler.safety, "target_needles",
                               return_value=[first, "群2"]):
            self._run(wb=self._alive_state(ticks=1),
                      query_replies=("世界 BOSS 召唤冷却中，剩余 39分9秒",),
                      burst_blobs=(BOSS_KILL_BEATEN_BLOB, BOSS_HIT_BLOB))
        self.assertEqual(self.switched, ["群2"])
        self.assertEqual(self.state.data["worldboss"]["boss_group"], "群2")

    def test_rotation_rejection_moves_to_following_group(self):
        # 下一个群没有可攻击 Boss：不重切旧群、不召唤，继续往后找存活 Boss。
        first = "部落4~15本①群"
        old = dict(scheduler._GROUP_STATE)
        self.addCleanup(scheduler._GROUP_STATE.update, old)
        scheduler._GROUP_STATE.update(name=first, silent_since=time.time())
        with mock.patch.object(scheduler.safety, "target_needles",
                               return_value=[first, "群2", "群3"]):
            self._run(wb=self._alive_state(ticks=1),
                      query_replies=("世界 BOSS 召唤冷却中，剩余 39分9秒",),
                      burst_blobs=(BOSS_KILL_BLOB, BOSS_NOT_IN_GROUP_BLOB, BOSS_HIT_BLOB))
        self.assertEqual(self.switched, ["群2", "群3"])
        self.assertEqual(len(self.bursts), 3)
        self.assertEqual(self.state.data["worldboss"]["boss_group"], "群3")
        self.assertEqual(self.query_commands.count("世界boss"), 1)

    def test_rotation_switch_failure_skips_group(self):
        # 单群切换失败只记账并跳过，不能中断后续群攻击。
        first = "部落4~15本①群"
        old = dict(scheduler._GROUP_STATE)
        self.addCleanup(scheduler._GROUP_STATE.update, old)
        scheduler._GROUP_STATE.update(name=first, silent_since=time.time())
        with mock.patch.object(scheduler.safety, "target_needles",
                               return_value=[first, "坏群", "好群"]):
            self._run(wb=self._alive_state(ticks=1), switch_failures=("坏群",),
                      query_replies=("世界 BOSS 召唤冷却中，剩余 39分9秒",),
                      burst_blobs=(BOSS_KILL_BLOB, BOSS_HIT_BLOB))
        self.assertEqual(self.switched, ["坏群", "好群"])
        self.assertEqual(self.state.data["worldboss"]["boss_group"], "好群")
        self.assertTrue(self.state.data["worldboss"]["alive"])

    def test_rotation_exhausted_preserves_real_cooldown(self):
        # 全部群都没有存活 Boss：停止本轮，保留本群真实召唤冷却到点重试。
        first = "部落4~15本①群"
        old = dict(scheduler._GROUP_STATE)
        self.addCleanup(scheduler._GROUP_STATE.update, old)
        scheduler._GROUP_STATE.update(name=first, silent_since=time.time())
        with mock.patch.object(scheduler.safety, "target_needles",
                               return_value=[first, "群2", "群3"]):
            out = self._run(wb=self._alive_state(ticks=1),
                            query_replies=("世界 BOSS 召唤冷却中，剩余 39分9秒",),
                            burst_blobs=(BOSS_KILL_BLOB, BOSS_NOT_IN_GROUP_BLOB,
                                         BOSS_NOT_IN_GROUP_BLOB))
        self.assertEqual(self.switched, ["群2", "群3"])
        self.assertIn("各群均无存活", out["why"])
        wb = self.state.data["worldboss"]
        self.assertFalse(wb["alive"])
        self.assertIsNone(wb["dead_at"])
        self.assertIsNotNone(wb["summon_at"])
        self.assertFalse(wb["rotation_active"])
        self.assertEqual(self.query_commands.count("世界boss"), 1)

    def test_unreadable_hit_reply_reprobes_next_tick(self):
        # 连发后读到的是别的消息（已死/刷屏顶掉）→ 转查询模式
        out = self._run(wb=self._alive_state(ticks=1), burst_blob=MISSION_STATUS_BLOB)
        self.assertIsNone(self.state.data["worldboss"]["alive"])
        self.assertIn("转查询", out["why"])

    def test_dead_waits_summon_min(self):
        now = time.time()
        out = self._run(wb={"day": time.strftime("%Y-%m-%d"), "alive": False,
                            "dead_at": now - 60, "attacks": {"count": 0}})
        self.assertEqual(out["status"], "skipped")
        self.assertIn("可再召唤", out["why"])

    def test_dead_after_summon_min_probes(self):
        now = time.time()
        out = self._run(query_replies=("召唤冷却中，请稍后再来",),
                        wb={"day": time.strftime("%Y-%m-%d"), "alive": False,
                            "dead_at": now - 2000, "attacks": {"count": 0}})
        self.assertEqual(out["probe"], "dead")
        self.assertFalse(self.state.data["worldboss"]["alive"])

    def test_parse_boss_summon_left(self):
        self.assertEqual(scheduler.parse_boss_summon_left(
            "世界boss召唤冷却中,剩余1分23秒"), 83)
        self.assertEqual(scheduler.parse_boss_summon_left(
            "召唤冷却中，剩余30秒"), 30)
        self.assertEqual(scheduler.parse_boss_summon_left(
            "召唤冷却中，剩余1小时2分3秒"), 3723)
        self.assertIsNone(scheduler.parse_boss_summon_left("boss 已死"))
        self.assertIsNone(scheduler.parse_boss_summon_left(""))

    def test_summon_cooldown_retries_by_game_remaining(self):
        # 2026-12-09 用户：游戏回「世界boss召唤冷却中,剩余1分23秒」时不能
        # 按 summon_min 死等 30 分钟，要按游戏给的剩余冷却到点重试。
        out = self._run(query_replies=("世界boss召唤冷却中,剩余1分23秒",),
                        wb={"day": time.strftime("%Y-%m-%d"), "alive": False,
                            "dead_at": time.time() - 2000,
                            "attacks": {"count": 0}})
        self.assertEqual(out["probe"], "dead")
        wb = self.state.data["worldboss"]
        self.assertIsNone(wb["dead_at"])
        self.assertGreater(wb["summon_at"] - time.time(), 0)
        self.assertLessEqual(wb["summon_at"] - time.time(), 88)

    def test_summon_at_due_bypasses_attempt_min(self):
        now = time.time()
        today = time.strftime("%Y-%m-%d")
        out = self._run(wb={"day": today, "alive": False, "summon_at": now + 60,
                            "last_summon_try": now - 10,
                            "attacks": {"count": 0}})
        self.assertEqual(out["status"], "skipped")
        self.assertIn("召唤冷却中", out["why"])
        # 到点后：即使 attempt_min 未过也要立刻发「世界boss」
        out2 = self._run(query_replies=(BOSS_SUMMON_BLOB,),
                         wb={"day": today, "alive": False, "summon_at": now - 1,
                             "last_summon_try": now - 10,
                             "attacks": {"count": 0}})
        self.assertEqual(out2["probe"], "alive")

    def test_probe_throttled_by_attempt_min(self):
        now = time.time()
        out = self._run(wb={"day": time.strftime("%Y-%m-%d"), "alive": None,
                            "last_summon_try": now - 60, "attacks": {"count": 0}})
        self.assertEqual(out["status"], "skipped")
        self.assertIn("刚发过", out["why"])

    def test_quota_parsed_from_status(self):
        # 实测格式：世界boss:今日已进攻1/24场（24=每天召唤上限）
        self.assertEqual(scheduler.parse_boss_quota("世界boss:今日已进攻1/24场"), (1, 24))
        self.assertEqual(scheduler.parse_boss_quota("今日进攻:5/24"), (5, 24))
        self.assertEqual(scheduler.parse_boss_quota("今日已召唤 23/24"), (23, 24))
        self.assertIsNone(scheduler.parse_boss_quota("生命:157770/157770"))
        self.assertIsNone(scheduler.parse_boss_quota(""))

    def test_quota_has_room_keeps_attacking_past_old_cap(self):
        # 未满 24/24 时，技能冷却好了就继续打
        today = time.strftime("%Y-%m-%d")
        wb = self._alive_state(ticks=1)
        wb["attacks"] = {"day": today, "count": 20}
        out = self._run(wb=wb, status_reply="世界boss:今日已进攻20/24场")
        self.assertEqual(out["command"], "boss#e,boss#w,boss#q,boss#a")
        self.assertEqual(self.state.data["worldboss"]["attacks"]["count"], 24)

    def test_quota_full_stops_attacks(self):
        # 用户 2026-12-05：24/24 是今日进攻上限，满额后连无 CD 的 a 也不能发。
        today = time.strftime("%Y-%m-%d")
        wb = self._alive_state(ticks=1)
        wb["attacks"] = {"day": today, "count": 24}
        out = self._run(wb=wb, status_reply="生命:40000/100000 世界boss:今日已进攻24/24场")
        self.assertEqual(out["status"], "skipped")
        self.assertIn("24/24", out["why"])
        self.assertEqual(self.bursts, [])
        self.assertEqual(self.state.data["worldboss"]["attacks"]["count"], 24)
        self.assertEqual(self.state.data["worldboss"]["quota_used"], 24)
        self.assertTrue(self.state.data["worldboss"]["quota_full_seen"])
        self.assertNotIn("heal_cast", self.state.data["worldboss"])

    def test_quota_full_cached_stops_attacks_when_status_unreadable(self):
        # 已确认满额后，即使后续「状态」OCR 失败也不能恢复发技能。
        today = time.strftime("%Y-%m-%d")
        wb = self._alive_state(ticks=1)
        wb.update(quota_used=24, quota_total=24, quota_full_seen=True)
        wb["attacks"] = {"day": today, "count": 24}
        out = self._run(wb=wb, status_reply="")
        self.assertEqual(out["status"], "skipped")
        self.assertIn("24/24", out["why"])
        self.assertEqual(self.bursts, [])
        self.assertEqual(self.state.data["worldboss"]["attacks"]["count"], 24)

    def test_summon_quota_full_slows_probes(self):
        # 召唤达上限：探测间隔拉长到 summon_max_wait_sec，不再每 10 分钟点一次召唤
        now = time.time()
        today = time.strftime("%Y-%m-%d")
        out = self._run(wb={"day": today, "alive": False, "dead_at": now - 2000,
                            "last_summon_try": now - 700, "quota_used": 24, "quota_total": 24,
                            "attacks": {"day": today, "count": 0}})
        self.assertEqual(out["status"], "skipped")
        self.assertIn("刚发过", out["why"])

    def test_summon_quota_not_full_probes_normally(self):
        # 召唤没到上限：探测间隔照常 attempt_min，700 秒前发过也能再发
        now = time.time()
        today = time.strftime("%Y-%m-%d")
        out = self._run(query_replies=(BOSS_SUMMON_BLOB,),
                        wb={"day": today, "alive": False, "dead_at": now - 2000,
                            "last_summon_try": now - 700, "quota_used": 23, "quota_total": 24,
                            "attacks": {"day": today, "count": 0}})
        self.assertEqual(out["probe"], "alive")

    def test_lunhui_reply_does_not_halt(self):
        # 2026-11-27：轮回boss 是独立任务，boss#a 回复里出现「轮回boss战斗
        # 进行中/继续攻击」也只是群消息，不该让 worldboss 全天停打。
        out = self._run(wb=self._alive_state(ticks=1), burst_blob=BOSS_LUNHUI_BLOB)
        self.assertNotEqual(out["status"], "skipped")
        wb = self.state.data["worldboss"]
        self.assertIsNone(wb.get("halt"))
        self.assertIsNone(wb.get("halt_day"))

    def test_lunhui_report_does_not_halt(self):
        # 凌晨轮回boss流水线的战报播报（被击败/战已结束）同样不影响 worldboss。
        out = self._run(wb=self._alive_state(ticks=1), burst_blob=BOSS_LUNHUI_REPORT_BLOB)
        self.assertNotEqual(out["status"], "skipped")
        wb = self.state.data["worldboss"]
        self.assertIsNone(wb.get("halt"))
        self.assertIsNone(wb.get("halt_day"))

    def test_day_rollover_resets_state(self):
        yesterday = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
        out = self._run(query_replies=(BOSS_SUMMON_BLOB,),
                        wb={"day": yesterday, "alive": True, "ticks": 9, "dead_at": 1,
                            "quota_used": 24, "quota_total": 24, "quota_full_seen": True,
                            "attacks": {"day": yesterday, "count": 15}})
        wb = self.state.data["worldboss"]
        self.assertEqual(wb["day"], time.strftime("%Y-%m-%d"))
        self.assertIsNone(wb["dead_at"])
        self.assertIsNone(wb["quota_used"])
        self.assertIsNone(wb["quota_total"])
        self.assertFalse(wb["quota_full_seen"])
        self.assertEqual(wb["attacks"]["count"], 0)
        self.assertEqual(out["probe"], "alive")


DAGUAI_SUMMON_BLOB = (
    "@龙霸天 🐺 阴影中窜出一只凶兽，拦住了你的去路！【怪物档案】"
    "【龙骨守卫】Lv.107 生命值53500/53500 状态完好，蓄势待发 "
    "【boss#a】普攻 【boss#q/w/e】技能 【逃跑】"
)


class TestDaguaiAttackRoutine(unittest.TestCase):
    """2026-11-27：发完「打怪」召唤出怪后，接着按共用冷却池连发 boss#a/q/w/e。
    2026-11-29 用户：打怪优先于双修——每次先「结束双修」→「进入副本#10」→ 打怪。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="daguai_routine_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        yaml = YAML.replace(
            "- {name: daguai, command: 打怪, interval_sec: 1860, daily_max: 8}",
            "- {name: daguai, command: 打怪, interval_sec: 1860, daily_max: 8, routine: daguai}")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(yaml)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, summon_blob=DAGUAI_SUMMON_BLOB, hit_blob=BOSS_HIT_BLOB, pool=None,
             role_blob=None, enter_reply="", send_ok=True, plain_ok=True, status_blob=None,
             reject_times=2):
        task = next(t for t in self.cfg.tasks if t["name"] == "daguai")
        if role_blob is None:
            # 默认 107 级 → 第 10 层
            role_blob = ROLE_BLOB.replace("等级：105", "等级：107")
        if pool is not None:
            with open(os.path.join(self.cfg.state_dir, scheduler.SHARED_SKILL_CD_FILE),
                      "w", encoding="utf-8") as fh:
                json.dump(pool, fh)
        self.plains, self.bursts = [], []
        self.collect_accepts = []

        def fake_send_plain(cfg, win, scale, text, wait=1.5):
            self.plains.append(text)
            return {"command": text, "ok": plain_ok, "verified": True}

        collect_calls = [0]
        heal = "双修" in (enter_reply or "") or "正在副本中" in (enter_reply or "")
        toosimple = "太简单" in (enter_reply or "") or "更高层数" in (enter_reply or "")

        def fake_collect(cfg, win, pre_block, want=4, settle=1.2, timeout=5.0, accept=None):
            # 第1次=结束双修回执，第2次=进副本回执；进副本被拦触发自愈时
            # 第3/4次=补指令与重进的回执；层数被拒抬层重试时第3次=仍被拒、
            # 第4次=通过；之后=召唤回复、技能回复。
            self.collect_accepts.append(accept)
            collect_calls[0] += 1
            n = collect_calls[0]
            if n == 1:
                return ""
            if n == 2:
                return enter_reply
            if heal and n in (3, 4):
                return ""
            if toosimple and n < 2 + reject_times:
                return enter_reply        # 抬层仍被拒
            if n == 3 + (reject_times if toosimple else 0) + (2 if heal else 0):
                return summon_blob
            return hit_blob

        def fake_burst(cfg, win, scale, commands, gap=0.8):
            self.bursts.append(list(commands))
            return [{"command": c, "ok": send_ok, "verified": True} for c in commands]

        def fake_query(cfg, win, scale, text, accept, timeout=30, changed=True, attempts=2):
            if status_blob is not None and text == "状态":
                return status_blob
            return role_blob

        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "g", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_guard_chat"), \
             mock.patch.object(scheduler, "_pre_sky_block", return_value=""), \
             mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
             mock.patch.object(scheduler, "_send_plain", side_effect=fake_send_plain), \
             mock.patch.object(scheduler, "_collect_burst_replies", side_effect=fake_collect), \
             mock.patch.object(scheduler, "_burst_send", side_effect=fake_burst), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            return scheduler.execute_task(self.cfg, self.state, task, True)

    def test_summon_then_burst_skills_and_mark_cd(self):
        now = time.time()
        out = self._run()
        self.assertEqual(self.plains, ["结束双修", "进入副本#10", "打怪"])
        # a 无 CD 必发；e/w/q 首次未冷却也全发
        self.assertEqual(len(self.bursts), 1)
        self.assertEqual(self.bursts[0], ["boss#e", "boss#w", "boss#q", "boss#a"])
        self.assertTrue(out.get("summoned"))
        # 发过的技能写进共用池（e/w/q 有until，a 不写）
        pool = scheduler._shared_skill_pool(self.cfg)
        for k in ("e", "w", "q"):
            self.assertGreater(pool.get(k, 0), now)

    def test_summon_and_attack_use_independent_reply_filters(self):
        self._run()
        self.assertIs(self.collect_accepts[2], scheduler._is_daguai_summon_result)
        self.assertIs(self.collect_accepts[3], scheduler._is_daguai_attack_reply)
        self.assertFalse(scheduler._is_daguai_summon_result("发现一片灵材，发送【搜索资源】"))
        self.assertFalse(scheduler._is_daguai_attack_reply(BOSS_NOT_IN_GROUP_BLOB))
        self.assertFalse(scheduler._is_daguai_attack_reply(BOSS_HIT_BLOB))
        self.assertTrue(scheduler._is_daguai_attack_reply(
            "龙骨守卫被击败！经验+6136000 金币+650000 今日打怪8/8"))

    def test_cooling_skills_skipped_but_a_always_fired(self):
        now = time.time()
        # q、w 还在冷却
        out = self._run(pool={"q": now + 100, "w": now + 100})
        self.assertEqual(self.bursts[0], ["boss#e", "boss#a"])
        self.assertEqual(out["cooling"], ["w", "q"])

    def test_unconfirmed_skills_not_counted_or_marked_cooling(self):
        now = time.time()
        out = self._run(send_ok=False)
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(out["skills"], [])
        self.assertIn("未确认发送", out["why"])
        self.assertEqual(self.bursts[0], ["boss#e", "boss#w", "boss#q", "boss#a"])
        self.assertEqual(self.state.task_sent_today("daguai"), 0)
        self.assertIsNotNone(self.state.last_fire("daguai"))
        pool = scheduler._shared_skill_pool(self.cfg)
        for key in ("e", "w", "q"):
            self.assertLessEqual(pool.get(key, 0), now)

    def test_enter_game_success_overrides_ocr_confirmation_false(self):
        out = self._run(
            enter_reply="@龙霸天已切换到【龙骨废墟】(10层)发送【打怪】开始战斗",
            plain_ok=False)
        self.assertTrue(out["summoned"])
        path = os.path.join(self.cfg.state_dir, "logs",
                            time.strftime("%Y%m%d") + ".jsonl")
        with open(path, encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh]
        enter = [r for r in rows if r.get("event") == "daguai_pre"
                 and r.get("step") == "enter"][-1]
        self.assertTrue(enter["ok"])

    def test_enter_blocked_by_dual_auto_heals_then_enters(self):
        # 2026-11-29 21:24 实测：「结束双修」回复错位未生效，「进入副本#10」被
        # 「双修中无法进入副本」拦回 → 自愈补 结束双修→重进，然后正常召唤+连发技能。
        out = self._run(enter_reply="@龙霸天x双修中无法进入副本,请先【结束双修】")
        self.assertEqual(self.plains, ["结束双修", "进入副本#10", "结束双修",
                                       "进入副本#10", "打怪"])
        self.assertTrue(out.get("summoned"))
        self.assertEqual(self.bursts[0], ["boss#e", "boss#w", "boss#q", "boss#a"])

    def test_enter_blocked_by_old_dungeon_closes_then_reenters(self):
        # 旧副本还挂着（「正在副本中」）→ 补「结束副本」再重进同层。
        out = self._run(enter_reply="@龙霸天x正在副本中，请先结束当前副本")
        self.assertEqual(self.plains, ["结束双修", "进入副本#10", "结束副本",
                                       "进入副本#10", "打怪"])
        self.assertTrue(out.get("summoned"))

    def test_layer_too_easy_escalates_and_retries(self):
        # 2026-11-30 截图实测：「❌该副本对你来说太简单了，请挑战更高层数」→
        # 抬 5 层重试（10→15 仍被拒 → 20 通过），最多 3 次。
        out = self._run(enter_reply="@龙霸天x该副本对你来说太简单了，请挑战更高层数")
        self.assertEqual(self.plains, ["结束双修", "进入副本#10", "进入副本#15",
                                       "进入副本#20", "打怪"])
        self.assertTrue(out.get("summoned"))
        self.assertEqual(self.bursts[0], ["boss#e", "boss#w", "boss#q", "boss#a"])

    def test_layer_too_easy_hint_layer_overrides_plus_five(self):
        # 2026-12-19 新回执带「目前等级都102了，应该进入副本#10」→ 按提示进 #10，
        # 不再盲抬 5 层（9 → 14）跳过正确层；并把等级写回缓存。
        out = self._run(
            role_blob=ROLE_BLOB.replace("等级：105", "等级：98"),
            enter_reply="@龙霸天x该副本对你来说太简单了，请挑战更高层数，"
                        "目前等级都102了，应该进入副本#10",
            reject_times=1)
        self.assertEqual(self.plains, ["结束双修", "进入副本#9", "进入副本#10", "打怪"])
        self.assertTrue(out.get("summoned"))
        self.assertEqual(self.state.data["daguai_layer"]["layer"], 10)
        self.assertEqual(self.state.data["daguai_layer"]["level"], 102)

    def test_existing_monster_still_attacked(self):
        # 2026-12-06 用户：打怪后必须立即发技能。「你已有怪物」说明场上有怪，
        # 旧逻辑直接跳过技能，怪会一直挂着——现在照常连发。
        out = self._run(summon_blob="你已有怪物，请先完成当前战斗！")
        self.assertEqual(self.plains, ["结束双修", "进入副本#10", "打怪"])
        self.assertEqual(self.bursts[0], ["boss#e", "boss#w", "boss#q", "boss#a"])
        self.assertTrue(out.get("summoned"))

    def test_unreadable_summon_reply_still_attacks(self):
        # 召唤回执被群播报顶掉/读不到也不能整轮不打：指令已确认发出就照发技能。
        out = self._run(summon_blob="")
        self.assertEqual(self.plains, ["结束双修", "进入副本#10", "打怪"])
        self.assertEqual(self.bursts[0], ["boss#e", "boss#w", "boss#q", "boss#a"])
        self.assertEqual(out["status"], "sent")
        self.assertEqual(self.state.task_sent_today("daguai"), 1)

    def test_summon_unconfirmed_still_attacks_but_not_counted(self):
        # 2026-12-07 日志修复：VM 上指令确认长期读不到，但游戏可能已收到打怪
        # （状态面板有打怪冷却）。未确认也照常补发技能，否则怪不死、次数永远
        # 0/8、副本收不了尾；本轮仍按未确认处理，不计入 8 次配额。
        out = self._run(summon_blob="", plain_ok=False)
        self.assertEqual(self.bursts[0], ["boss#e", "boss#w", "boss#q", "boss#a"])
        self.assertEqual(out["status"], "skipped")
        self.assertTrue(out.get("unconfirmed"))
        self.assertIn("不计次数", out["why"])
        self.assertEqual(self.state.task_sent_today("daguai"), 0)

    def test_game_reply_calibrates_daguai_done(self):
        # 战斗回执「今日打怪8/8」→ 本地即使漏记也按游戏次数判定完成，并不再召唤
        out = self._run(hit_blob="龙骨守卫被击败！经验+6136000 金币+650000 今日打怪8/8")
        self.assertEqual(out["status"], "sent")
        self.assertTrue(scheduler._dd_daguai_done(self.cfg, self.state))
        out2 = self._run()
        self.assertEqual(out2["status"], "skipped")
        self.assertIn("已满", out2["why"])
        self.assertEqual(self.plains, [])

    def test_lower_game_reply_restores_remaining_quota(self):
        # 本地发送已虚记 8 次，但游戏真实回执只有 2/8：回校后还剩 6 次，
        # 不得再被 daily_max 或副本完成判断误拦，也不能被本轮 mark_fired 又加成 3。
        day = time.strftime("%Y-%m-%d")
        self.state.data.setdefault("daily_tasks", {}).setdefault("daguai", {})[day] = 8
        out = self._run(hit_blob="灰烬猎犬被击败！经验+2828000 今日打怪2/8")
        self.assertEqual(out["status"], "sent")
        self.assertEqual(self.state.task_sent_today("daguai"), 2)
        self.assertEqual(scheduler._daguai_game_progress(self.state), (2, 8))
        self.assertFalse(scheduler._dd_daguai_done(self.cfg, self.state))
        row = next(r for r in scheduler._counter_rows(self.cfg, self.state)
                   if r[0] == "daguai")
        self.assertEqual(row, ("daguai", 2, 8))
        task = next(t for t in self.cfg.tasks if t["name"] == "daguai")
        self.state.data["tasks"]["daguai"]["last_fire"] = 0
        self.assertTrue(self.state.due(task, self.cfg)[0])

    def test_progress_probe_calibrates_local_overcount(self):
        # 打怪入口被本地 8 次拦住时，状态探测仍能读取游戏 2/8 并解除本地封锁。
        day = time.strftime("%Y-%m-%d")
        self.state.data.setdefault("daily_tasks", {}).setdefault("daguai", {})[day] = 8
        with mock.patch.object(scheduler, "_query_reply",
                               return_value="状态：今日打怪 2/8，合欢魔主 1/5"):
            out = scheduler._run_routine(self.cfg, object(), 2.0, "progress",
                                         self.state, task={"name": "progress_probe"})
        self.assertEqual(out["daguai"], 2)
        self.assertFalse(out["full"])
        self.assertEqual(self.state.task_sent_today("daguai"), 2)
        # 校准结果必须落盘，重启后也不能恢复成旧的 8 次。
        reloaded = safety.State(self.cfg)
        self.assertEqual(reloaded.task_sent_today("daguai"), 2)
        self.assertEqual(scheduler._daguai_game_progress(reloaded), (2, 8))

    def test_game_reply_reaches_limit_calibrates_full(self):
        # 游戏回执「今日打怪次数已达上限（8次）」→ 识别满额信号，当天停止空召唤
        out = self._run(summon_blob="今日打怪次数已达上限（8次），请明日0点后再来")
        self.assertEqual(out["status"], "skipped")
        self.assertIn("已达上限", out["why"])
        self.assertEqual(self.plains, ["结束双修", "进入副本#10", "打怪"])
        self.assertEqual(self.bursts, [])  # 满额不再连发技能空打
        self.assertEqual(scheduler._daguai_game_progress(self.state, time.time()), (8, 8))
        # 2026-12-13 用户：游戏报满额时本地台账也要记满，控制台才不是 6/8
        self.assertEqual(self.state.task_sent_today("daguai"), 8)

    def test_pre_cmds_configurable(self):
        # 命令可被任务级配置覆盖；enter_cmd 写死（无 {layer}）按原文发，不查角色
        task = next(t for t in self.cfg.tasks if t["name"] == "daguai")
        task["dual_end_cmd"] = "双修收工"
        task["enter_cmd"] = "进入副本#9"
        out = self._run()
        self.assertEqual(out.get("summoned"), True)
        self.assertEqual(self.plains[:3], ["双修收工", "进入副本#9", "打怪"])

    def test_layer_follows_level(self):
        # {layer} 占位符：107 级→#10，110 级→#11；等级读不出沿用上次成功层
        task = next(t for t in self.cfg.tasks if t["name"] == "daguai")
        task["enter_cmd"] = "进入副本#{layer}"
        out = self._run(role_blob=ROLE_BLOB.replace("等级：105", "等级：107"))
        self.assertEqual(self.plains, ["结束双修", "进入副本#10", "打怪"])

        # 等级缓存 6h（2026-12-07 提速）：等级变了要过期缓存后才会重查「角色」
        self.state.data["daguai_layer"]["at"] -= 7 * 3600
        self.plains.clear()
        self._run(role_blob=ROLE_BLOB.replace("等级：105", "等级：110"))
        self.assertEqual(self.plains, ["结束双修", "进入副本#11", "打怪"])

        self.state.data["daguai_layer"] = {"layer": 11, "level": 110,
                                           "at": time.time() - 7 * 3600}
        self.plains.clear()
        self._run(role_blob="看不出等级的回复")
        self.assertEqual(self.plains, ["结束双修", "进入副本#11", "打怪"])

    def test_role_level_cached_6h_skips_role_query(self):
        # 6h 内缓存有效：即使角色等级变了也不重查，直接按缓存层数进副本
        self._run(role_blob=ROLE_BLOB.replace("等级：105", "等级：107"))
        self.assertIn("进入副本#10", self.plains)
        self.plains.clear()
        self._run(role_blob=ROLE_BLOB.replace("等级：105", "等级：110"))
        self.assertEqual(self.plains, ["结束双修", "进入副本#10", "打怪"])

    def test_in_dungeon_skips_dual_end_and_enter(self):
        # 状态=副本探索中：跳过 结束双修/进入副本 前置，直接打怪+连发技能
        out = self._run(status_blob="======我的状态======副本探索中 持续时长2小时5分钟 当前血量:100/100")
        self.assertEqual(self.plains, ["打怪"])
        self.assertEqual(self.bursts[0], ["boss#e", "boss#w", "boss#q", "boss#a"])
        self.assertEqual(out["status"], "sent")


    def test_rejected_not_in_dungeon_not_counted(self):
        # 被「请先发送【开始副本】」拦回 = 无效发送，不计 daily_max（2026-11-29 用户）
        out = self._run(summon_blob="@8x请先发送【开始副本】或【进入副本#层数】")
        self.assertEqual(out.get("status"), "skipped")
        self.assertEqual(self.state.task_sent_today("daguai"), 0)
        # 但冷却照记，30 分钟内不会重发刷屏
        self.assertIsNotNone(self.state.last_fire("daguai"))


class TestEquipStrengthen(unittest.TestCase):
    OK_REPLY = ("🔨【后羿射日戒】🌟专属一键强化 1/1 次（当前 +1，上限 Lv.111）"
                "成功 1，失败 0；消耗专属强化石 1 颗")
    SHORT_REPLY = ("🔨【祝融焚天冠】🌟专属一键强化 0/10 次（当前 +39，上限 Lv.111）"
                   "成功 0，失败 0；消耗专属强化石 0 颗 "
                   "⚠️专属强化石数量不足，强化失败！所需道具：专属强化石×40 "
                   "背包持有：专属强化石×4")

    def _run(self, reply, slots, strengthen_replies=None):
        cfg = mock.Mock()
        cfg.raw = {"equip_strengthen": {"slots": slots}}
        pending = list(strengthen_replies or [])

        def fake_query(cfg_, win_, scale_, cmd, **kw):
            if cmd == "背包#强化石":
                return reply
            return pending.pop(0) if pending else self.OK_REPLY

        query = mock.MagicMock(side_effect=fake_query)
        with mock.patch.object(scheduler, "_query_reply", query), \
             mock.patch.object(scheduler, "record_ledger"):
            out = scheduler._run_equip_strengthen(cfg, object(), 1.0)
        sent = [c.args[3] for c in query.call_args_list[1:]]
        return out, query, sent

    def test_queries_bag_then_allocates_by_priority(self):
        out, query, sent = self._run("[23]专属强化石(25)", [1, 10, 3])
        self.assertEqual(query.call_args_list[0].args[3], "背包#强化石")
        self.assertEqual(sent, [
            "专属一键强化#1#9", "专属一键强化#10#8", "专属一键强化#3#8"])
        self.assertEqual(out["stones"], 25)

    def test_zero_or_unknown_stock_never_strengthens(self):
        for reply, status in (("背包 强化石(8)", "skipped"),
                              ("无法识别的回复", "failed")):
            with self.subTest(reply=reply):
                out, query, sent = self._run(reply, [1, 10, 3])
                self.assertEqual(out["status"], status)
                self.assertEqual(sent, [])

    def test_fewer_stones_than_slots_only_uses_priority_prefix(self):
        out, query, sent = self._run("专属强化石×2", [1, 10, 3])
        self.assertEqual(sent, ["专属一键强化#1#1", "专属一键强化#10#1"])

    def test_slots_support_up_to_14(self):
        out, query, sent = self._run("专属强化石×14", [11, 12, 13, 14, 15, 0])
        self.assertEqual(sent, [
            "专属一键强化#11#4", "专属一键强化#12#4",
            "专属一键强化#13#3", "专属一键强化#14#3"])
        self.assertEqual(out["stones"], 14)

    def test_stops_remaining_strengthens_after_stone_short_reply(self):
        # 第一件就回强化石不足：后面排队的装备强化全部停发
        out, query, sent = self._run("专属强化石×25", [1, 10, 3],
                                     [self.SHORT_REPLY])
        self.assertEqual(sent, ["专属一键强化#1#9"])
        self.assertEqual(out["status"], "sent")
        self.assertTrue(out.get("stopped"))
        self.assertIn("已停发剩余 2 个", out["why"])
        self.assertEqual(len(out["sent"]), 1)
        # 第一件成功、第二件回强化石不足：第三件不再发
        out, query, sent = self._run("专属强化石×25", [1, 10, 3],
                                     [self.OK_REPLY, self.SHORT_REPLY])
        self.assertEqual(sent, ["专属一键强化#1#9", "专属一键强化#10#8"])
        self.assertTrue(out.get("stopped"))
        self.assertIn("已停发剩余 1 个", out["why"])

    def test_strengthen_failure_reply_never_used_as_bag_stock(self):
        blob = ("🔨【后羿射日戒】🌟专属一键强化 0/1 次（当前 +0，上限 Lv.102）"
                "成功 0，失败 0；消耗专属强化石 0 颗 "
                "⚠️专属强化石数量不足，强化失败！所需道具：专属强化石×1 "
                "背包持有：专属强化石×0")
        out, query, sent = self._run(blob, [1, 10, 3])
        self.assertEqual(out["status"], "failed")
        self.assertEqual(sent, [])
        accept = query.call_args.kwargs["accept"]
        self.assertFalse(accept(blob))
        self.assertTrue(accept("[11]强化石(7) [19】专属强化石(3) 背包已使用72/130"))
        self.assertTrue(accept("背包里没有强化石"))


class TestZhaixingWorldbossMutex(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="zhaixing_boss_mutex_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)
        scheduler._zhaixing_task_running.clear()

    def tearDown(self):
        scheduler._zhaixing_task_running.clear()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_worldboss_is_blocked_before_prepare_or_group_switch(self):
        task = next(t for t in self.cfg.tasks if t["name"] == "worldboss_loop")
        scheduler._zhaixing_task_running.set()
        with mock.patch.object(scheduler, "prepare") as prepare:
            out = scheduler._execute_task(self.cfg, self.state, task, True)
        self.assertEqual(out["status"], "skipped")
        self.assertIn("摘星", out["why"])
        prepare.assert_not_called()

    def test_zhaixing_starting_during_status_query_blocks_burst(self):
        day = time.strftime("%Y-%m-%d")
        self.state.data["worldboss"] = {
            "day": day, "alive": True, "ticks": 0,
            "attacks": {"day": day, "count": 0},
        }
        queries = []

        def fake_query(cfg, win, scale, cmd, **kw):
            queries.append(cmd)
            scheduler._zhaixing_task_running.set()
            return "当前血量:100/100世界boss:今日已进攻1/24场"

        with mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
             mock.patch.object(scheduler, "_stopped", return_value=False), \
             mock.patch.object(scheduler, "_burst_send") as burst:
            out = scheduler._run_worldboss_inner(self.cfg, object(), 1.0, self.state)
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(queries, ["状态"])
        burst.assert_not_called()

    def test_zhaixing_event_covers_whole_execute_task(self):
        task = {"name": "zhaixing_tower", "command": "进入#摘星楼#摘星令",
                "routine": "zhaixing_tower"}
        seen = []

        def fake_execute(*args, **kwargs):
            seen.append(scheduler._zhaixing_task_running.is_set())
            return {"status": "sent"}

        with mock.patch.object(scheduler, "_execute_task", side_effect=fake_execute), \
             mock.patch.object(scheduler, "_sync_counter"), \
             mock.patch.object(scheduler, "_note_task_result"):
            scheduler.execute_task(self.cfg, self.state, task, True)
        self.assertEqual(seen, [True])
        self.assertFalse(scheduler._zhaixing_task_running.is_set())


class TestZhaixingDeathGuard(unittest.TestCase):
    """2026-12-17 用户确认：「今日挑战已结束（曾阵亡/退出）」面板 = 今日已做完，
    直接收工；只有「纯阵亡、面板没说已结束」才先回血补完当前层并领奖后收工。
    主动退出（已结束）同样直接收工。
    """

    # 纯阵亡、未结束：可回血补打本层（2026-12-06 实测场景）
    DEATH_BLOB = ("@龙霸天今日挑战层数:8/50历史最高通关:第8层今日可扫最高:第7层"
                  "当前进度:第8层(曾阵亡),回血后可继续本层挑战"
                  "轮回石额度:0/2(每层消耗10)")
    # 已结束+曾阵亡（2026-12-17 用户贴的真实面板）：直接收工，不补打
    ENDED_DEATH_BLOB = ("@龙霸天今日挑战层数:8/50历史最高通关:第8层今日可扫最高:第7层"
                        "当前进度:今日挑战已结束(曾阵亡/退出),不可进下一层或从第1层重开"
                        "轮回石额度:0/2(每层消耗10)")
    ALIVE_BATTLE_BLOB = ("@龙霸天今日挑战层数:9/50历史最高通关:第9层"
                         "当前进度:第9层(战斗中)轮回石额度:0/0(每层消耗10)")
    DEATH_REPORT = (
        "@龙霸天🏹『龙霸天』使用【刑天断首刃】向『昆仑穷奇狂兽』发起一招【业火红莲】"
        "🤜30588/25465=>10800/10800，造成伤害73038"
        "🤛『昆仑穷奇狂兽』进行反击74875/74875=>10315/11188，造成总伤害290465"
        "❤️进攻方0/178,144❤️防守方424,609/1,080,000💔 第 9 层中被击倒（生命 0）【阵亡】"
        "❤️防守方仍残留 424,609/1,080,000请先【回血】，再发送【摘星#技能】继续本层挑战"
        "击败本层仍可领取奖励，但不可进入下一层，也不可今日从第 1 层重开")
    CLEAR_BLOB = ("@龙霸天通关第9层!【胜利结束】发送【进入#摘星楼】挑战下一层"
                  "@龙霸天上一层已通关,请先发送【进入#摘星楼】挑战第10层"
                  "(每层须先进入再发送【摘星#技能】)")

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="zhaixing_death_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.cfg.raw.setdefault("zhaixing_tower", {}).update({
            "use_token": True, "status_cmd": "背包 摘星", "step_wait_sec": 0})
        self.state = safety.State(self.cfg)
        self.task = {"name": "zhaixing_tower"}

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, daily_blob, skill_blobs=(), heal_reply="回血成功178144/178144",
             potion_reply="使用【神级疗伤药水】回血成功178144/178144"):
        queries = []
        replies = iter(skill_blobs)

        def fake_query(cfg, win, scale, cmd, **kw):
            queries.append(cmd)
            if "今日摘星" in cmd:
                return daily_blob
            if "背包" in cmd:
                return "［24］摘星令（9）"
            if cmd == "回血":
                return heal_reply
            if cmd == "药水":
                return potion_reply
            return ""

        with mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
             mock.patch.object(scheduler, "_burst_send",
                               return_value=[{"command": "摘星#a", "ok": True}]) as burst, \
             mock.patch.object(scheduler, "_collect_burst_replies",
                               side_effect=lambda *a, **k: (
                                   lambda blob: blob if k["accept"](blob) else ""
                               )(next(replies, ""))), \
             mock.patch.object(scheduler.time, "sleep"), \
             mock.patch.object(scheduler, "_pre_sky_block", return_value=""), \
             mock.patch.object(scheduler, "_shared_skills_ready", return_value=([], [])), \
             mock.patch.object(scheduler, "_mark_shared_skill_cd"), \
             mock.patch.object(scheduler, "_apply_shared_skill_board"), \
             mock.patch.object(scheduler, "_stopped", return_value=False), \
             mock.patch.object(scheduler, "record"), \
             mock.patch.object(scheduler, "record_ledger"), \
             mock.patch.object(scheduler, "set_zhaixing_active"):
            out = scheduler._run_zhaixing_tower(
                self.cfg, object(), 1.0, self.state, self.task)
        return out, burst, queries

    def test_daily_ended_panel_finishes_without_resume(self):
        # 2026-12-17 用户：「今日挑战已结束（曾阵亡/退出）」= 摘星做完了。
        # 该面板同时含「曾阵亡」（died=True），必须优先收工，不回血不补打。
        out, burst, queries = self._run(self.ENDED_DEATH_BLOB)
        self.assertEqual(out["status"], "skipped")
        self.assertIn("已结束", out["why"])
        self.assertEqual(queries, ["今日摘星"])  # 只查面板，不发回血/药水
        burst.assert_not_called()                # 更不发摘星技能
        zt = self.state.data["zhaixing_tower"]
        self.assertEqual(zt["done_day"], time.strftime("%Y-%m-%d"))
        self.assertEqual(self.state.data["task_halt"].get("zhaixing_tower"),
                         time.strftime("%Y-%m-%d"))

    def test_daily_death_resumes_current_floor_without_reenter(self):
        out, burst, queries = self._run(self.DEATH_BLOB, [self.CLEAR_BLOB])
        self.assertEqual(out["status"], "skipped")
        self.assertIn("补打", out["why"])
        self.assertIn("第 8 层", out["why"])
        # 曾阵亡不等于本层已领奖：先确认回血再续打，不查令/属性、不重新进场。
        self.assertEqual(queries, ["今日摘星", "回血"])
        burst.assert_called_once()
        zt = self.state.data["zhaixing_tower"]
        self.assertEqual(zt["done_day"], time.strftime("%Y-%m-%d"))
        self.assertEqual(zt.get("floor"), 8)
        self.assertEqual(zt.get("today_floor"), 8)
        self.assertEqual(self.state.data["task_halt"].get("zhaixing_tower"),
                         time.strftime("%Y-%m-%d"))

    def test_skill_death_heals_and_continues_until_clear(self):
        out, burst, queries = self._run(
            self.ALIVE_BATTLE_BLOB, [self.DEATH_REPORT, self.CLEAR_BLOB])
        self.assertEqual(burst.call_count, 2)  # 阵亡回血后继续出手，不是回血就结束
        self.assertEqual(queries.count("回血"), 1)
        self.assertFalse(any("进入#摘星楼" in cmd for cmd in queries))
        self.assertIn("补打", out["why"])
        self.assertIn("第 9 层", out["why"])
        self.assertEqual(self.state.data["zhaixing_tower"].get("floor"), 9)

    def test_daily_death_heal_cooldown_uses_potion(self):
        out, burst, queries = self._run(
            self.DEATH_BLOB, [self.CLEAR_BLOB], heal_reply="回血技能冷却中，剩余120秒")
        self.assertEqual(out["status"], "skipped")
        self.assertIn("补打", out["why"])
        self.assertEqual(queries, ["今日摘星", "回血", "药水"])
        burst.assert_called_once()

    def test_skill_death_heal_cooldown_uses_potion_and_continues(self):
        out, burst, queries = self._run(
            self.ALIVE_BATTLE_BLOB, [self.DEATH_REPORT, self.CLEAR_BLOB],
            heal_reply="回血技能冷却中，剩余120秒")
        self.assertEqual(out["status"], "skipped")
        self.assertIn("补打", out["why"])
        self.assertEqual(queries.count("回血"), 1)
        self.assertEqual(queries.count("药水"), 1)
        self.assertEqual(burst.call_count, 2)

    def test_skill_death_potion_unconfirmed_stops_before_next_skill(self):
        out, burst, queries = self._run(
            self.ALIVE_BATTLE_BLOB, [self.DEATH_REPORT, self.CLEAR_BLOB],
            heal_reply="回血技能冷却中，剩余120秒", potion_reply="")
        self.assertEqual(out["status"], "sent-unconfirmed")
        self.assertIn("回血未确认", out["why"])
        self.assertEqual(queries[-2:], ["回血", "药水"])
        self.assertEqual(burst.call_count, 1)
        zt = self.state.data["zhaixing_tower"]
        self.assertEqual(zt.get("death_recovery_day"), time.strftime("%Y-%m-%d"))
        self.assertNotEqual(zt.get("done_day"), time.strftime("%Y-%m-%d"))

    def test_stale_daily_panel_is_not_a_new_death_reply(self):
        # 2026-12-06 现场：技能后 OCR 仍读到上一条今日摘星，不能当成再次阵亡反复回血。
        out, burst, queries = self._run(
            self.DEATH_BLOB, [self.DEATH_BLOB, self.DEATH_BLOB, self.DEATH_BLOB])
        self.assertEqual(out["status"], "sent-unconfirmed")
        self.assertIn("无回复", out["why"])
        self.assertEqual(queries, ["今日摘星", "回血"])
        self.assertEqual(burst.call_count, 3)
        self.assertNotEqual(self.state.data["zhaixing_tower"].get("done_day"),
                            time.strftime("%Y-%m-%d"))

    def test_daily_death_does_not_attack_before_heal_is_confirmed(self):
        out, burst, queries = self._run(self.DEATH_BLOB, [self.CLEAR_BLOB], heal_reply="")
        self.assertEqual(out["status"], "sent-unconfirmed")
        self.assertIn("回血未确认", out["why"])
        self.assertEqual(queries, ["今日摘星", "回血"])
        burst.assert_not_called()
        self.assertNotEqual(self.state.data["zhaixing_tower"].get("done_day"),
                            time.strftime("%Y-%m-%d"))

    def test_after_3am_still_heals_and_finishes_current_floor(self):
        # 摘星不限时段：03:00 后仍先回血、补打当前层并领奖收工。
        after = time.struct_time((2026, 12, 8, 3, 0, 0, 1, 342, -1))
        with mock.patch.object(scheduler.time, "localtime", return_value=after):
            out, burst, queries = self._run(self.DEATH_BLOB, [self.CLEAR_BLOB])
        self.assertEqual(out["status"], "skipped")
        self.assertIn("补打", out["why"])
        self.assertEqual(queries, ["今日摘星", "回血"])
        burst.assert_called_once()
        day = time.strftime("%Y-%m-%d")
        self.assertEqual(self.state.data["zhaixing_tower"].get("done_day"), day)
        self.assertEqual(self.state.data["task_halt"].get("zhaixing_tower"), day)

    def test_inflight_round_continues_after_3am(self):
        # 02:59 开始的补打跨过 03:00 后仍继续技能，不再有时刻截止。
        before = time.struct_time((2026, 12, 8, 2, 59, 59, 1, 342, -1))
        after = time.struct_time((2026, 12, 8, 3, 0, 0, 1, 342, -1))
        with mock.patch.object(scheduler.time, "localtime", side_effect=[before, after]):
            out, burst, queries = self._run(self.DEATH_BLOB, [self.CLEAR_BLOB])
        self.assertIn("补打", out["why"])
        self.assertEqual(queries, ["今日摘星", "回血"])
        burst.assert_called_once()
        self.assertEqual(self.state.data["zhaixing_tower"].get("done_day"),
                         time.strftime("%Y-%m-%d"))

    def test_quit_only_also_blocks_next_floor(self):
        # 主动退出没有可补打的本层战斗：仍是当日终局。
        blob = ("@龙霸天今日挑战层数:5/50当前进度:今日挑战已结束(退出),不可进下一层")
        out, burst, queries = self._run(blob)
        self.assertEqual(out["status"], "skipped")
        self.assertIn("退出", out["why"])
        self.assertEqual(queries, ["今日摘星"])
        burst.assert_not_called()


class TestZhaixingTokenGate(unittest.TestCase):
    """2026-11-30：兑换摘星令消耗轮回石。

    「财富」轮回石 0/0 → 无从兑换：只查「背包 摘星」；包里有令 → 摘星照常，
    包里也没令 → 摘星任务当日暂停（paused_day），不再每 15 分钟空查。
    """

    WEALTH_EMPTY = ("======我的财富====== 💰金币：313,606,760 💎钻石：7,139 "
                    "💠精粹：1 🔄轮回石：0/0 🎉副本经验加成0%")
    WEALTH_FULL = ("======我的财富====== 💰金币：313,606,760 💎钻石：7,139 "
                   "🔄轮回石：0/5 🎉副本经验加成0%")
    WEALTH_QUOTA_ONLY = ("======我的财富====== 💰金币：313,606,760 💎钻石：7,139 "
                         "🔄轮回石：3/0 🎉副本经验加成0%")
    BAG_HAS_TOKEN = "==================\n［24］摘星令（14）\n==================\n⚠️背包已使用112/210，"
    BAG_NO_TOKEN = "==================\n⚠️背包已使用112/210，没有摘星令"

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="zhaixing_gate_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        # 测试模板没有 zhaixing_tower/lunhui_boss 段；这里按生产配置打开用令门槛
        self.cfg.raw.setdefault("zhaixing_tower", {}).update({
            "use_token": True, "status_cmd": "背包 摘星",
            "exchange_cmd": "兑换#1", "exchange_confirm_cmd": "确认兑换",
            "exchange_when_no_token": True, "exchange_daily_max": 1})
        self.cfg.raw.setdefault("lunhui_boss", {}).update({"token_bag_cmd": "背包 摘星"})
        self.state = safety.State(self.cfg)
        self.day = time.strftime("%Y-%m-%d")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run_lunhui(self, wealth_blob, bag_blob, exchange=None):
        """跑 _run_lunhui_boss，返回 (结果, exchange_mock 调用列表)。"""
        calls = []

        def fake_query(cfg, win, scale, cmd, **kw):
            if "财富" in cmd:
                return wealth_blob
            if "背包" in cmd:
                return bag_blob
            return ""

        if exchange is not None:
            fn = exchange if callable(exchange) else (
                lambda *a, **k: {"tokens": 15, "bag": ""})
            exchange_patch = mock.patch.object(
                scheduler, "exchange_zhaixing_token",
                side_effect=lambda *a, **k: calls.append(a) or fn(*a, **k))
        else:
            exchange_patch = mock.patch.object(
                scheduler, "exchange_zhaixing_token",
                return_value={"tokens": None, "bag": ""})
        with mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
             mock.patch.object(scheduler, "_capture_lines", return_value=[]), \
             mock.patch.object(scheduler, "_burst_send") as burst, \
             mock.patch.object(scheduler, "_stopped", return_value=False), \
             mock.patch.object(scheduler, "record"), \
             mock.patch.object(scheduler, "record_ledger"), \
             exchange_patch as ex_mock:
            out = scheduler._run_lunhui_boss(
                self.cfg, object(), 1.0, self.state, {"name": "lunhui_boss"})
        return out, calls, ex_mock, burst

    def test_lunhui_no_stones_no_tokens_pauses_today(self):
        # 轮回石 0/0：无法兑换，背包也没令 → 今日摘星暂停，且不白发兑换
        out, calls, ex_mock, _ = self._run_lunhui(self.WEALTH_EMPTY, self.BAG_NO_TOKEN)
        ex_mock.assert_not_called()
        zt = self.state.data["zhaixing_tower"]
        self.assertEqual(zt.get("paused_day"), self.day)
        self.assertIn("暂停", out["why"])
        self.assertEqual(out["tokens"], 0)

    def test_lunhui_no_stones_but_has_tokens_runs_normally(self):
        # 轮回石 0/0 但背包有 14 个令（真实回执「［24］摘星令（14）」）→ 不暂停
        out, calls, ex_mock, _ = self._run_lunhui(self.WEALTH_EMPTY, self.BAG_HAS_TOKEN)
        ex_mock.assert_not_called()
        self.assertEqual(out["tokens"], 14)
        self.assertIsNone(self.state.data["zhaixing_tower"].get("paused_day"))
        self.assertNotIn("暂停", out["why"])

    def test_lunhui_with_stones_exchanges_when_no_token(self):
        # 0/5 = 轮回额度 0、持有数量 5：不召唤，但仍可两段式兑换 15 个摘星令。
        out, calls, _, burst = self._run_lunhui(self.WEALTH_FULL, self.BAG_NO_TOKEN,
                                                exchange=True)
        self.assertEqual(len(calls), 1)          # exchange_zhaixing_token 被调
        self.assertEqual(out["stones"], 0)
        self.assertEqual(out["stone_qty"], 5)
        self.assertEqual(out["tokens"], 15)
        self.assertTrue(out["exchanged"])
        burst.assert_not_called()
        self.assertIsNone(self.state.data["zhaixing_tower"].get("paused_day"))

    def test_lunhui_summons_by_quota_not_quantity(self):
        # 3/0 = 轮回额度 3、持有数量 0：按左值发「轮回boss#3」，不能拿数量兑换。
        out, _, ex_mock, burst = self._run_lunhui(
            self.WEALTH_QUOTA_ONLY, self.BAG_HAS_TOKEN)
        self.assertEqual(out["stones"], 3)
        self.assertEqual(out["stone_qty"], 0)
        self.assertEqual(out["summon"], "轮回boss#3")
        self.assertEqual(burst.call_args.args[3], ["轮回boss#3", "boss#a"])
        ex_mock.assert_not_called()

    def test_tower_skips_when_paused(self):
        # 暂停日：摘星塔每 15 分钟的 tick 直接静默跳过，一条查询都不发
        zt = self.state.data.setdefault("zhaixing_tower", {})
        zt["paused_day"] = self.day
        self.state.save()
        with mock.patch.object(scheduler, "_query_reply") as q:
            out = scheduler._run_zhaixing_tower(
                self.cfg, object(), 1.0, self.state, {"name": "zhaixing_tower"})
        self.assertEqual(out["status"], "skipped")
        self.assertIn("暂停", out["why"])
        q.assert_not_called()

    def test_daily_death_resumes_before_bag_query(self):
        # 纯阵亡（面板没说已结束）：先回血再补打第 7 层，不查背包；
        # 本层通关领奖后才写 done_day，全程不发进入下一层指令。
        # （2026-12-17 起「今日挑战已结束」面板改为直接收工，见 DeathGuard。）
        daily_blob = ("🌟 今日摘星\n开始时间：2026-11-30 00:13:58\n"
                      "今日挑战层数：7/50\n历史最高通关：第 9 层\n"
                      "今日可扫最高：第 8 层\n当前进度：第7层（曾阵亡），"
                      "回血后可继续本层挑战\n轮回石额度：0 / 0（每层消耗 10）")
        order = []

        def fake_query(cfg, win, scale, cmd, **kw):
            order.append(cmd)
            if "今日摘星" in cmd:
                return daily_blob
            if cmd == "回血":
                return "回血成功178144/178144"
            return ""

        with mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
             mock.patch.object(scheduler, "_burst_send", return_value=[]), \
             mock.patch.object(scheduler, "_collect_burst_replies",
                               return_value="@龙霸天通关第7层!【胜利结束】"), \
             mock.patch.object(scheduler, "_send_plain"), \
             mock.patch.object(scheduler.time, "sleep"), \
             mock.patch.object(scheduler, "record"), \
             mock.patch.object(scheduler, "record_ledger"), \
             mock.patch.object(scheduler, "set_zhaixing_active"):
            out = scheduler._run_zhaixing_tower(
                self.cfg, object(), 1.0, self.state, {"name": "zhaixing_tower"})
        self.assertEqual(out["status"], "skipped")
        self.assertIn("补打", out["why"])
        self.assertEqual(order, ["今日摘星", "回血"])  # 背包查询没发生
        zt = self.state.data["zhaixing_tower"]
        self.assertEqual(zt.get("today_floor"), 7)  # 真实回执全字段解析正确
        self.assertEqual(zt.get("floor"), 7)
        self.assertEqual(zt.get("done_day"), self.day)

    def _run_tower(self, bag_blob, wealth_blob):
        def fake_query(cfg, win, scale, cmd, **kw):
            if "背包" in cmd:
                return bag_blob
            if "财富" in cmd:
                return wealth_blob
            return ""

        with mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
             mock.patch.object(scheduler, "_burst_send") as burst, \
             mock.patch.object(scheduler, "_send_plain") as plain, \
             mock.patch.object(scheduler, "record"), \
             mock.patch.object(scheduler, "record_ledger"), \
             mock.patch.object(scheduler, "set_zhaixing_active"), \
             mock.patch.object(scheduler, "exchange_zhaixing_token",
                               return_value={"tokens": 15, "bag": ""}) as ex_mock:
            out = scheduler._run_zhaixing_tower(
                self.cfg, object(), 1.0, self.state, {"name": "zhaixing_tower"})
        return out, ex_mock, plain

    def test_tower_no_token_no_stones_pauses_without_exchange(self):
        # 爬塔途中令耗尽且轮回石 0：先查「财富」确认，不白发兑换，写暂停
        out, ex_mock, plain = self._run_tower(self.BAG_NO_TOKEN, self.WEALTH_EMPTY)
        ex_mock.assert_not_called()
        plain.assert_not_called()                 # 兑换#1/确认兑换 都没发
        self.assertEqual(self.state.data["zhaixing_tower"].get("paused_day"), self.day)
        self.assertEqual(out["status"], "skipped")

    def test_tower_no_token_with_stones_exchanges(self):
        # 爬塔途中令耗尽，但财富右值数量 0/5 仍有 5 个可兑换 → 正常补令
        out, ex_mock, _ = self._run_tower(self.BAG_NO_TOKEN, self.WEALTH_FULL)
        ex_mock.assert_called_once()

    EMPTY_BAG_WORDING = "@龙霸天背包中没有名称含「摘星」的物品"

    def test_tower_empty_bag_wording_no_stones_pauses(self):
        # 2026-12-06：空背包措辞「没有名称含『摘星』的物品」也解析成 token=0，
        # 没令没石头 → 当日暂停、不白发兑换（旧版解析成 None，闸门不触发会空跑）。
        out, ex_mock, plain = self._run_tower(self.EMPTY_BAG_WORDING, self.WEALTH_EMPTY)
        ex_mock.assert_not_called()
        plain.assert_not_called()
        self.assertEqual(self.state.data["zhaixing_tower"].get("paused_day"), self.day)
        self.assertEqual(out["status"], "skipped")

    def test_tower_empty_bag_wording_with_stones_exchanges(self):
        # 空背包措辞 + 有轮回石 → 正常兑换补令
        out, ex_mock, _ = self._run_tower(self.EMPTY_BAG_WORDING, self.WEALTH_FULL)
        ex_mock.assert_called_once()

    def test_tower_unparseable_bag_logs_unknown(self):
        # 读不出令数的非空回执：记 tower_token_unknown，便于发现新回执格式
        events = []

        def fake_query(cfg, win, scale, cmd, **kw):
            if "背包" in cmd:
                return "完全无关的回执foo"
            if "财富" in cmd:
                return self.WEALTH_EMPTY
            return ""

        with mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
             mock.patch.object(scheduler, "_burst_send"), \
             mock.patch.object(scheduler, "_send_plain"), \
             mock.patch.object(scheduler, "record"), \
             mock.patch.object(scheduler, "record_ledger",
                               side_effect=lambda cfg, ledger, **f: events.append(f.get("event"))), \
             mock.patch.object(scheduler, "set_zhaixing_active"), \
             mock.patch.object(scheduler, "exchange_zhaixing_token",
                               return_value={"tokens": 15, "bag": ""}):
            scheduler._run_zhaixing_tower(
                self.cfg, object(), 1.0, self.state, {"name": "zhaixing_tower"})
        self.assertIn("tower_token_unknown", events)


class TestZhaixingTokenRecoverable(unittest.TestCase):
    """2026-12-06：爬到中途进下一层被「摘星令不足」拒绝时是可恢复暂停，
    不写 done_day/task_halt 锁死当天——之后有轮回石可「兑换#1」补令，下一轮接着爬。
    （对照：本层补打领奖/主动退出/轮回石额度不足才是当日终局，仍写 done_day。）"""

    DAY_BLOB = "@龙霸天今日挑战层数:3/50历史最高通关:第9层当前进度:无轮回石额度:0/1(每层消耗10)"
    BAG_HAS_TOKEN = "［24］摘星令（3）"
    BAG_NO_TOKEN = "没有摘星令"
    WEALTH_EMPTY = "🔄轮回石：0/0"
    NEED_ENTER = "@龙霸天x上一层已通关,请先发送【进入#摘星楼】挑战第4层(每层须先进入再发送【摘星#技能】)"
    TOKEN_SHORT = "@龙霸天摘星令不足"

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="zhaixing_recover_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.cfg.raw.setdefault("zhaixing_tower", {}).update({
            "use_token": True, "status_cmd": "背包 摘星",
            "exchange_cmd": "兑换#1", "exchange_confirm_cmd": "确认兑换",
            "exchange_when_no_token": True, "exchange_daily_max": 1,
            "step_wait_sec": 0})
        self.state = safety.State(self.cfg)
        self.day = time.strftime("%Y-%m-%d")
        zt = self.state.data.setdefault("zhaixing_tower", {})
        zt.update(day=self.day, entered_day=self.day, floor=3)
        self.state.save()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self):
        bag_calls = {"n": 0}

        def fake_query(cfg, win, scale, cmd, **kw):
            if "今日摘星" in cmd:
                return self.DAY_BLOB
            if "背包" in cmd:
                bag_calls["n"] += 1
                # 第 2 步门槛查询时有令（放行进场）；补令复核时已无令
                return self.BAG_HAS_TOKEN if bag_calls["n"] == 1 else self.BAG_NO_TOKEN
            if "财富" in cmd:
                return self.WEALTH_EMPTY
            if "进入#摘星楼" in cmd:
                return self.TOKEN_SHORT
            return ""

        with mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
             mock.patch.object(scheduler, "_burst_send",
                               return_value=[{"command": "摘星#a", "ok": True}]), \
             mock.patch.object(scheduler, "_pre_sky_block", return_value=None), \
             mock.patch.object(scheduler, "_collect_burst_replies", return_value=self.NEED_ENTER), \
             mock.patch.object(scheduler, "_shared_skills_ready", return_value=([], [])), \
             mock.patch.object(scheduler, "_mark_shared_skill_cd"), \
             mock.patch.object(scheduler, "_apply_shared_skill_board"), \
             mock.patch.object(scheduler, "_send_plain"), \
             mock.patch.object(scheduler, "_stopped", return_value=False), \
             mock.patch.object(scheduler, "record"), \
             mock.patch.object(scheduler, "record_ledger"), \
             mock.patch.object(scheduler, "set_zhaixing_active"):
            out = scheduler._run_zhaixing_tower(
                self.cfg, object(), 1.0, self.state, {"name": "zhaixing_tower"})
        return out

    def test_midclimb_token_short_is_recoverable(self):
        out = self._run()
        self.assertEqual(out["status"], "skipped")
        self.assertIn("摘星令不足", out["why"])
        zt = self.state.data["zhaixing_tower"]
        # 关键回归点：不写 done_day / task_halt / paused_day，当天有令即可续爬
        self.assertIsNone(zt.get("done_day"))
        self.assertNotIn("zhaixing_tower", self.state.data.get("task_halt") or {})
        self.assertIsNone(zt.get("paused_day"))

    def test_midclimb_no_reply_is_recoverable(self):
        # 连续 3 轮技能无回复：本轮停手（防盲发）但不锁当天，下轮探状态再续
        self.state.data["zhaixing_tower"]["floor"] = 8

        def fake_query(cfg, win, scale, cmd, **kw):
            if "今日摘星" in cmd:
                return self.DAY_BLOB
            if "背包" in cmd:
                return self.BAG_HAS_TOKEN
            return ""

        with mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
             mock.patch.object(scheduler, "_burst_send",
                               return_value=[{"command": "摘星#a", "ok": True}]), \
             mock.patch.object(scheduler, "_pre_sky_block", return_value=None), \
             mock.patch.object(scheduler, "_collect_burst_replies", return_value=""), \
             mock.patch.object(scheduler, "_shared_skills_ready", return_value=([], [])), \
             mock.patch.object(scheduler, "_mark_shared_skill_cd"), \
             mock.patch.object(scheduler, "_apply_shared_skill_board"), \
             mock.patch.object(scheduler, "_send_plain"), \
             mock.patch.object(scheduler, "_stopped", return_value=False), \
             mock.patch.object(scheduler, "record"), \
             mock.patch.object(scheduler, "record_ledger"), \
             mock.patch.object(scheduler, "set_zhaixing_active"):
            out = scheduler._run_zhaixing_tower(
                self.cfg, object(), 1.0, self.state, {"name": "zhaixing_tower"})
        self.assertEqual(out["status"], "sent-unconfirmed")
        self.assertIn("无回复", out["why"])
        zt = self.state.data["zhaixing_tower"]
        # 关键回归点：不写 done_day / task_halt，当天可续
        self.assertIsNone(zt.get("done_day"))
        self.assertNotIn("zhaixing_tower", self.state.data.get("task_halt") or {})


class TestZhaixingProbeAndReenter(unittest.TestCase):
    """2026-12-09：上层被（手动清场/上一轮残留伤害）打掉后——
    ①先发一条探针技能，命中 need_enter 就不再连发剩余技能撞拒绝；
    ②重发进入若目标层也已通关（再报 need_enter），继续往下推进而不是停手。"""

    DAY_BLOB = ("@龙霸天今日挑战层数:3/50历史最高通关:第9层"
                "当前进度:第3层(战斗中)轮回石额度:0/1(每层消耗10)")
    BAG_HAS_TOKEN = "［24］摘星令（3）"
    NEED_ENTER_4 = ("@龙霸天x上一层已通关,请先发送【进入#摘星楼】挑战第4层"
                    "(每层须先进入再发送【摘星#技能】)")
    NEED_ENTER_5 = ("@龙霸天x上一层已通关,请先发送【进入#摘星楼】挑战第5层"
                    "(每层须先进入再发送【摘星#技能】)")
    ENTER_LIVE_5 = "@龙霸天摘星楼5层|•不周石灵巨灵【进入战斗】防守方120,000/120,000"

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="zhaixing_probe_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.cfg.raw.setdefault("zhaixing_tower", {}).update({
            "use_token": True, "status_cmd": "背包 摘星", "step_wait_sec": 0})
        self.state = safety.State(self.cfg)
        self.day = time.strftime("%Y-%m-%d")
        zt = self.state.data.setdefault("zhaixing_tower", {})
        zt.update(day=self.day, entered_day=self.day, floor=3)
        self.state.save()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, skill_replies, enter_replies):
        burst_cmds = []
        queries = []
        skill_iter = iter(skill_replies)
        enter_iter = iter(enter_replies)

        def fake_query(cfg, win, scale, cmd, **kw):
            queries.append(cmd)
            if "今日摘星" in cmd:
                return self.DAY_BLOB
            if "背包" in cmd:
                return self.BAG_HAS_TOKEN
            if "进入#摘星楼" in cmd:
                return next(enter_iter, "")
            return ""

        def fake_burst(cfg, win, scale, commands, **kw):
            burst_cmds.append(list(commands))
            return [{"command": c, "ok": True} for c in commands]

        with mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
             mock.patch.object(scheduler, "_burst_send", side_effect=fake_burst), \
             mock.patch.object(scheduler, "_pre_sky_block", return_value=""), \
             mock.patch.object(scheduler, "_collect_burst_replies",
                               side_effect=lambda *a, **k: next(skill_iter, "")), \
             mock.patch.object(scheduler, "_shared_skills_ready",
                               return_value=(["e", "w"], [])), \
             mock.patch.object(scheduler, "_mark_shared_skill_cd"), \
             mock.patch.object(scheduler, "_apply_shared_skill_board"), \
             mock.patch.object(scheduler, "_send_plain"), \
             mock.patch.object(scheduler, "_stopped", return_value=False), \
             mock.patch.object(scheduler, "record"), \
             mock.patch.object(scheduler, "record_ledger"), \
             mock.patch.object(scheduler, "set_zhaixing_active"), \
             mock.patch.object(scheduler.time, "sleep"):
            out = scheduler._run_zhaixing_tower(
                self.cfg, object(), 1.0, self.state, {"name": "zhaixing_tower"})
        return out, burst_cmds, queries

    def test_probe_skill_only_when_need_enter(self):
        # 探针回执命中 need_enter：这一轮只发 1 条（探针），不再把 w/a 也发出去撞拒绝。
        out, burst_cmds, queries = self._run(
            [self.NEED_ENTER_4] * 100, [self.ENTER_LIVE_5])
        self.assertTrue(burst_cmds, "技能连发未触发")
        self.assertTrue(all(len(c) == 1 for c in burst_cmds),
                        "need_enter 时仍连发了多条技能: %r" % burst_cmds)
        self.assertEqual(burst_cmds[0], ["摘星#e"])
        self.assertTrue(any("进入#摘星楼" in q for q in queries))
        self.assertNotIn("停手待人工确认", out.get("why", ""))

    def test_live_floor_still_bursts_rest(self):
        # 回归：本层仍在战斗时探针后要把剩余技能发完（不能因探针逻辑把整轮砍成 1 条）。
        out, burst_cmds, queries = self._run(
            [self.ENTER_LIVE_5] * 100, [])
        # 至少有一轮发了 >1 条（探针 + 剩余）
        self.assertTrue(any(len(c) > 1 for c in burst_cmds),
                        "本层存活时剩余技能未发出: %r" % burst_cmds[:3])

    def test_reenter_advances_when_target_floor_also_cleared(self):
        # 探针→need_enter(目标4)；重发进入→目标4也已通关→need_enter(目标5)；
        # 再重发进入→真正进场5层。旧逻辑在第一次重发仍 need_enter 时直接停手。
        out, burst_cmds, queries = self._run(
            [self.NEED_ENTER_4] + [self.ENTER_LIVE_5] * 100,
            [self.NEED_ENTER_5, self.ENTER_LIVE_5])
        self.assertNotIn("停手待人工确认", out.get("why", ""))
        enter_cmds = [q for q in queries if "进入#摘星楼" in q]
        self.assertGreaterEqual(len(enter_cmds), 2,
                                "目标层也已通关时没有继续推进: %r" % enter_cmds)
        self.assertEqual(self.state.data["zhaixing_tower"].get("floor"), 5)


class TestZhaixingAttrGate(unittest.TestCase):
    """2026-11-28：进场前发「属性」按斩杀线表算安全层数，超过就当日收工不硬闯。"""

    # 用户 2026-11-28 实测「属性」回复（emoji 图标格式）
    ATTR_BLOB = ("📊【龙霸天】属性📜经验:38.0844亿/80亿⭐等级:107☯境界:结丹期"
                 "📿流派:神族❤️生命:164550/164550⚔️物攻:33945🛡️物防:12280"
                 "✨法攻:29755🔮法防:11645💨闪避:44890🎯命中:29097💥暴击:17231"
                 "🔰防爆:34031⚡战力:474055💰金币:405,608,925💎钻石:447🔄轮回石:0/2")
    TOKEN_BLOB = "@sky========[102]摘星令(3)========⚠️背包已使用95/210"
    DAILY_BLOB = ("@龙霸天今日挑战层数:8/50历史最高通关:第8层今日可扫最高:第7层"
                  "轮回石额度:50/2(每层消耗10)")

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="zhaixing_attr_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)
        self.task = {"name": "zhaixing_tower"}

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, replies):
        queries = []

        def fake_query(cfg, win, scale, cmd, **kw):
            queries.append(cmd)
            # 长关键词优先匹配：「今日摘星」不能被「摘星」抢走
            for needle, blob in sorted(replies.items(), key=lambda kv: -len(kv[0])):
                if needle in cmd:
                    return blob
            return ""

        with mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
             mock.patch.object(scheduler, "_burst_send", return_value=[]), \
             mock.patch.object(scheduler, "_collect_burst_replies",
                               return_value="@sky❌轮回石额度不足，摘星挑战结束"), \
             mock.patch.object(scheduler, "_send_plain") as plain, \
             mock.patch.object(scheduler, "_pre_sky_block", return_value=""), \
             mock.patch.object(scheduler, "_apply_shared_skill_board"), \
             mock.patch.object(scheduler, "_mark_shared_skill_cd"), \
             mock.patch.object(scheduler, "record"), \
             mock.patch.object(scheduler, "record_ledger"), \
             mock.patch.object(scheduler, "set_zhaixing_active"):
            out = scheduler._run_zhaixing_tower(
                self.cfg, object(), 1.0, self.state, self.task)
        return out, queries, plain

    def test_parse_attributes_and_safe_floor(self):
        attrs = scheduler.parse_attributes(self.ATTR_BLOB)
        self.assertEqual(attrs["level"], 107)
        self.assertEqual(attrs["hp"], 164550)
        self.assertEqual(attrs["dodge"], 44890)
        self.assertEqual(attrs["def_min"], 11645)
        self.assertEqual(attrs["crit_guard"], 34031)
        self.assertEqual(attrs["faction"], "神族")
        # 闪避/3=14963 → 命中斩杀线到第6层(14400)，第7层(16800)不达标；
        # 生命/5+防御×2=56200 → 攻击斩杀线也是第6层(50400)，第7层(58800)不达标
        self.assertEqual(scheduler.zhaixing_safe_floor(attrs), 6)
        self.assertFalse(scheduler.zhaixing_safe_floor({}))
        self.assertEqual(scheduler.parse_attributes("背包整理完成"), {})

    def test_survive_line_only_boundary(self):
        # ②生命/5+防御×2=132000 到第11层(109200)，第12层(134400)超；
        # 但防爆9000只到第5层暴击(9000)，第6层(10800)就超 → 安全区=5
        attrs = {"dodge": None, "hp": 600000, "def_min": 6000, "crit_guard": 9000}
        self.assertEqual(scheduler.zhaixing_safe_floor(attrs), 5)

    def test_gate_stops_before_enter(self):
        out, queries, plain = self._run({
            "摘星": self.TOKEN_BLOB, "今日摘星": self.DAILY_BLOB,
            "属性": self.ATTR_BLOB})
        self.assertEqual(out["status"], "skipped")
        self.assertIn("属性斩杀线", out["why"])
        self.assertIn("第 6 层", out["why"])
        self.assertIn("第 9 层", out["why"])
        plain.assert_not_called()
        # 只发了三条查询：今日摘星 / 背包摘星令 / 属性（2026-11-30 起今日摘星先查），
        # 绝没有发进入指令
        self.assertEqual(queries, ["今日摘星", "背包 摘星", "属性"])
        zt = self.state.data["zhaixing_tower"]
        self.assertEqual(zt["safe_floor"], 6)
        self.assertIn("属性斩杀线", zt["done_reason"])

    def test_unreadable_attrs_still_climbs(self):
        # 属性读不出：不启用闸门，照旧进场（保持旧行为，别被 OCR 噪声卡死）
        out, queries, _ = self._run({
            "摘星": self.TOKEN_BLOB, "今日摘星": self.DAILY_BLOB,
            "属性": "背包整理完成"})
        self.assertIn("进入#摘星楼", queries)
        self.assertIsNone(self.state.data["zhaixing_tower"].get("safe_floor"))


class TestWorldbossIndependentSkillCd(unittest.TestCase):
    """用户 2026-11-23：世界boss 独立冷却池 + 按游戏面板 cd:HH:MM:SS 定时。

    真实样本（20261121 00:26:24 的 worldboss_attack raw）：
    =====我的技能=====【神威斩】cd:00:26:44【天帝之怒】cd:00:26:50
    【神恩浩荡】cd:00:27:06【天道裁决】cd:00:27:12【回血】可用
    cd 是墙钟到点时刻（当时只差 20~90 秒），旧逻辑却一律再压 600 秒。
    """

    REAL_CD_BLOB = (
        "=====我的技能=====【神威斩】cd:00:26:44【天帝之怒】cd:00:26:50"
        "【神恩浩荡】cd:00:27:06【天道裁决】cd:00:27:12【回血】可用"
    )

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="wb_cd_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_real_ledger_cd_is_wallclock_not_600s(self):
        now = datetime(2026, 11, 21, 0, 26, 24).timestamp()
        board = scheduler.parse_worldboss_skill_board_cd(self.REAL_CD_BLOB, now=now)
        self.assertFalse(board["q"][0])
        self.assertAlmostEqual(board["q"][1] - now, 26, delta=1)
        self.assertFalse(board["e"][0])
        self.assertAlmostEqual(board["e"][1] - now, 48, delta=1)
        self.assertFalse(board["a"][0])   # 面板有 CD，但 a 是 free 技能，池里不拦

    def test_available_and_numeric_board_clears_pool(self):
        now = time.time()
        scheduler._mark_worldboss_skill_cd(
            self.state, self.cfg, ["e", "w", "q"], now=now)
        scheduler._apply_worldboss_skill_board(
            self.state, self.cfg, SKILL_BOARD_BLOB, now=now)
        self.assertEqual(scheduler._shared_skill_pool(self.cfg), {})
        ready, cooling = scheduler._worldboss_skills_ready(
            self.state, self.cfg, ["e", "w", "q"], now=now)
        self.assertEqual(ready, ["e", "w", "q"])
        self.assertEqual(cooling, [])

    def test_real_cd_overwrites_local_600s_fallback(self):
        now = datetime(2026, 11, 21, 0, 26, 24).timestamp()
        scheduler._mark_worldboss_skill_cd(
            self.state, self.cfg, ["e", "w", "q"], now=now)
        scheduler._apply_worldboss_skill_board(
            self.state, self.cfg, self.REAL_CD_BLOB, now=now)
        pool = scheduler._shared_skill_pool(self.cfg)
        self.assertLess(pool["q"], now + 60)       # 26 秒，不是兜底的分钟级
        self.assertLess(pool["e"], now + 60)
        ready, _ = scheduler._worldboss_skills_ready(
            self.state, self.cfg, ["e", "w", "q"], now=now + 50)
        self.assertEqual(ready, ["e", "w", "q"])

    def test_shared_pool_never_written_by_worldboss(self):
        # 2026-11-25：世界boss 写的是共用文件，乱斗的 state.json skill_cd 不动
        keep = time.time() + 999
        self.state.data["skill_cd"] = {"q": keep}
        scheduler._mark_worldboss_skill_cd(self.state, self.cfg, ["e", "w", "q"])
        scheduler._apply_worldboss_skill_board(
            self.state, self.cfg, SKILL_BOARD_BLOB)
        self.assertEqual(self.state.data["skill_cd"], {"q": keep})

    def test_shared_pool_cooling_does_not_block_worldboss(self):
        self.state.data["skill_cd"] = {"e": time.time() + 600,
                                       "w": time.time() + 600,
                                       "q": time.time() + 600}
        ready, cooling = scheduler._worldboss_skills_ready(
            self.state, self.cfg, ["e", "w", "q"])
        self.assertEqual(ready, ["e", "w", "q"])
        self.assertEqual(cooling, [])

    def test_missing_skill_in_board_keeps_fallback(self):
        now = time.time()
        scheduler._mark_worldboss_skill_cd(
            self.state, self.cfg, ["e", "w", "q"], now=now)
        scheduler._apply_worldboss_skill_board(
            self.state, self.cfg, "【天帝之怒】可用", now=now)
        pool = scheduler._shared_skill_pool(self.cfg)
        self.assertNotIn("q", pool)                 # 面板明确的清掉
        self.assertGreater(pool["e"], now)          # 没读到的保持兜底
        self.assertGreater(pool["w"], now)

    def test_no_board_keeps_fallback(self):
        now = time.time()
        scheduler._mark_worldboss_skill_cd(
            self.state, self.cfg, ["e", "w", "q"], now=now)
        scheduler._apply_worldboss_skill_board(self.state, self.cfg, "", now=now)
        self.assertEqual(len(scheduler._shared_skill_pool(self.cfg)), 3)

    def test_cross_midnight_cd(self):
        now = datetime(2026, 11, 23, 23, 59, 50).timestamp()
        board = scheduler.parse_worldboss_skill_board_cd(
            "【天帝之怒】cd:00:00:30", now=now)
        self.assertFalse(board["q"][0])
        self.assertAlmostEqual(board["q"][1] - now, 40, delta=1)

    def test_cd_already_passed_is_ready(self):
        now = datetime(2026, 11, 23, 0, 30, 0).timestamp()
        blob = "【天帝之怒】cd:00:26:44"
        board = scheduler.parse_worldboss_skill_board_cd(blob, now=now)
        self.assertTrue(board["q"][0])
        scheduler._mark_worldboss_skill_cd(self.state, self.cfg, ["q"], now=now)
        scheduler._apply_worldboss_skill_board(self.state, self.cfg, blob, now=now)
        self.assertNotIn("q", scheduler._shared_skill_pool(self.cfg))


class TestEquipRoutine(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="equip_exec_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, query_replies=(), overrides=None):
        if overrides:
            self.state.set_task_cfg("equip_upgrade", overrides)
        task = scheduler.find_effective(self.cfg, self.state, "equip_upgrade")
        sent = []

        def fake_send_plain(cfg, win, scale, text, wait=1.5):
            sent.append(text)
            return {"command": text, "ok": True, "verified": "ocr"}

        replies = iter(query_replies)

        def fake_query_reply(cfg, win, scale, text, accept, timeout=30,
                             changed=True, attempts=2, **kw):
            try:
                return next(replies)
            except StopIteration:
                return ""

        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_send_plain", side_effect=fake_send_plain), \
             mock.patch.object(scheduler, "_query_reply", side_effect=fake_query_reply), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True)
        return out, sent

    def test_first_run_sends_batch(self):
        out, sent = self._run(query_replies=(ROLE_BLOB,))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["char_level"], 105)
        self.assertEqual(sent, ["批量免费一键升级#1#2#3#4#5#6#7#8#9#10#11#12#13#14"])
        self.assertEqual(self.state.data["equip_level"]["level"], 105)

    def test_same_level_second_run_skipped(self):
        self._run(query_replies=(ROLE_BLOB,))
        out, sent = self._run(query_replies=(ROLE_BLOB,))
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(sent, [])

    def test_char_leveled_sends_batch(self):
        role106 = ROLE_BLOB.replace("等级：105", "等级：106")
        out, sent = self._run(query_replies=(role106,))
        self.assertEqual(out["char_level"], 106)
        self.assertEqual(sent, ["批量免费一键升级#1#2#3#4#5#6#7#8#9#10#11#12#13#14"])
        self.assertEqual(self.state.data["equip_level"]["level"], 106)

    def test_slots_override_only_selected(self):
        # 控制台勾选序号覆盖（按序号升序拼接，最多 14 号）
        out, sent = self._run(query_replies=(ROLE_BLOB,),
                              overrides={"equip_slots": [14, 2, 5]})
        self.assertEqual(out["status"], "sent")
        self.assertEqual(sent, ["批量免费一键升级#2#5#14"])

    def test_legacy_literal_command_still_sent(self):
        # 旧配置 batch_command 直接写完整指令（无 {slots}）保持兼容
        self.cfg.equip = {"batch_command": "批量免费一键升级#1#2#3"}
        out, sent = self._run(query_replies=(ROLE_BLOB,))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(sent, ["批量免费一键升级#1#2#3"])

    def test_role_unreadable_fails(self):
        out, sent = self._run(query_replies=("",))
        self.assertEqual(out["status"], "failed")
        self.assertEqual(sent, [])

    def test_role_unreadable_with_cache_skips(self):
        # 先成功跑一次缓存等级 105；下次角色被刷屏读不出 → 按缓存跳过，不发升级
        self._run(query_replies=(ROLE_BLOB,))
        out, sent = self._run(query_replies=("",))
        self.assertEqual(out["status"], "skipped")
        self.assertIn("按上次等级", out["why"])
        self.assertEqual(sent, [])

    def test_no_config_skips(self):
        cfg = Config.load(self.cfg_path)
        cfg.equip = {}
        with mock.patch.object(scheduler, "_query_reply", return_value=ROLE_BLOB):
            out = scheduler._run_routine(cfg, None, None, "equip", None)
        self.assertEqual(out["status"], "skipped")
        self.assertIn("batch_command", out["why"])


class TestZhenlingRoutine(unittest.TestCase):
    """阵灵进度快照：觉醒由用户本人决定，脚本绝不 roll，只记台账。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="zhenling_exec_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, query_replies):
        task = next(t for t in self.cfg.tasks if t["name"] == "zhenling_awaken")
        sent = []

        def fake_send_plain(cfg, win, scale, text, wait=1.5):
            sent.append(text)
            return {"command": text, "ok": True, "verified": "ocr"}

        replies = iter(query_replies)

        def fake_query_reply(cfg, win, scale, text, accept, timeout=30,
                             changed=True, attempts=2, **kw):
            try:
                return next(replies)
            except StopIteration:
                return ""

        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_send_plain", side_effect=fake_send_plain), \
             mock.patch.object(scheduler, "_query_reply", side_effect=fake_query_reply), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True)
        return out, sent

    def test_logs_progress_without_rolling(self):
        # 只发「装备」查询，绝不发觉醒指令；10 槽进度全量入台账
        out, sent = self._run([
            equip_blob([(1, "攻击", 53), (8, "命中", 61), (5, "闪避", 73), (10, "生命", 78)]),
        ])
        self.assertEqual(out["status"], "skipped")
        self.assertIn("本人决定", out["why"])
        self.assertEqual(sent, [])
        slots = {p["slot"]: p["progress"] for p in out["pieces"]}
        self.assertEqual(slots, {1: 53, 8: 61, 5: 73, 10: 78})

    def test_unreadable_fails(self):
        out, sent = self._run([""])
        self.assertEqual(out["status"], "failed")
        self.assertIn("读不出", out["why"])
        self.assertEqual(sent, [])

    def test_ledger_event_progress(self):
        import json as _json

        self._run([equip_blob([(1, "攻击", 53), (8, "命中", 61)])])
        path = os.path.join(self.cfg.state_dir, "zhenling.jsonl")
        self.assertTrue(os.path.exists(path))
        with open(path, encoding="utf-8") as fh:
            row = _json.loads(fh.readline())
        self.assertEqual(row["event"], "progress")
        self.assertEqual([(p["slot"], p["progress"]) for p in row["pieces"]], [(1, 53), (8, 61)])

    def test_query_zhenling_progress_sends_equip_only(self):
        # 2026-12-19 用户：阵灵觉醒进度发「装备」就能获得到——按钮只发装备不发觉醒
        queried = []

        def fake_query_reply(cfg, win, scale, text, accept, timeout=30,
                             changed=True, attempts=2, **kw):
            queried.append(text)
            blob = equip_blob([(1, "攻击", 53), (8, "命中", 61)])
            return blob if accept(blob) else ""

        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch.object(scheduler, "_ensure_chat",
                               return_value=({"matched": "x", "title_text": "x"}, object())), \
             mock.patch.object(scheduler, "_query_reply", side_effect=fake_query_reply), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.query_zhenling_progress(self.cfg)
        self.assertTrue(out["ok"])
        self.assertEqual(queried, ["装备"])
        self.assertEqual([(p["slot"], p["progress"]) for p in out["pieces"]],
                         [(1, 53), (8, 61)])

    def test_query_zhenling_progress_unreadable(self):
        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch.object(scheduler, "_ensure_chat",
                               return_value=({"matched": "x", "title_text": "x"}, object())), \
             mock.patch.object(scheduler, "_query_reply", return_value=""), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.query_zhenling_progress(self.cfg)
        self.assertFalse(out["ok"])
        self.assertIn("读不出", out["why"])


class TestZhenlingAutoRoutine(unittest.TestCase):
    """一键觉醒阵灵：背包数量 + 装备进度双闸门（用户 2026-11-28）。"""

    BAG = ("@sky========[113]天罡阵灵(25)[114]泽海阵灵×21[115]万象阵灵(19)"
           "[116]破界阵灵(30)========⚠️背包已使用100/210")

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="zhenling_auto_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)
        self.task = next(t for t in self.cfg.tasks if t["name"] == "zhenling_auto")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, bag, equip, overrides=None, after_equip=None):
        if overrides:
            self.state.set_task_cfg("zhenling_auto", overrides)
        task = scheduler.find_effective(self.cfg, self.state, "zhenling_auto")
        sent, queries = [], []
        equip_calls = 0

        def fake_send_plain(cfg, win, scale, text, wait=1.5):
            sent.append(text)
            return {"command": text, "ok": True, "verified": "ocr"}

        def fake_query_reply(cfg, win, scale, text, accept, timeout=30,
                             changed=True, attempts=2, **kw):
            nonlocal equip_calls
            queries.append(text)
            if "背包" in text:
                reply = bag
            else:
                equip_calls += 1
                reply = after_equip if equip_calls > 1 and after_equip is not None else equip
            return reply if accept(reply) else ""

        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_send_plain", side_effect=fake_send_plain), \
             mock.patch.object(scheduler, "_query_reply", side_effect=fake_query_reply), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True)
        return out, sent, queries

    @staticmethod
    def _equip(entries):
        parts = ["======当前装备======"]
        for slot, spirit, prog in entries:
            parts.append("【%d】【装备名】等级lv.105(攻击)lv.2强化lv.10%s%d%%"
                         % (slot, spirit, prog))
        parts.append("======指令提示======升级#序号强化#序号")
        return "".join(parts)

    def test_awakens_only_under_threshold_and_above_stock(self):
        equip = self._equip([(1, "天罡阵灵", 53), (2, "泽海阵灵", 58),
                             (3, "天罡阵灵", 65), (5, "万象阵灵", 30),
                             (9, "万象阵灵", 67), (10, "破界阵灵", 78)])
        after = self._equip([(1, "天罡阵灵", 63), (2, "泽海阵灵", 68),
                             (3, "天罡阵灵", 65), (5, "万象阵灵", 30),
                             (9, "万象阵灵", 67), (10, "破界阵灵", 78)])
        out, sent, queries = self._run(
            self.BAG, equip, {"awaken_slots": [1, 2, 3, 5, 9, 10]}, after_equip=after)
        self.assertEqual(out["status"], "sent")
        self.assertEqual(queries, ["背包 阵灵", "装备", "装备"])
        self.assertEqual(sent, ["一键觉醒阵灵#1#10", "一键觉醒阵灵#2#10"])
        why = {x["slot"]: x["why"] for x in out["skipped"]}
        self.assertIn("65", why[3])          # 65% 整不自动觉醒
        self.assertIn("保留", why[5])        # 19≤20 保留
        self.assertIn("本人手动", why[9])
        self.assertIn("本人手动", why[10])

        path = os.path.join(self.cfg.state_dir, "zhenling.jsonl")
        with open(path, encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual([r["event"] for r in rows], ["progress", "awaken", "progress"])
        self.assertEqual(len(rows[1]["items"]), 2)
        self.assertEqual(rows[0]["pieces"][0]["progress"], 53)
        self.assertEqual(rows[-1]["pieces"][0]["progress"], 63)
        self.assertEqual(out["pieces"][0]["progress"], 63)

    def test_page_overrides_count_and_stock(self):
        equip = self._equip([(1, "天罡阵灵", 53), (2, "泽海阵灵", 58)])
        out, sent, _ = self._run(self.BAG, equip, {
            "awaken_slots": [1, 2], "awaken_count": 5, "awaken_min_stock": 30})
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(sent, [])
        self.assertTrue(all("保留" in x["why"] for x in out["skipped"]))

    def test_unreadable_bag_never_guesses(self):
        equip = self._equip([(1, "天罡阵灵", 53)])
        out, sent, queries = self._run("背包整理完成", equip, {"awaken_slots": [1]})
        self.assertEqual(out["status"], "failed")
        self.assertIn("读不出", out["why"])
        self.assertEqual(sent, [])
        self.assertEqual(queries, ["背包 阵灵", "装备"])
        with open(os.path.join(self.cfg.state_dir, "zhenling.jsonl"), encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual([r["event"] for r in rows], ["progress"])
        self.assertEqual(rows[0]["pieces"][0]["progress"], 53)

    def test_incomplete_equip_is_rejected(self):
        partial = "【4】【共工触山裤】等级lv.111(命暴)强化lv.28天雷阵灵68%"
        out, sent, _ = self._run(self.BAG, partial, {"awaken_slots": [4]})
        self.assertEqual(out["status"], "failed")
        self.assertIn("装备回复", out["why"])
        self.assertEqual(sent, [])
        self.assertFalse(os.path.exists(os.path.join(self.cfg.state_dir, "zhenling.jsonl")))


class TestZhenfaUpgradeRoutine(unittest.TestCase):
    """阵法逐件升级：按 9/10/1 顺序发 升级阵法#N，回复记台账。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="zhenfa_exec_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, query_replies, reply_for=None):
        return self._run_with_queries(query_replies, reply_for)[:2]

    def _run_with_queries(self, query_replies, reply_for=None):
        task = scheduler.find_effective(self.cfg, self.state, "zhenfa_upgrade")
        sent = []
        queries = []

        def fake_send_plain(cfg, win, scale, text, wait=1.5):
            sent.append(text)
            return {"command": text, "ok": True, "verified": "ocr"}

        replies = iter(query_replies)
        reply_for = reply_for or {}

        def fake_query_reply(cfg, win, scale, text, accept, timeout=30,
                             changed=True, attempts=2, **kw):
            queries.append(text)
            if text in reply_for:
                value = reply_for[text]
                if isinstance(value, list):
                    return value.pop(0) if value else ""
                return value
            try:
                return next(replies)
            except StopIteration:
                return ""

        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_send_plain", side_effect=fake_send_plain), \
             mock.patch.object(scheduler, "_query_reply", side_effect=fake_query_reply), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True)
        return out, sent, queries

    def test_sends_priority_order_and_logs(self):
        import json as _json

        out, sent = self._run([ZHENFA_BLOB, "已升级", "材料不足：缺百炼玄铁×10", ""])
        self.assertEqual(out["status"], "sent")
        self.assertEqual(sent, [])
        self.assertEqual([i["slot"] for i in out["items"]], [9, 10, 1])
        self.assertIn("不足", out["items"][1]["reply"])
        path = os.path.join(self.cfg.state_dir, "zhenfa.jsonl")
        with open(path, encoding="utf-8") as fh:
            row = _json.loads(fh.readline())
        self.assertEqual(row["event"], "upgrade")
        self.assertEqual(len(row["items"]), 3)

    def test_slots_override_from_page(self):
        # 页面覆盖的升级顺序优先于 config（用户 2026-11-21：阵灵优先 10、3）
        self.state.set_task_cfg("zhenfa_upgrade", {"slots": [10, 3]})
        out, sent = self._run(["已升级", "已升级"])
        self.assertEqual(out["status"], "sent")
        self.assertEqual([i["slot"] for i in out["items"]], [10, 3])

    def test_slots_override_cleared_falls_back(self):
        # 页面覆盖清空（slots=None）→ 回退 config 顺序
        self.state.set_task_cfg("zhenfa_upgrade", {"slots": None})
        out, sent = self._run(["已升级", "已升级", "已升级"])
        self.assertEqual([i["slot"] for i in out["items"]], [9, 10, 1])

    def test_mark_priority_reorders_slots(self):
        # 2026-12-06 阵法图鉴：upgrade_priority 按卦位被动价值重排升级顺序；
        # 未列出的卦位（生门/开门等无独立被动）排最后，同优先级保持原顺序。
        # 面板槽位：1=乾 4=震 5=巽 9=生门 → 期望 5(巽)、1(乾)、9、4。
        self.cfg.zhenfa["upgrade_priority"] = ["巽", "乾"]
        self.state.set_task_cfg("zhenfa_upgrade", {"slots": [9, 4, 5, 1]})
        out, _ = self._run([ZHENFA_BLOB, "已升级", "已升级", "已升级", "已升级"])
        self.assertEqual([i["slot"] for i in out["items"]], [5, 1, 9, 4])

    def test_no_priority_keeps_configured_order(self):
        # 不配 upgrade_priority：完全沿用 upgrade_slots / 页面覆盖的旧顺序
        self.state.set_task_cfg("zhenfa_upgrade", {"slots": [9, 4, 5, 1]})
        out, _ = self._run([ZHENFA_BLOB, "已升级", "已升级", "已升级", "已升级"])
        self.assertEqual([i["slot"] for i in out["items"]], [9, 4, 5, 1])

    def test_carves_uncarved_slot_before_upgrade(self):
        self.state.set_task_cfg("zhenfa_upgrade", {"slots": [7]})
        _, _, queries = self._run_with_queries([], reply_for={
            "我的阵法": ZHENFA_UNCARVED_BLOB,
            "刻画#7#乾": "刻画成功",
            "升级阵法#7": "升级成功",
        })
        self.assertEqual(queries, ["我的阵法", "刻画#7#乾", "升级阵法#7"])

    def test_does_not_carve_already_carved_slot(self):
        self.state.set_task_cfg("zhenfa_upgrade", {"slots": [7]})
        _, _, queries = self._run_with_queries([], reply_for={
            "我的阵法": ZHENFA_BLOB,
            "升级阵法#7": "升级成功",
        })
        self.assertEqual(queries, ["我的阵法", "升级阵法#7"])

    def test_upgrade_carve_hint_retries_once(self):
        self.state.set_task_cfg("zhenfa_upgrade", {"slots": [7]})
        out, _, queries = self._run_with_queries([], reply_for={
            "我的阵法": ZHENFA_BLOB,
            "升级阵法#7": [ZHENFA_CARVE_HINT, "升级成功"],
            "刻画#7#乾": "刻画成功",
        })
        self.assertEqual(out["status"], "sent")
        self.assertEqual(queries, ["我的阵法", "升级阵法#7", "刻画#7#乾", "升级阵法#7"])

    def test_upgrade_invalid_carve_hint_does_not_send_carve(self):
        self.state.set_task_cfg("zhenfa_upgrade", {"slots": [7]})
        _, _, queries = self._run_with_queries([], reply_for={
            "我的阵法": "",
            "升级阵法#7": "❌ 【精卫衔石链】尚未刻画，请先【刻画#7#邪】",
        })
        self.assertEqual(queries, ["我的阵法", "升级阵法#7"])

    def test_no_config_skips(self):
        cfg = Config.load(self.cfg_path)
        cfg.zhenfa = {}
        with mock.patch.object(scheduler, "_query_reply", return_value="已升级"):
            out = scheduler._run_routine(cfg, None, None, "zhenfa", None)
        self.assertEqual(out["status"], "skipped")
        self.assertIn("upgrade_slots", out["why"])


class TestZhenfaCarveRoutine(unittest.TestCase):
    """阵法刻画独立开关（用户 2026-12-06）：全部刻画完成后自动关闭任务开关。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="zhenfa_carve_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, query_replies, reply_for=None):
        task = scheduler.find_effective(self.cfg, self.state, "zhenfa_carve")
        queries = []
        replies = iter(query_replies)
        reply_for = reply_for or {}

        def fake_query_reply(cfg, win, scale, text, accept, timeout=30,
                             changed=True, attempts=2, **kw):
            queries.append(text)
            if text in reply_for:
                value = reply_for[text]
                if isinstance(value, list):
                    return value.pop(0) if value else ""
                return value
            try:
                return next(replies)
            except StopIteration:
                return ""

        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_send_plain",
                               side_effect=lambda *a, **k: {"ok": True}), \
             mock.patch.object(scheduler, "_query_reply", side_effect=fake_query_reply), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True)
        return out, queries

    def _disabled(self):
        return self.state.task_cfg("zhenfa_carve").get("enabled") is False

    def test_all_carved_auto_disables(self):
        out, queries = self._run([ZHENFA_BLOB])
        self.assertEqual(out["status"], "skipped")
        self.assertIn("自动关闭", out["why"])
        self.assertEqual(queries, ["我的阵法"])
        self.assertTrue(self._disabled())

    def test_carve_then_auto_disables(self):
        out, queries = self._run([], reply_for={
            "我的阵法": [ZHENFA_UNCARVED_BLOB, ZHENFA_BLOB],
            "刻画#7#乾": "刻画成功",
        })
        self.assertEqual(out["status"], "sent")
        self.assertTrue(out["auto_disabled"])
        self.assertEqual(queries, ["我的阵法", "刻画#7#乾", "我的阵法"])
        self.assertTrue(self._disabled())

    def test_carves_weapon_first_then_requeries(self):
        """用户 2026-12-09：先刻武器，刻完重查「我的阵法」再刻其他装备。"""
        out, queries = self._run([], reply_for={
            "我的阵法": [ZHENFA_WEAPON_UNCARVED_BLOB, ZHENFA_UNCARVED_BLOB, ZHENFA_BLOB],
            "刻画#1#乾": "刻画成功",
            "刻画#7#乾": "刻画成功",
        })
        self.assertEqual(out["status"], "sent")
        self.assertTrue(out["auto_disabled"])
        self.assertEqual(queries, ["我的阵法", "刻画#1#乾", "我的阵法",
                                   "刻画#7#乾", "我的阵法"])
        self.assertTrue(self._disabled())

    def test_unreadable_panel_does_not_disable(self):
        out, queries = self._run([""])
        self.assertEqual(out["status"], "failed")
        self.assertEqual(queries, ["我的阵法"])
        self.assertFalse(self._disabled())

    def test_incomplete_stays_enabled(self):
        out, queries = self._run([], reply_for={
            "我的阵法": [ZHENFA_UNCARVED_BLOB, ZHENFA_UNCARVED_BLOB],
            "刻画#7#乾": "材料不足：缺阵法石",
        })
        self.assertEqual(out["status"], "sent")
        self.assertFalse(out["auto_disabled"])
        self.assertEqual(queries, ["我的阵法", "刻画#7#乾", "我的阵法"])
        self.assertFalse(self._disabled())

    def test_gap_panel_carves_all_slots_by_gap_marks(self):
        """2026-12-13 用户（飞龙在天）：武器已刻，其余 9 件按缺口卦位逐个刻画。"""
        out, queries = self._run([], reply_for={
            "我的阵法": [ZHENFA_GAP_BLOB, ZHENFA_BLOB],
        })
        self.assertEqual(out["status"], "sent")
        carved = [q for q in queries if q.startswith("刻画#")]
        self.assertEqual(carved, ["刻画#2#兑", "刻画#3#离", "刻画#4#震", "刻画#5#巽",
                                  "刻画#6#坎", "刻画#7#艮", "刻画#8#坤", "刻画#9#生门",
                                  "刻画#10#开门"])
        self.assertEqual([i["slot"] for i in out["items"]], list(range(2, 11)))
        self.assertTrue(out["auto_disabled"])
        self.assertTrue(self._disabled())

    def test_gap_panel_never_auto_disables_while_gaps_remain(self):
        """回归：缺口还没刻完时不得误判「全部已刻画」把开关关掉。"""
        out, queries = self._run([], reply_for={
            "我的阵法": [ZHENFA_GAP_BLOB, ZHENFA_GAP_BLOB],
            "刻画#2#兑": "❌ 材料不足：阵法石×3",
        })
        self.assertEqual(out["status"], "sent")
        self.assertFalse(out["auto_disabled"])
        self.assertFalse(self._disabled())
        self.assertEqual(len([q for q in queries if q.startswith("刻画#")]), 9)
        self.assertEqual(out["items"][0]["ok"], False)
        self.assertEqual(out["items"][0]["why"], "缺材料")


STATUS_XP_ACTIVE = "我的状态 当前血量:42685/157770 打怪冷19分58秒 双倍经验卡生效中(剩余113小时21分钟)"
STATUS_XP_LOW = "我的状态 当前血量:42685/157770 双倍经验卡生效中(剩余10小时30分钟)"
STATUS_XP_EXPIRED = "我的状态 当前血量:42685/157770 双倍经验卡已过期"
STATUS_NO_XP = "我的状态 当前血量:42685/157770 打怪冷19分58秒 世界boss:今日已进攻1/24场"
BUY_REPLY = "金币购买成功！获得双倍经验卡×10，金币-5000000"
USE_REPLY = "使用成功！双倍经验生效，剩余2400小时"


def zhengba_board(delta_a=0, delta_q=0, delta_w=0, delta_e=0, avail=()):
    """按实测格式拼「争霸技能」回复：delta 秒为 cd 相对现在的时间，avail 里的是「可用」。"""

    def slot(key, delta):
        if key in avail:
            return "可用"
        return "cd:%s" % time.strftime("%H:%M:%S", time.localtime(time.time() + delta))

    return (
        "=====争霸技能=====【神威斩】%s【天帝之怒】%s【神恩浩荡】%s【天道裁决】%s "
        "伤害:固定6666666,出手立即获得等额经验 冷却:各技能独立5分钟 "
        "出击:争霸#a/争霸#q/争霸#w/争霸#e" % (slot("a", delta_a), slot("q", delta_q),
                                             slot("w", delta_w), slot("e", delta_e))
    )


class TestXpCardRoutine(unittest.TestCase):
    """双倍经验卡补货（用户 2026-11-27）：剩余<24h/没卡→买10张+用10张；读不出绝不买；每天一次。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="xpcard_exec_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, query_replies=()):
        task = next(t for t in self.cfg.tasks if t["name"] == "xp_card")
        queries = []
        replies = iter(query_replies)

        def fake_query_reply(cfg, win, scale, text, accept, timeout=30,
                             changed=True, attempts=2, **kw):
            queries.append(text)
            try:
                blob = next(replies)
            except StopIteration:
                return ""
            return blob if accept(blob) else ""

        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_query_reply", side_effect=fake_query_reply), \
             mock.patch.object(scheduler, "_visible_paiwei_panel", return_value=""), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True)
        return out, queries

    def test_active_card_skips_no_buy(self):
        # 剩余113h 远超 24h 阈值 → 不补
        out, queries = self._run([STATUS_XP_ACTIVE])
        self.assertEqual(out["status"], "skipped")
        self.assertIn("无需补货", out["why"])
        self.assertEqual(queries, ["状态"])

    def test_low_remaining_buys_ten_and_uses(self):
        # 剩余10h30m < 24h 阈值 → 买10张 + 用10张
        out, queries = self._run([STATUS_XP_LOW, BUY_REPLY, USE_REPLY])
        self.assertEqual(out["status"], "sent")
        self.assertTrue(out["bought"])
        self.assertTrue(out["used"])
        self.assertEqual(queries, ["状态", "金币购买#22*10", "使用#双倍经验卡*10"])

    def test_no_card_line_buys_ten_and_uses(self):
        out, queries = self._run([STATUS_NO_XP, BUY_REPLY, USE_REPLY])
        self.assertEqual(out["status"], "sent")
        self.assertTrue(out["bought"])
        self.assertEqual(queries, ["状态", "金币购买#22*10", "使用#双倍经验卡*10"])

    def test_explicit_expired_buys(self):
        out, queries = self._run([STATUS_XP_EXPIRED, BUY_REPLY, USE_REPLY])
        self.assertTrue(out["bought"])
        self.assertEqual(queries, ["状态", "金币购买#22*10", "使用#双倍经验卡*10"])

    def test_zero_left_buys(self):
        out, _ = self._run(["当前血量:1/2 双倍经验卡生效中(剩余0小时0分钟)", BUY_REPLY, USE_REPLY])
        self.assertTrue(out["bought"])

    def test_custom_cmds_and_threshold(self):
        # 自定义指令/阈值走 xp_card 配置段
        import yaml as _yaml
        self.cfg.raw["xp_card"] = {"buy_cmd": "金币购买#99*5", "use_cmd": "卡牌*5",
                                   "threshold_hours": 200}
        out, queries = self._run([STATUS_XP_ACTIVE, BUY_REPLY, USE_REPLY])
        self.assertTrue(out["bought"])   # 113h < 200h 阈值
        self.assertEqual(queries, ["状态", "金币购买#99*5", "卡牌*5"])

    def test_status_unreadable_never_buys(self):
        # 2026-12-01：读不出返回 failed（不占 at 时点），宽限期内下一 tick 重试
        out, queries = self._run(["", BUY_REPLY, USE_REPLY])
        self.assertEqual(out["status"], "failed")
        self.assertIn("不买", out["why"])
        self.assertEqual(queries, ["状态"])

    def test_boss_message_does_not_trigger_buy(self):
        # boss 战回复含「你：157770/157770」但没有当前血量/双倍，绝不能误买
        out, queries = self._run(["你:157770/157770 你对BOSS累计伤害:274970", BUY_REPLY, USE_REPLY])
        self.assertEqual(out["status"], "failed")
        self.assertEqual(queries, ["状态"])

    def test_xp_field_unparseable_conservative_skip(self):
        out, queries = self._run(["当前血量:1/2 双倍经验卡生效中", BUY_REPLY, USE_REPLY])
        self.assertEqual(out["status"], "failed")
        self.assertIn("读不出", out["why"])
        self.assertEqual(queries, ["状态"])

    def test_buy_reply_unreadable_still_records_bought(self):
        out, queries = self._run([STATUS_NO_XP, "", ""])
        self.assertEqual(out["status"], "sent")
        self.assertTrue(out["bought"])
        self.assertIn("无法确认", out["why"])
        self.assertEqual(queries, ["状态", "金币购买#22*10", "使用#双倍经验卡*10"])

    def test_second_run_same_day_no_rebuy(self):
        self._run([STATUS_NO_XP, BUY_REPLY, USE_REPLY])
        out, queries = self._run([STATUS_NO_XP, BUY_REPLY, USE_REPLY])
        self.assertEqual(out["status"], "skipped")
        self.assertIn("已买过", out["why"])
        self.assertEqual(queries, [])

    def test_buy_writes_ledger(self):
        import json as _json

        self._run([STATUS_NO_XP, BUY_REPLY, USE_REPLY])
        path = os.path.join(self.cfg.state_dir, "xpcard.jsonl")
        with open(path, encoding="utf-8") as fh:
            row = _json.loads(fh.readline())
        self.assertEqual(row["event"], "buy_and_use")
        self.assertEqual(row["buy_cmd"], "金币购买#22*10")
        self.assertEqual(row["use_cmd"], "使用#双倍经验卡*10")
        self.assertTrue(row["confirmed"])
        self.assertTrue(row["used"])


class TestGardenRoutine(unittest.TestCase):
    """2026-11-29 用户：灵植园开发——查探偷菜、查园收获/补种、每日升级+炼丹。
    11:21 真实回执教训：页脚「指令：…」是常驻帮助文本（含一键种植#灵植#阶、
    开垦#土地序号 等占位符），绝不能当提示执行；查园动作按正文结构化判定。"""

    SPY_STEAL = ("你查探了【张三】的灵植园，发现成熟且还能偷的灵植！"
                 "【偷菜】【查探灵植园】")
    SPY_EMPTY = ("你查探了【李四】的灵植园，没有可偷的灵植，"
                 "进入 30 分钟冷却")

    @staticmethod
    def _page(plot_seg, lands=6, cap=6, pest=False):
        plots = "\n\n".join(
            "%s 普通土地\n   【聚灵草】%s" % (chr(0x2460 + i), plot_seg)
            for i in range(6))
        return ("🌱【我的灵植园】\n灵植园等级：Lv.1\n灵植园经验：780/1000\n"
                "土地：%d/24\n可开垦上限：%d\n\n%s\n\n"
                "🐉 出战神兽：无%s\n第 1/4 页\n"
                "指令：种植#土地#灵植#阶　一键种植#灵植#阶　收获\n"
                "开垦#土地序号　土地升级#土地序号　灵植园升级　除虫"
                % (lands, cap, plots,
                   "\n ⚠️发现虫害，请及时除虫" if pest else ""))
    @staticmethod
    def _page_idle():
        # 2026-12-15 04:04 真实面板样式：6 块地全【空闲】可种1～1阶
        plots = "\n\n".join(
            "%s 普通土地\n   【空闲】可种1～1阶" % (chr(0x2460 + i))
            for i in range(6))
        return ("🌱【我的灵植园】\n灵植园等级：Lv.1\n灵植园经验：780/1000\n"
                "土地：6/24\n可开垦上限：6\n\n%s\n\n"
                "🐉 出战神兽：无\n第 1/4 页\n"
                "指令：种植#土地#灵植#阶　一键种植#灵植#阶　收获\n"
                "开垦#土地序号　土地升级#土地序号　灵植园升级　除虫" % plots)

    @classmethod
    def setUpClass(cls):
        cls.PAGE_GROWING = cls._page("生长中 25%")
        cls.PAGE_MATURE = cls._page("已成熟，可收获")
        cls.PAGE_CAPGAP = cls._page("生长中 25%", lands=3, cap=6)
        cls.PAGE_PEST = cls._page("生长中 25%", pest=True)
        cls.PAGE_IDLE = cls._page_idle()

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="garden_routine_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)  # 模板自带 garden_care（routine: garden）
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)
        self.plains = []
        self.queries = []
        self.replies = {}

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, **task_ov):
        # 2026-12-15：支持注入任务级覆盖（控制台卡片改的就是这些 key）
        task = dict(next(t for t in self.cfg.tasks if t["name"] == "garden_care"))
        task.update(task_ov)

        def fake_query(cfg, win, scale, text, accept, timeout=30, **kw):
            self.queries.append(text)
            for needle, blob in self.replies.items():
                if needle in text:
                    return blob
            return ""

        def fake_send_plain(cfg, win, scale, text, wait=1.5):
            self.plains.append(text)
            return {"command": text, "ok": True, "verified": True}

        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "g", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_guard_chat"), \
             mock.patch.object(scheduler, "_pre_sky_block", return_value=""), \
             mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
             mock.patch.object(scheduler, "_send_plain", side_effect=fake_send_plain), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            return scheduler.execute_task(self.cfg, self.state, task, True)

    def test_spy_steal_hint_executed(self):
        self.replies = {"查探灵植园": self.SPY_STEAL, "我的灵植园": self.PAGE_GROWING}
        out = self._run()
        # 偷菜（查探提示）执行一次；【查探灵植园】等非偷前缀不执行
        self.assertIn("偷菜", self.plains)
        self.assertEqual(self.plains.count("偷菜"), 1)
        self.assertEqual(self.plains.count("查探灵植园"), 0)  # 查探由 query 发，不重复
        self.assertTrue(out["status"] == "sent")

    def test_growing_page_never_fires_footer_placeholders(self):
        # 全部生长中：不发任何动作；页脚占位符（一键种植#灵植#阶、开垦#土地序号）
        # 和常驻【收获】【灵植园升级】【除虫】绝不误发
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_GROWING}
        self._run()
        for bad in ("一键种植#灵植#阶", "开垦#土地序号", "土地升级#土地序号",
                    "收获", "除虫", "种植#土地#灵植#阶"):
            self.assertNotIn(bad, self.plains)
        # 每日灵植园升级走 query（查回执），不是 plains 盲发
        self.assertNotIn("灵植园升级", self.plains)
        self.assertIn("灵植园升级", self.queries)

    def test_mature_page_harvest_replant_once(self):
        # 有成熟灵植：收获 + 一键种植#聚灵草#1 补种。
        # 2026-11-29 起一键种植走 _query_reply 读回执（在 queries 不在 plains）；
        # 回执正常 → 不买种子（4 页同指令去重，只读/发一次）。
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_MATURE}
        self._run()
        self.assertEqual(self.plains.count("收获"), 1)
        self.assertNotIn("下一页", self.plains)
        self.assertNotIn("购买灵植#1#1#6", self.plains)

    def test_seed_short_buys_from_shop(self):
        # 2026-11-29 用户：一键种植回执提示缺种子 → 去灵植商店买 6 颗聚灵草。
        # 指令「购买灵植#阶#序号#数量」，序号聚灵草=1，数量 garden.seed_qty=6。
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_MATURE,
                        "一键种植": "种植失败，聚灵草种子不足，无法种植"}
        self._run()
        self.assertEqual(self.plains.count("购买灵植#1#1#6"), 1)

    def test_seed_short_other_plant_uses_own_seq(self):
        # 非聚灵草按 GARDEN_PLANT_SEQ 取序号（血灵花=2）
        self.cfg.raw.setdefault("garden", {})["plant"] = "血灵花"
        self.cfg.raw["garden"]["tier"] = 2
        self.cfg.raw["garden"]["seed_qty"] = 10
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_MATURE,
                        "一键种植": "种子不足"}
        self._run()
        self.assertEqual(self.plains.count("购买灵植#2#2#10"), 1)

    def test_seed_ok_never_buys(self):
        # 回执正常（种植成功/读不出）绝不买种子——自动花金币只在明确缺种子时。
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_MATURE,
                        "一键种植": "一键种植成功，消耗聚灵草种子 24"}
        self._run()
        for cmd in self.plains:
            self.assertFalse(cmd.startswith("购买灵植#"), cmd)

    def test_land_gap_opens_next_plot(self):
        # 已开垦 3 < 可开垦上限 6 → 开垦#4；生长中不触发收获
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_CAPGAP}
        self._run()
        self.assertEqual(self.plains.count("开垦#4"), 1)
        self.assertNotIn("收获", self.plains)

    def test_cap_over_24_is_misread_never_opens(self):
        # 12:31 实测：跨行吞数字把 可开垦上限：6 读成 67/613，误发 开垦#7。
        # 园子总共 24 块地，cap>24 一律当误读，绝不发开垦
        page = self._page("生长中 25%", lands=6, cap=67)
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": page}
        self._run()
        self.assertNotIn("开垦#7", self.plains)
        for c in self.plains:
            self.assertFalse(c.startswith("开垦#"), c)

    def test_pest_triggers_chuchong(self):
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_PEST}
        self._run()
        self.assertEqual(self.plains.count("除虫"), 1)

    def test_pest_real_word_lingchong_laii(self):
        # 2026-11-29 22:39 真实回执：虫害文案是「🐛灵虫来袭，请【除虫】」，
        # 此前 pest 只认「虫害/害虫/生虫/长虫」→ 真实页面有虫不除虫，已修。
        real = self._page("生长中 0%\n   成熟：2小时后", pest=True).replace(
            "⚠️发现虫害，请及时除虫", "🐛灵虫来袭，请【除虫】")
        st = scheduler._garden_page_state(real)
        self.assertTrue(st["pest"])
        self.assertEqual(st["growing"], 6)
        self.assertEqual((st["lands"], st["cap"]), (6, 6))
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": real}
        self._run()
        self.assertEqual(self.plains.count("除虫"), 1)

    def test_no_money_mode_single_page_no_upgrade_reclaim_pill(self):
        # 用户 2026-11-29 21:47：只查「我的灵植园#1」；没钱升级——开垦/
        # 灵植园升级/炼丹全停，收获/除虫/种植保留。
        self.cfg.raw.setdefault("garden", {}).update(
            pages=1, reclaim=False, land_upgrade=False, pill=False)
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_CAPGAP}
        self._run()
        # 只查第 1 页，不翻页
        self.assertEqual(self.queries.count("我的灵植园#1"), 1)
        for q in self.queries:
            self.assertTrue(not q.startswith("我的灵植园#2"), q)
        # 花钱动作全停
        self.assertNotIn("开垦#4", self.plains)
        self.assertNotIn("灵植园升级", self.queries)
        self.assertNotIn("炼丹#破界丹", self.queries)
        # 收获/除虫仍按第 1 页状态正常发（PAGE_CAPGAP 全生长中→无收获无除虫）

    def test_no_money_mode_keeps_harvest_and_replant(self):
        # 只查第 1 页的模式下，成熟页的 收获→一键种植 照常执行
        self.cfg.raw.setdefault("garden", {}).update(
            pages=1, reclaim=False, land_upgrade=False, pill=False)
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_MATURE}
        self._run()
        self.assertEqual(self.plains.count("收获"), 1)
        # 一键种植走 query 读回执（判缺种子），不在 plains
        self.assertEqual(self.queries.count("一键种植#聚灵草#1"), 1)

    def test_daily_upgrade_and_pill_once(self):
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_GROWING}
        self._run()
        self.assertEqual(self.queries.count("灵植园升级"), 1)
        self.assertEqual(self.queries.count("炼丹#破界丹"), 1)
        self.plains.clear()
        self.queries.clear()
        self._run()  # 同日第二轮
        self.assertNotIn("灵植园升级", self.queries)
        self.assertNotIn("炼丹#破界丹", self.queries)
        # 查园/查探每轮照常（query 发出）
        self.assertIn("我的灵植园#1", self.queries)
        self.assertIn("查探灵植园", self.queries)

    def test_unreadable_replies_no_blind_sends(self):
        self.replies = {}  # 全部读不出
        out = self._run()
        # 查园/查探的提示指令一条不发；每日升级/炼丹仍查（当日记账）
        self.assertNotIn("收获", self.plains)
        self.assertNotIn("偷菜", self.plains)
        self.assertIn("炼丹#破界丹", self.queries)

    def test_idle_state_parsed(self):
        # 2026-12-15：空闲空地计数（裸词「空闲」，带不带【】都中）
        st = scheduler._garden_page_state(self.PAGE_IDLE)
        self.assertEqual(st["idle"], 6)
        self.assertEqual(st["mature"], 0)
        self.assertEqual(st["growing"], 0)
        # 全生长中页不计空闲
        self.assertEqual(scheduler._garden_page_state(self.PAGE_GROWING)["idle"], 0)

    def test_idle_page_triggers_replant_and_seed_buy(self):
        # 2026-12-15 死锁修复：6 块地全【空闲】（mature=0）也要发一键种植——
        # 此前只在有成熟时补种，12 月整月 0 次补种、0 次买种子。
        # 回执提示缺种子 → 同轮购买灵植#1#1#6，下一轮见空地再种。
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_IDLE,
                        "一键种植": "种植失败，聚灵草种子不足"}
        self._run()
        self.assertEqual(self.queries.count("一键种植#聚灵草#1"), 2)  # 缺种子 1 次 + 买后补种 1 次
        self.assertEqual(self.plains.count("购买灵植#1#1#6"), 1)
        self.assertNotIn("收获", self.plains)  # 空地无成熟，不收获
        with open(os.path.join(self.cfg.state_dir, "goldshop.jsonl"), encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual(rows[-1]["gold"], 3000000)  # 6 颗聚灵草 × 50万

    def test_idle_page_seed_ok_never_buys(self):
        # 空地补种成功 → 绝不买种子（自动花金币只在明确缺种子回执时）
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_IDLE,
                        "一键种植": "一键种植成功，消耗聚灵草种子 6"}
        self._run()
        self.assertEqual(self.queries.count("一键种植#聚灵草#1"), 1)
        for cmd in self.plains:
            self.assertFalse(cmd.startswith("购买灵植#"), cmd)

    def test_partial_page_idle_only_still_replants(self):
        # 2026-12-15 04:04 真实场景：长面板头部（灵植园等级/土地：x/x）被顶出
        # 可视区，只剩 ④⑤⑥【空闲】+页脚。accept 已加「空闲」能读出，
        # 读出后 idle>0 必须触发补种。
        partial = ("④ 普通土地\n【空闲】可种1～1阶\n⑤ 普通土地\n【空闲】可种1～1阶\n"
                   "⑥ 普通土地\n【空闲】可种1～1阶\n🐉 出战神兽：无\n第 1/4 页\n"
                   "指令：种植#土地#灵植#阶　一键种植#灵植#阶　收获\n"
                   "开垦#土地序号　土地升级#土地序号　灵植园升级　除虫")
        st = scheduler._garden_page_state(partial)
        self.assertEqual(st["idle"], 3)
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": partial,
                        "一键种植": "一键种植成功"}
        self._run()
        self.assertEqual(self.queries.count("一键种植#聚灵草#1"), 1)

    def test_mixed_growing_and_idle_replants(self):
        # 混合页（生长中+空闲、无成熟）：空地也要补种，但不发收获
        page = ("🌱【我的灵植园】\n灵植园等级：Lv.1\n土地：6/24\n可开垦上限：6\n\n"
                "① 普通土地\n   【聚灵草】生长中 25%\n\n"
                "② 普通土地\n   【空闲】可种1～1阶\n\n"
                "🐉 出战神兽：无\n第 1/4 页\n"
                "指令：种植#土地#灵植#阶　一键种植#灵植#阶　收获")
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": page}
        self._run()
        self.assertEqual(self.queries.count("一键种植#聚灵草#1"), 1)
        self.assertNotIn("收获", self.plains)

    # ---- 2026-12-15 用户：购买种子和种几块地可配置 ----
    # 灵植商店#1 实价：聚灵草 50万/血灵花 100万/玄阳果 150万/九转莲 200万 金币；
    # 土地档位必须不低于种子阶。plant_lands>0 时逐块「种植#土地序号#灵植#阶」。
    PAGE_IDLE_P2 = ("🌱【我的灵植园】\n灵植园等级：Lv.3\n灵植园经验：1426/3000\n"
                    "土地：7/24\n可开垦上限：8\n\n"
                    "⑦ 普通土地\n   【空闲】可种1～1阶\n\n"
                    "🐉 出战神兽：无\n第 2/4 页\n"
                    "指令：种植#土地#灵植#阶　一键种植#灵植#阶　收获\n"
                    "开垦#土地序号　土地升级#土地序号　灵植园升级　除虫")

    def test_idle_plots_numbers_parsed(self):
        # 空地序号：圈号①-⑥→1-6；已种/生长中的地不进 idle_plots
        st = scheduler._garden_page_state(self.PAGE_IDLE)
        self.assertEqual(st["idle_plots"], [1, 2, 3, 4, 5, 6])
        st2 = scheduler._garden_page_state(self.PAGE_IDLE_P2)
        self.assertEqual(st2["idle_plots"], [7])
        self.assertEqual(scheduler._garden_page_state(self.PAGE_GROWING)["idle_plots"], [])
        self.assertEqual(scheduler._garden_page_state(self.PAGE_MATURE)["idle_plots"], [])

    def test_glued_cap_digit_not_used_as_plot(self):
        # 2026-12-15 真实回执：OCR 丢换行，「可开垦上限：8」与下一行「1普通土地
        # 【空闲】」粘成「可开垦上限：81普通土地【空闲】」。旧解析把地块号读成
        # 81/87 → 发「种植#81#聚灵草#1」被游戏回「命令错误」。上限取前缀、
        # 地块号取末位（且不超已开垦块数）。
        page = ("🌱【我的灵植园】\n灵植园等级：Lv.3\n土地：7/24\n可开垦上限：8"
                "1普通土地【空闲】可种1～1阶2普通土地【空闲】可种1～1阶"
                "7普通土地【空闲】可种1～1阶\n🐉 出战神兽：无\n第 2/4 页\n"
                "指令：种植#土地#灵植#阶　一键种植#灵植#阶　收获")
        st = scheduler._garden_page_state(page)
        self.assertEqual(st["cap"], 8)
        self.assertEqual(st["lands"], 7)
        self.assertEqual(st["idle_plots"], [1, 2, 7])

    def test_plant_lands_per_plot_mode(self):
        # plant_lands=2：逐块发种植#序号#聚灵草#1，最多种 2 块，不发一键种植
        self.cfg.raw.setdefault("garden", {}).update(
            pages=1, plant_lands=2, reclaim=False, land_upgrade=False, pill=False)
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_IDLE,
                        "种植#": "种植成功"}
        self._run()
        self.assertEqual(self.queries.count("种植#1#聚灵草#1"), 1)
        self.assertEqual(self.queries.count("种植#2#聚灵草#1"), 1)
        self.assertEqual(self.queries.count("种植#3#聚灵草#1"), 0)
        self.assertNotIn("一键种植#聚灵草#1", self.queries)
        for cmd in self.plains:
            self.assertFalse(cmd.startswith("购买灵植#"), cmd)

    def test_plant_lands_seed_short_buys_and_stops(self):
        # 逐块种植回执缺种子 → 买 seed_qty 颗并停本轮剩余种植（下轮再续）
        self.cfg.raw.setdefault("garden", {}).update(
            pages=1, plant_lands=3, seed_qty=6,
            reclaim=False, land_upgrade=False, pill=False)
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_IDLE,
                        "种植#1#": "种植失败，聚灵草种子不足"}
        self._run()
        self.assertEqual(self.queries.count("种植#1#聚灵草#1"), 1)
        self.assertEqual(self.plains.count("购买灵植#1#1#6"), 1)
        self.assertEqual(self.queries.count("种植#2#聚灵草#1"), 0)

    def test_seed_buy_disabled_never_buys(self):
        # seed_buy=false：一键模式缺种子也只记账，绝不花金币
        self.cfg.raw.setdefault("garden", {}).update(
            pages=1, seed_buy=False, reclaim=False, land_upgrade=False, pill=False)
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_IDLE,
                        "一键种植": "种植失败，聚灵草种子不足"}
        self._run()
        self.assertEqual(self.queries.count("一键种植#聚灵草#1"), 1)
        for cmd in self.plains:
            self.assertFalse(cmd.startswith("购买灵植#"), cmd)

    def test_plant_lands_across_pages(self):
        # 7 块地（第 1 页①-⑥ + 第 2 页⑦）plant_lands=7 → 跨页累计各种一块
        self.cfg.raw.setdefault("garden", {}).update(
            pages=2, plant_lands=7, reclaim=False, land_upgrade=False, pill=False)
        self.replies = {"查探灵植园": self.SPY_EMPTY,
                        "我的灵植园#1": self.PAGE_IDLE,
                        "我的灵植园#2": self.PAGE_IDLE_P2,
                        "种植#": "种植成功"}
        self._run()
        for no in range(1, 8):
            self.assertEqual(self.queries.count("种植#%d#聚灵草#1" % no), 1)
        self.assertNotIn("一键种植#聚灵草#1", self.queries)

    def test_chuchong_after_replant_once(self):
        # 2026-12-15 用户：种植完还要发除虫。一键补种后补一次除虫；
        # 本轮已因虫害除过（executed 去重）则不重复发。
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_IDLE,
                        "一键种植": "一键种植成功"}
        self._run()
        self.assertEqual(self.queries.count("一键种植#聚灵草#1"), 1)
        self.assertEqual(self.plains.count("除虫"), 1)

    def test_chuchong_after_per_plot_planting(self):
        # 逐块模式种完同样补一次除虫
        self.cfg.raw.setdefault("garden", {}).update(
            pages=1, plant_lands=2, reclaim=False, land_upgrade=False, pill=False)
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_IDLE,
                        "种植#": "种植成功"}
        self._run()
        self.assertEqual(self.queries.count("种植#1#聚灵草#1"), 1)
        self.assertEqual(self.plains.count("除虫"), 1)

    def test_no_planting_no_extra_chuchong(self):
        # 全生长中（无成熟无空地）：不种植就不补除虫；有虫害的除虫照常只一次
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_GROWING}
        self._run()
        self.assertNotIn("除虫", self.plains)
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_PEST}
        self._run()
        self.assertEqual(self.plains.count("除虫"), 1)  # 仅虫害那次，无补发

    # ---- 2026-12-15 用户：购买种子/种几块地在控制台卡片可配（task 覆盖优先） ----
    def test_task_override_seed_qty(self):
        # 卡片里把每次购买数量改成 3 → 买 3 颗，不再用 config 的 6
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_IDLE,
                        "一键种植": "种植失败，聚灵草种子不足"}
        self._run(seed_qty=3)
        self.assertEqual(self.plains.count("购买灵植#1#1#3"), 1)
        self.assertNotIn("购买灵植#1#1#6", self.plains)

    def test_task_override_seed_buy_off(self):
        # 卡片里关掉「自动购买种子」→ 即便缺种子也不花金币
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_IDLE,
                        "一键种植": "种植失败，聚灵草种子不足"}
        self._run(seed_buy=False)
        for cmd in self.plains:
            self.assertFalse(cmd.startswith("购买灵植#"), cmd)

    def test_task_override_plant_lands(self):
        # 卡片里设「每轮种 2 块」→ 逐块种植，超出不种
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_IDLE,
                        "种植#": "种植成功"}
        self._run(plant_lands=2)
        self.assertEqual(self.queries.count("种植#1#聚灵草#1"), 1)
        self.assertEqual(self.queries.count("种植#2#聚灵草#1"), 1)
        self.assertEqual(self.queries.count("种植#3#聚灵草#1"), 0)

    def test_task_override_plant_type_and_buy_seq(self):
        # 2026-12-15 用户：种植作物可选（聚灵草/血灵花/玄阳果/九转莲）。
        # 选血灵花 → 一键种植#血灵花#1，缺种子买「购买灵植#1#2#数量」（序号2）
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_IDLE,
                        "一键种植": "种植失败，血灵花种子不足"}
        self._run(plant="血灵花")
        self.assertEqual(self.queries.count("一键种植#血灵花#1"), 2)  # 缺种子 1 次 + 买后补种 1 次
        self.assertEqual(self.plains.count("购买灵植#1#2#6"), 1)
        self.assertNotIn("一键种植#聚灵草#1", self.queries)

    def test_task_override_plant_per_plot_mode(self):
        # 逐块模式下作物同样跟着配置走
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_IDLE,
                        "种植#": "种植成功"}
        self._run(plant="玄阳果", plant_lands=1)
        self.assertEqual(self.queries.count("种植#1#玄阳果#1"), 1)

    def test_task_override_tier(self):
        # 种子阶可配：tier=2 → 一键种植#聚灵草#2
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_IDLE,
                        "一键种植": "一键种植成功"}
        self._run(tier=2)
        self.assertEqual(self.queries.count("一键种植#聚灵草#2"), 1)

    # ---- 2026-12-16 用户：seed_qty=0 按空地自动计算购买数量 ----
    def test_auto_seed_qty_from_receipt_need_current(self):
        # 真实回执「【聚灵草种子】不足，需要7（当前1)」→ 补差买 6 颗
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_IDLE,
                        "一键种植": "【聚灵草种子】不足，需要7（当前1)"}
        self._run(seed_qty=0)
        self.assertEqual(self.plains.count("购买灵植#1#1#6"), 1)

    def test_auto_seed_qty_fallback_idle_count(self):
        # 回执没有需要/当前数字 → 按当页空地数（PAGE_IDLE 6 块空闲）买 6 颗
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_IDLE,
                        "一键种植": "种植失败，聚灵草种子不足"}
        self._run(seed_qty=0)
        self.assertEqual(self.plains.count("购买灵植#1#1#6"), 1)

    def test_auto_seed_qty_per_plot_remaining(self):
        # 逐块模式 plant_lands=3：第 1 块就缺种子 → 买本轮剩余待种 3 块
        self.replies = {"查探灵植园": self.SPY_EMPTY, "我的灵植园": self.PAGE_IDLE,
                        "种植#1#": "种植失败，聚灵草种子不足"}
        self._run(seed_qty=0, plant_lands=3)
        self.assertEqual(self.plains.count("购买灵植#1#1#3"), 1)

    def test_auto_seed_qty_zero_not_swallowed_by_default(self):
        # 回归：seed_qty=0 不能被 `or 6` 吞掉；helper 直接验证
        st = {"idle": 4}
        self.assertEqual(scheduler._garden_seed_buy_qty(0, st, "", 0, 0), 4)
        self.assertEqual(
            scheduler._garden_seed_buy_qty(0, st, "需要9（当前2)", 0, 0), 7)
        self.assertEqual(scheduler._garden_seed_buy_qty(5, st, "", 0, 0), 5)
        # 逐块：第 2 块失败（planted=2）→ 剩余 3-2+1=2
        self.assertEqual(scheduler._garden_seed_buy_qty(0, st, "", 3, 2), 2)


class _FakeClock:
    """替换 scheduler.datetime：固定当前时刻，并可在面板查询时推进时间。"""

    def __init__(self, t):
        self.t = t
        self.advance = None

    def now(self, tz=None):
        return self.t


class TestZhengbaRoutine(unittest.TestCase):
    """争霸交战（用户 2026-11-28）：单数点窗口内每 5 分钟把 a/q/w/e 四个技能各发一遍。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="zhengba_exec_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, query_replies=(), burst_blob="阵营积分+6666666"):
        task = next(t for t in self.cfg.tasks if t["name"] == "zhengba_a")
        queries = []
        self.bursts = []
        replies = iter(query_replies)

        def fake_query_reply(cfg, win, scale, text, accept, timeout=30,
                             changed=True, attempts=2, **kw):
            queries.append(text)
            try:
                blob = next(replies)
            except StopIteration:
                return ""
            return blob if accept(blob) else ""

        def fake_burst(cfg, win, scale, commands, gap=0.8):
            self.bursts.append(list(commands))
            return [{"command": c, "ok": True, "verified": True} for c in commands]

        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_query_reply", side_effect=fake_query_reply), \
             mock.patch.object(scheduler, "_pre_sky_block", return_value=""), \
             mock.patch.object(scheduler, "_burst_send", side_effect=fake_burst), \
             mock.patch.object(scheduler, "_collect_burst_replies",
                               return_value=burst_blob), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True)
        return out, queries

    def test_all_cooling_still_fires_all_four(self):
        # 2026-11-28：不再按面板 cd 挑技能——每 5 分钟一轮，四个技能照发
        out, queries = self._run([zhengba_board(delta_a=120, delta_q=180, delta_w=240, delta_e=300)])
        self.assertEqual(out["status"], "sent")
        self.assertEqual([f["skill"] for f in out["fired"]], ["a", "q", "w", "e"])
        self.assertEqual(queries, ["争霸技能"])
        self.assertEqual(self.bursts, [["争霸#a", "争霸#q", "争霸#w", "争霸#e"]])

    def test_five_minute_gate_skips_requery(self):
        self._run([zhengba_board()])
        # 第二轮还没到 5 分钟：不再查面板（省钱省时间），直接跳过
        out, queries = self._run()
        self.assertEqual(out["status"], "skipped")
        self.assertIn("本轮已发", out["why"])
        self.assertEqual(queries, [])

    def test_next_round_after_interval_fires_again(self):
        self._run([zhengba_board()])
        nxt = self.state.data.get("zhengba_next")
        self.assertIsNotNone(nxt)
        # 下一轮的时间点就压在「上一轮 + interval_sec(300)」上
        self.assertAlmostEqual(nxt - time.time(), 300, delta=5)
        self.state.data["zhengba_next"] = time.time() - 1   # 模拟 5 分钟过去
        out, _ = self._run([zhengba_board()])
        self.assertEqual(out["status"], "sent")
        self.assertEqual(len(out["fired"]), 4)

    def test_ready_fires_only_ready_skills(self):
        board = zhengba_board(delta_a=-60, delta_q=120, delta_w=240, delta_e=300)
        out, queries = self._run([board])
        self.assertEqual(out["status"], "sent")
        # 面板里只有 a 就绪，但节奏是「四个一起发」：全部照发
        self.assertEqual([f["skill"] for f in out["fired"]], ["a", "q", "w", "e"])
        self.assertEqual(queries, ["争霸技能"])
        self.assertEqual(self.bursts, [["争霸#a", "争霸#q", "争霸#w", "争霸#e"]])

    def _run_at(self, clock, query_replies=(), burst_blob="阵营积分+6666666"):
        """在指定时钟下直接跑 zhengba 分支（绕开 execute_task 的真实时间窗口门禁）。"""
        task = {"name": "zhengba_a", "interval_sec": 300,
                "window": ["13:00-13:50"]}
        queries = []
        self.bursts = []
        replies = iter(query_replies)

        def fake_query_reply(cfg, win, scale, text, accept, timeout=30,
                             changed=True, attempts=2, **kw):
            queries.append(text)
            # 模拟面板查询本身的耗时（最长 20s）
            if clock.advance:
                clock.t = clock.t + clock.advance
                clock.advance = None
            try:
                blob = next(replies)
            except StopIteration:
                return ""
            return blob if accept(blob) else ""

        def fake_burst(cfg, win, scale, commands, gap=0.8):
            self.bursts.append(list(commands))
            return [{"command": c, "ok": True, "verified": True} for c in commands]

        with mock.patch.object(scheduler, "datetime", clock), \
             mock.patch.object(scheduler, "_query_reply", side_effect=fake_query_reply), \
             mock.patch.object(scheduler, "_pre_sky_block", return_value=""), \
             mock.patch.object(scheduler, "_burst_send", side_effect=fake_burst), \
             mock.patch.object(scheduler, "_collect_burst_replies",
                               return_value=burst_blob), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler._run_routine(self.cfg, object(), 2.0, "zhengba",
                                         self.state, task)
        return out, queries

    def test_near_close_does_not_query_or_fire(self):
        # 2026-12-02 用户：:50 之后还被「当前不在进攻阶段」拒。入场只剩 20 秒时
        # 面板查询+连发必然拖过 :50，直接不查不发。
        clock = _FakeClock(datetime(2026, 12, 2, 13, 49, 40))
        out, queries = self._run_at(clock, [zhengba_board()])
        self.assertEqual(out["status"], "skipped")
        self.assertIn("临近", out["why"])
        self.assertEqual(queries, [])
        self.assertEqual(self.bursts, [])

    def test_panel_query_crossing_close_stops_before_firing(self):
        # 入场还剩 35 秒（够入场），但面板查询耗掉 27 秒后只剩 8 秒 → 不连发。
        clock = _FakeClock(datetime(2026, 12, 2, 13, 49, 25))
        clock.advance = timedelta(seconds=27)
        out, queries = self._run_at(clock, [zhengba_board()])
        self.assertEqual(queries, ["争霸技能"])
        self.assertEqual(self.bursts, [])
        self.assertEqual(out["status"], "skipped")
        self.assertIn("查完面板", out["why"])

    def test_outside_window_never_queries(self):
        # 双数点（13:55）不在窗口：连「争霸技能」都不查
        clock = _FakeClock(datetime(2026, 12, 2, 13, 55, 0))
        out, queries = self._run_at(clock, [zhengba_board()])
        self.assertEqual(out["status"], "skipped")
        self.assertIn("不在争霸进攻窗口", out["why"])
        self.assertEqual(queries, [])

    def test_past_window_reply_stops_round(self):
        # 游戏回「当前不在进攻阶段」→ 记 past_window 并停止本轮回执处理
        clock = _FakeClock(datetime(2026, 12, 2, 13, 44, 0))
        out, _ = self._run_at(clock, [zhengba_board()],
                              burst_blob="❌ 当前不在进攻阶段，静待开战！")
        self.assertEqual(out["status"], "skipped")
        self.assertIn("静待开战", out["why"])

    def test_panel_says_unsupported_halts_without_firing(self):
        # 面板自己写着未应援：先熔断，别白发四条
        board = zhengba_board(delta_a=-60) + "你尚未应援归属任意阵营,无法发起进攻!"
        out, _ = self._run([board])
        self.assertEqual(out["status"], "halted")
        self.assertEqual(self.bursts, [])
        self.assertEqual(self.state.data.get("zhengba_halt"),
                         datetime.now().strftime("%Y-%m-%d"))

    def test_cast_writes_shared_pool(self):
        # 2026-11-25：争霸只用自己面板判冷却，不写任何共用池——
        # 既不动 state.json 的 skill_cd（乱斗），也不动 skill_cd_shared.json（秘境/世界boss）
        board = zhengba_board(delta_a=-60, delta_q=-30, delta_w=120, delta_e=240)
        self._run([board])
        self.assertNotIn("skill_cd", self.state.data)
        self.assertEqual(scheduler._shared_skill_pool(self.cfg), {})

    def test_unreadable_skips(self):
        out, queries = self._run([""])
        self.assertEqual(out["status"], "skipped")
        self.assertIn("读不出", out["why"])
        self.assertEqual(queries, ["争霸技能"])

    def test_unsupported_reply_halts_day(self):
        board = zhengba_board(delta_a=-60, delta_q=120, delta_w=240, delta_e=300)
        out, _ = self._run([board], burst_blob="你尚未应援归属任意阵营,无法发起进攻!")
        self.assertEqual(out["status"], "halted")
        self.assertIn("未应援", out["why"])
        self.assertEqual(self.state.data.get("zhengba_halt"), datetime.now().strftime("%Y-%m-%d"))
        out2, queries2 = self._run([zhengba_board(delta_a=-60)])
        self.assertEqual(out2["status"], "skipped")
        self.assertIn("未应援", out2["why"])
        self.assertEqual(queries2, [])

    def test_watch_only_when_not_in_fire_on(self):
        """用户 2026-11-28：非主号只发「争霸技能」看冷却，不发 争霸#x。"""
        self.cfg.zhengba = dict(self.cfg.zhengba or {}, fire_on=[])
        out, queries = self._run([zhengba_board()])
        self.assertEqual(out["status"], "skipped")
        self.assertIn("只查冷却", out["why"])
        self.assertEqual(queries, ["争霸技能"])      # 面板照查
        self.assertEqual(self.bursts, [])             # 一条技能都不发
        self.assertEqual(out["ready"], ["a", "q", "w", "e"])

    def test_fire_on_hostname_allows_main_account(self):
        self.cfg.zhengba = dict(self.cfg.zhengba or {}, fire_on=["mac"])
        with mock.patch.object(scheduler.ledgerdb, "instance_name", return_value="mac"):
            out, _ = self._run([zhengba_board()])
        self.assertEqual(out["status"], "sent")
        self.assertEqual(len(out["fired"]), 4)

    def test_fire_on_nickname_allows_main_account(self):
        self.cfg.zhengba = dict(self.cfg.zhengba or {}, fire_on=["龙霸天"])
        with mock.patch.object(scheduler, "counter_instance", return_value="龙霸天"):
            out, _ = self._run([zhengba_board()])
        self.assertEqual(out["status"], "sent")

    def test_fire_on_other_machine_is_watch_only(self):
        self.cfg.zhengba = dict(self.cfg.zhengba or {}, fire_on=["mac"])
        with mock.patch.object(scheduler.ledgerdb, "instance_name",
                               return_value="DESKTOP-5DT5Q4O"), \
             mock.patch.object(scheduler, "counter_instance", return_value="好运气"):
            out, _ = self._run([zhengba_board()])
        self.assertEqual(out["status"], "skipped")
        self.assertIn("只查冷却", out["why"])
        self.assertEqual(self.bursts, [])

    def test_fire_on_unset_keeps_firing(self):
        # 没配 fire_on（老配置/测试 YAML）→ 保持老行为，四个技能照发
        self.cfg.zhengba = dict(self.cfg.zhengba or {})
        self.cfg.zhengba.pop("fire_on", None)
        out, _ = self._run([zhengba_board()])
        self.assertEqual(out["status"], "sent")
        self.assertEqual(len(out["fired"]), 4)

    def test_no_config_defaults_to_a(self):
        self.cfg.zhengba = {}
        board = zhengba_board(delta_a=-60, delta_q=-30, delta_w=-30, delta_e=-30)
        out, queries = self._run([board])
        self.assertEqual([f["skill"] for f in out["fired"]], ["a"])

    def test_burst_reply_filter_drops_other_players(self):
        # 2026-11-22：_sky_blocks 只按 @ 切块，别人的秘境战斗回复也进候选。
        # 争霸必须按内容过滤，否则 reply 记错、真实「未应援」还可能被 want 条数挤掉。
        blocks = [
            "@蓝可乐 秘境战斗胜利 遭遇守关凶物 发送秘境#a",
            "@sky 争霸奋勇出击 阵营积分+10",
            "@sky 你本轮尚未应援归属任意阵营,无法发起进攻!",
        ]
        with mock.patch.object(scheduler, "_capture_lines", return_value=[]), \
             mock.patch.object(scheduler, "_sky_blocks", return_value=blocks):
            blob = scheduler._collect_burst_replies(
                None, None, "", want=2, settle=0, timeout=0,
                accept=scheduler._is_zhengba_reply)
        self.assertIn("未应援", blob)
        self.assertNotIn("守关凶物", blob)
        self.assertNotIn("蓝可乐", blob)


class TestOwnedBurstReplies(unittest.TestCase):
    """连发回执只收本机账号的块，再叠加任务专属关键词过滤。"""

    class _L:
        def __init__(self, text, x=0, w=10):
            self.text, self.x, self.w = text, x, w

    def test_worldboss_drops_other_players_and_unrelated_panels(self):
        cfg = mock.Mock()
        cfg.raw = {"mission": {"reply_mentions": ["@龙霸天"]}}
        lines = [
            self._L("@落琛"), self._L("任务灵材已采齐，发送【提交任务】"),
            self._L("@丙戌黄钟"), self._L("已拥有称号[12]，发送佩戴#称号名称"),
            self._L("@龙霸天x"), self._L(BOSS_HIT_BLOB),
        ]
        with mock.patch.object(scheduler, "_capture_lines", return_value=lines):
            blob = scheduler._collect_burst_replies(
                cfg, None, "", want=1, settle=0, timeout=0,
                accept=scheduler._is_worldboss_attack_reply)
        self.assertIn("boss累计伤害", blob)
        self.assertNotIn("落琛", blob)
        self.assertNotIn("称号", blob)

    def test_ocr_unknown_anchor_keeps_legacy_acceptance(self):
        cfg = mock.Mock()
        cfg.raw = {"mission": {"reply_mentions": ["@龙霸天"]}}
        lines = [self._L("@8"), self._L(BOSS_HIT_BLOB)]
        with mock.patch.object(scheduler, "_capture_lines", return_value=lines):
            blob = scheduler._collect_burst_replies(
                cfg, None, "", want=1, settle=0, timeout=0,
                accept=scheduler._is_worldboss_attack_reply)
        self.assertIn("boss累计伤害", blob)

    def test_mention_digit_suffix_accepts_base_role_name(self):
        # 2026-12-19 飞龙在天2：微信号昵称 @飞龙在天2，游戏回复只 @角色名 @飞龙在天。
        self.assertTrue(scheduler._anchor_owned("@飞龙在天", ("@飞龙在天2",)))
        self.assertTrue(scheduler._anchor_owned("@飞龙在天x", ("@飞龙在天2",)))
        # 反方向：配置 @飞龙在天，另一个群回复 @飞龙在天2 也是本机
        self.assertTrue(scheduler._anchor_owned("@飞龙在天2", ("@飞龙在天",)))
        # 带中文后缀的他人昵称仍要拒绝
        self.assertFalse(scheduler._anchor_owned("@飞龙在天徒弟", ("@飞龙在天2",)))
        self.assertFalse(scheduler._anchor_owned("@飞龙在天徒弟", ("@飞龙在天",)))


class TestPaiweiRoutine(unittest.TestCase):
    """排位挑战（2026-12-16 用户规则）：目标 = 我的名次 - 20 直接挑战，
    不再按战力筛；每场最多 4 次出手 a→q→w→e；阵亡先喝「药水」再接着砍；
    定榜/读不出名次时不动；每天最多 5 人。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="paiwei_exec_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, query_replies=(), pre_state=None, screen_panel=""):
        task = next(t for t in self.cfg.tasks if t["name"] == "paiwei_challenge")
        if pre_state:
            self.state.data.update(pre_state)
            self.state.save()
        queries = []
        replies = iter(query_replies)

        def fake_query_reply(cfg, win, scale, text, accept, timeout=30,
                             changed=True, attempts=2, **kw):
            queries.append(text)
            try:
                return next(replies)
            except StopIteration:
                return ""

        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_query_reply", side_effect=fake_query_reply), \
             mock.patch.object(scheduler, "_visible_paiwei_panel", return_value=screen_panel), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True)
        return out, queries

    def test_skips_when_settled(self):
        out, queries = self._run([ROLE_BLOB, PAIWEI_SETTLED_BLOB])
        self.assertEqual(out["status"], "skipped")
        self.assertIn("定榜", out["why"])
        self.assertEqual(queries, ["角色", "排位"])

    def test_defers_when_no_panel_and_reply_slow(self):
        # 屏上没有面板、机器人也不回：只发一次查询，本轮绝不盲打
        out, queries = self._run([ROLE_BLOB])
        self.assertEqual(out["status"], "sent")
        self.assertIn("等下一轮", out["why"])
        self.assertEqual(queries, ["角色", "排位"])
        self.assertTrue(self.state.data.get("paiwei_board_ask"))

    def test_uses_visible_panel_without_query(self):
        # 机器人「排位」回执太慢（60/150 秒都等不到）：屏上已有面板就直接用，不发查询
        out, queries = self._run([ROLE_BLOB, "你击败了【张三丰】，排名上升至第167名"],
                                 screen_panel=PAIWEI_CHALLENGE_BLOB)
        self.assertEqual(queries, ["角色", "排位#167#a"])
        self.assertEqual(out["results"][0]["verdict"], "win")

    def test_challenges_stronger_target_directly(self):
        # 2026-12-16 用户：名次-20 直接挑战，战力再高也照打
        blob = ("@sky当前名次:第187名可挑战对象(共2人)"
                "#167【张三丰】战力990000#168【李四】战力1000000")
        out, queries = self._run([ROLE_BLOB, blob,
                                  "你击败了【张三丰】，排名上升至第167名"])
        self.assertEqual(queries, ["角色", "排位", "排位#167#a"])
        self.assertEqual(out["results"][0]["verdict"], "win")

    def test_challenges_target_without_power(self):
        out, queries = self._run([ROLE_BLOB, "当前名次:第187名可挑战#167【张三丰】#168【李四】",
                                  "你击败了【张三丰】"])
        self.assertEqual(queries[2], "排位#167#a")

    def test_falls_back_to_top_rank_when_minus20_missing(self):
        # 名次-20 不在可选列表里（榜尾不足 20 人）→ 退可选列表里名次最靠前的
        blob = ("@sky当前名次:第230名可挑战对象(共2人)"
                "#225【强者甲】战力480000#220【强者乙】战力555555")
        out, queries = self._run([ROLE_BLOB, blob,
                                  "你击败了【强者乙】，排名上升至第220名"])
        self.assertEqual(queries, ["角色", "排位", "排位#220#a"])
        self.assertEqual(out["results"][0]["verdict"], "win")

    def test_challenges_rank_minus_20(self):
        out, queries = self._run([ROLE_BLOB, PAIWEI_CHALLENGE_BLOB,
                                  "你击败了【张三丰】，排名上升至第167名"])
        self.assertEqual(queries, ["角色", "排位", "排位#167#a"])
        self.assertEqual(out["results"][0]["verdict"], "win")
        self.assertEqual(self.state.data["paiwei_today"]["people"], 1)

    def test_self_rank_means_win_and_retargets(self):
        # 回「❌ 不能挑战自己」= 上一轮打成功：记名次、清零退档，按新名次-20 继续
        out, queries = self._run([ROLE_BLOB, PAIWEI_CHALLENGE_BLOB, PAIWEI_SELF_BLOB, ""])
        self.assertEqual(queries[:3], ["角色", "排位", "排位#167#a"])
        self.assertIn("排位#147#q", queries)          # 167 - 20 = 147，第二刀打新目标
        self.assertEqual(self.state.data["paiwei_rank"]["rank"], 167)
        self.assertEqual(self.state.data["paiwei_offset"], 0)

    def test_lose_steps_back_one_rank(self):
        # 打不过就退一档：167 输 → 下一轮打 168；赢了 offset 清零回到最前一档
        self._run([ROLE_BLOB, PAIWEI_CHALLENGE_BLOB, PAIWEI_BATTLE_LOSE_BLOB])
        self.assertEqual(self.state.data.get("paiwei_offset"), 1)
        out, queries = self._run([ROLE_BLOB, PAIWEI_CHALLENGE_BLOB,
                                  "你击败了【李四】，排名上升至第168名"])
        self.assertEqual(queries[2], "排位#168#a")
        self.assertEqual(self.state.data.get("paiwei_offset"), 0)

    def test_lose_stops_at_once(self):
        # 真实回执：💖你已阵亡，气血已自动回满 → 输了立刻收手，不喝药水不补刀
        out, queries = self._run([ROLE_BLOB, PAIWEI_CHALLENGE_BLOB, PAIWEI_BATTLE_LOSE_BLOB])
        self.assertEqual(queries, ["角色", "排位", "排位#167#a"])
        result = out["results"][0]
        self.assertEqual(result["verdict"], "lose")
        self.assertEqual(result["blows"], 1)

    def test_four_blows_cycle_skills(self):
        # 「可以发四个技能」：a → q → w → e，四个打完未分胜负就收本轮
        replies = [ROLE_BLOB, PAIWEI_CHALLENGE_BLOB] + ["双方难分胜负"] * 4
        out, queries = self._run(replies)
        self.assertEqual(queries, ["角色", "排位", "排位#167#a", "排位#167#q",
                                   "排位#167#w", "排位#167#e"])
        self.assertEqual(out["results"][0]["verdict"], "undecided")
        self.assertEqual(out["results"][0]["blows"], 4)

    def test_daily_people_cap(self):
        today = time.strftime("%Y-%m-%d")
        out, queries = self._run(
            [ROLE_BLOB, PAIWEI_CHALLENGE_BLOB],
            pre_state={"paiwei_today": {"date": today, "people": 5}},
        )
        self.assertEqual(out["status"], "skipped")
        self.assertIn("上限", out["why"])
        self.assertEqual(queries, ["角色", "排位"])

    def test_role_without_power_fails(self):
        out, queries = self._run(["等级：105 金币：123", PAIWEI_CHALLENGE_BLOB])
        self.assertEqual(out["status"], "failed")
        self.assertIn("战力", out["why"])

    def test_role_timeout_uses_same_day_power_cache(self):
        # 2026-12-15：游戏机器人回复延迟可达 130s，查角色常常超时读不出。
        # 有当天战力缓存时应复用缓存继续排位，而不是整轮放弃。
        today = time.strftime("%Y-%m-%d")
        out, queries = self._run(
            ["", PAIWEI_CHALLENGE_BLOB, "你击败了【张三丰】，排名上升至第167名"],
            pre_state={"paiwei_power": {"date": today, "power": 445497}},
        )
        self.assertEqual(queries[:3], ["角色", "排位", "排位#167#a"])
        self.assertEqual(out["results"][0]["verdict"], "win")

    def test_role_timeout_ignores_stale_power_cache(self):
        # 缓存是隔天的不可复用（战力/名次会变），无当天缓存仍判失败。
        out, queries = self._run(
            ["", PAIWEI_CHALLENGE_BLOB],
            pre_state={"paiwei_power": {"date": "2000-01-01", "power": 445497}},
        )
        self.assertEqual(out["status"], "failed")
        self.assertIn("战力", out["why"])

    def test_ledger_logs_board_and_blows(self):
        import json as _json

        self._run([
            ROLE_BLOB, PAIWEI_CHALLENGE_BLOB,
            "你击败了【张三丰】，排名上升至第167名",
        ])
        path = os.path.join(self.cfg.state_dir, "paiwei.jsonl")
        with open(path, encoding="utf-8") as fh:
            rows = [_json.loads(l) for l in fh if l.strip()]
        self.assertEqual([r["event"] for r in rows], ["board", "blow"])
        self.assertEqual(rows[0]["my_power"], 445497)
        self.assertEqual(rows[0]["rank"], 187)
        self.assertEqual(rows[1]["target_rank"], 167)
        self.assertEqual(rows[1]["verdict"], "win")


class TestLedger(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ledger_test_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_record_ledger_appends(self):
        scheduler.record_ledger(self.cfg, "heishi", event="scan", offers=[{"id": "1", "item": "混沌魂"}])
        scheduler.record_ledger(self.cfg, "heishi", event="scan", offers=[])
        path = os.path.join(self.cfg.state_dir, "heishi.jsonl")
        with open(path, encoding="utf-8") as fh:
            rows = [json.loads(l) for l in fh if l.strip()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["event"], "scan")
        self.assertEqual(rows[0]["offers"][0]["item"], "混沌魂")

    def test_reply_branch_logs_to_ledger(self):
        import json as _json

        yaml_with_scan = YAML + "  - {name: heishi_scan, command: 黑市, interval_sec: 3600, " \
            "record_reply: true, reply_wait_sec: 0, parse_reply: heishi, log_to: heishi}\n"
        cfg_path = os.path.join(self.dir, "cfg2.yaml")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            fh.write(yaml_with_scan)
        cfg = Config.load(cfg_path)
        state = safety.State(cfg)
        task = next(t for t in cfg.tasks if t["name"] == "heishi_scan")

        class FakeLine:
            def __init__(self, text, x=0.1, w=100):
                self.text, self.x, self.w = text, x, w

        def fake_recognize(img):
            return [FakeLine("@sky"), FakeLine(HEISHI_BLOB)]

        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "x", "title_text": "x"}), \
             mock.patch.object(capture, "capture", return_value=object()), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler.act, "type_into_composer",
                               return_value={"verified": "ocr"}), \
             mock.patch.object(scheduler.act, "confirm_sent", return_value={"ok": True}), \
             mock.patch("wxmacro.scheduler.ocr.recognize", side_effect=fake_recognize), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"), \
             mock.patch("wxmacro.scheduler.time.sleep"):
            out = scheduler.execute_task(cfg, state, task, True)
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["reply"]["parsed"][0]["item"], "混沌魂")
        path = os.path.join(cfg.state_dir, "heishi.jsonl")
        self.assertTrue(os.path.exists(path))
        with open(path, encoding="utf-8") as fh:
            row = _json.loads(fh.readline())
        self.assertEqual(row["event"], "reply")
        self.assertEqual(row["parsed"][0]["price_wan"], 322)

    def test_valid_parsed_reply_confirms_despite_composer_ocr_miss(self):
        yaml_with_scan = YAML + "  - {name: wealth_confirmed, command: 财富, interval_sec: 3600, " \
            "record_reply: true, reply_wait_sec: 0, parse_reply: wealth}\n"
        cfg_path = os.path.join(self.dir, "cfg-wealth.yaml")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            fh.write(yaml_with_scan)
        cfg = Config.load(cfg_path)
        state = safety.State(cfg)
        task = next(t for t in cfg.tasks if t["name"] == "wealth_confirmed")

        class FakeLine:
            def __init__(self, text, x=0.1, w=100):
                self.text, self.x, self.w = text, x, w

        lines = [FakeLine("财富"), FakeLine("======我的财富====== 金币:16,006,803 钻石:139 轮回石:0/1")]
        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "x", "title_text": "x"}), \
             mock.patch.object(capture, "capture", return_value=object()), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler.act, "type_into_composer",
                               return_value={"verified": "ocr"}), \
             mock.patch.object(scheduler.act, "confirm_sent", return_value={"ok": False}), \
             mock.patch.object(scheduler.ocr, "recognize", return_value=lines), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"), \
             mock.patch("wxmacro.scheduler.time.sleep"):
            out = scheduler.execute_task(cfg, state, task, True)
        self.assertEqual(out["status"], "sent")
        self.assertFalse(out["confirm"]["ok"])
        self.assertEqual(out["reply"]["parsed"]["金币"], 16006803)


class TestQueryReplyNoChange(unittest.TestCase):
    """重复查询回复与上一条完全相同时：changed=False 直接读最后一块，changed=True 超时空串。"""

    class _L:
        def __init__(self, text, x=0, w=10):
            self.text, self.x, self.w = text, x, w

    SKY = [_L("@sky"), _L("等级：105"), _L("金币：297425013")]

    def _run(self, changed, timeout=2):
        cfg = type("C", (), {"region": staticmethod(lambda name: (0, 0, 1.0, 1.0))})()
        with mock.patch.object(scheduler.capture, "capture", return_value=object()), \
             mock.patch.object(scheduler.capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch("wxmacro.scheduler.safety.verify_target", return_value={}), \
             mock.patch.object(scheduler.ocr, "recognize", return_value=self.SKY), \
             mock.patch.object(scheduler.act, "type_into_composer"), \
             mock.patch.object(scheduler.act, "confirm_sent"), \
             mock.patch("wxmacro.scheduler.time.sleep"):
            return scheduler._query_reply(
                cfg, None, None, "角色", accept=lambda b: "等级" in b, timeout=timeout, changed=changed)

    def test_changed_false_reads_identical_block(self):
        self.assertIn("等级:105", self._run(False))

    def test_changed_true_times_out_on_identical(self):
        self.assertEqual(self._run(True), "")

    def test_stop_event_aborts_query_immediately(self):
        # 页面点「停止定时循环」后，查询等待立即中断返回空串，不再等超时
        import threading

        ev = threading.Event()
        ev.set()
        token = scheduler._stop_ctx.set(ev)
        try:
            self.assertEqual(self._run(False), "")
        finally:
            scheduler._stop_ctx.reset(token)

    def test_stop_event_not_set_query_runs_normally(self):
        self.assertIn("等级:105", self._run(False))

    def test_last_sky_block_accepts_ocr_misread_anchor(self):
        # 实测 OCR 会把回复头「@sky」读成「@8」：锚点只认 @ 开头短行
        lines = [self._L("黑神话 星辰"), self._L("@8"), self._L("等级：105")]
        self.assertIn("等级:105", scheduler._last_sky_block(lines))


class TestQueryReplyScansAllNewBlocks(unittest.TestCase):
    """2026-11-25 摘星连查失败：目标回复被后续 @ 播报挤成非最后一块。

    群里所有消息都以 @龙霸天 开头（含打怪/BOSS 伤害播报），旧逻辑只取最后
    一块 → accept 永远不匹配 → 判「属性查询无回复」。新逻辑扫描所有新增块。
    """

    class _L:
        def __init__(self, text, x=0, w=10):
            self.text, self.x, self.w = text, x, w

    def _run(self, pre_lines, post_lines, accept, changed=True, timeout=2):
        cfg = type("C", (), {"region": staticmethod(lambda name: (0, 0, 1.0, 1.0))})()
        sequence = iter([pre_lines, post_lines])
        with mock.patch.object(scheduler.capture, "capture", return_value=object()), \
             mock.patch.object(scheduler.capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch("wxmacro.scheduler.safety.verify_target", return_value={}), \
             mock.patch.object(scheduler.ocr, "recognize", side_effect=lambda img: next(sequence, post_lines)), \
             mock.patch.object(scheduler.act, "type_into_composer"), \
             mock.patch.object(scheduler.act, "confirm_sent"), \
             mock.patch("wxmacro.scheduler.time.sleep"):
            return scheduler._query_reply(
                cfg, None, None, "属性", accept=accept, timeout=timeout, changed=changed)

    def test_target_block_not_last_still_matched(self):
        # 发送前只有一条旧播报；发送后属性面板出现，但后面又刷了两条伤害播报
        pre = [self._L("@龙霸天"), self._L("x【神威斩】造成311250点伤害!")]
        post = [
            self._L("@龙霸天"), self._L("【龙霸天】属性"),
            self._L("生命：157770/157770"), self._L("钻石：6,292"), self._L("闪避：40895"),
            self._L("@龙霸天"), self._L("x【天帝之怒】造成289100点伤害!"),
            self._L("@龙霸天"), self._L("x【神恩浩荡】造成120000点伤害!"),
        ]
        out = self._run(pre, post, accept=lambda b: "钻石" in b and "闪避" in b)
        self.assertIn("钻石:6,292", out)
        self.assertIn("闪避:40895", out)

    def test_old_blocks_not_mistaken_for_new_reply(self):
        # 属性面板在发送前就存在（上一轮留下的），changed=True 不该把它当成新回复
        pre = [self._L("@龙霸天"), self._L("【龙霸天】属性"),
               self._L("钻石：6,292"), self._L("闪避：40895")]
        post = pre + [self._L("@龙霸天"), self._L("x【神威斩】造成311250点伤害!")]
        out = self._run(pre, post, accept=lambda b: "钻石" in b and "闪避" in b, timeout=1)
        self.assertEqual(out, "")


class TestQueryReplyOwnership(unittest.TestCase):
    """明确 @ 其他玩家的块既不能吃下，也不能重置当前群的沉默计时。"""

    class _L:
        def __init__(self, text, x=0, w=10):
            self.text, self.x, self.w = text, x, w

    def _run(self, anchor):
        cfg = type("C", (), {"region": staticmethod(lambda name: (0, 0, 1.0, 1.0))})()
        cfg.raw = {"mission": {"reply_mentions": ["@龙霸天"]}}
        post = [self._L(anchor), self._L("等级：105"), self._L("钻石：100")]
        sequence = iter([[], post])
        with mock.patch.object(scheduler.capture, "capture", return_value=object()), \
             mock.patch.object(scheduler.capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch("wxmacro.scheduler.safety.verify_target", return_value={}), \
             mock.patch.object(scheduler.ocr, "recognize",
                               side_effect=lambda img: next(sequence, post)), \
             mock.patch.object(scheduler.act, "type_into_composer"), \
             mock.patch.object(scheduler.act, "confirm_sent"), \
             mock.patch.object(scheduler, "_note_group_reply") as noted, \
             mock.patch.object(scheduler, "_note_group_silent", return_value=False), \
             mock.patch("wxmacro.scheduler.time.sleep"):
            out = scheduler._query_reply(
                cfg, None, None, "角色", accept=lambda b: "等级" in b,
                timeout=0.1, attempts=1)
        return out, noted

    def test_other_player_does_not_reset_group_silence(self):
        out, noted = self._run("@好运气")
        self.assertEqual(out, "")
        noted.assert_not_called()

    def test_own_reply_resets_group_silence(self):
        out, noted = self._run("@龙霸天")
        self.assertIn("等级:105", out)
        noted.assert_called_once()


class TestGuardChat(unittest.TestCase):
    """routine 中途用户切走会话：每次发送前重验标题，防指令发错群。"""

    def test_passes_when_title_ok(self):
        cfg = mock.Mock()
        win = mock.Mock()
        with mock.patch.object(capture, "capture", return_value=object()), \
             mock.patch.object(capture, "crop_ratio", return_value=object()), \
             mock.patch("wxmacro.scheduler.safety.verify_target", return_value={}):
            scheduler._guard_chat(cfg, win)

    def test_raises_acterror_on_wrong_chat(self):
        from wxmacro import act

        with mock.patch.object(capture, "capture", return_value=object()), \
             mock.patch.object(capture, "crop_ratio", return_value=object()), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        side_effect=safety.GuardError("切群了")):
            with self.assertRaises(act.ActError):
                scheduler._guard_chat(mock.Mock(), mock.Mock())

    def test_query_reply_guard_blocks_wrong_chat(self):
        from wxmacro import act

        cfg = type("C", (), {"region": staticmethod(lambda name: (0, 0, 1.0, 1.0))})()
        with mock.patch.object(scheduler.capture, "capture", return_value=object()), \
             mock.patch.object(scheduler.capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler.ocr, "recognize", return_value=[]), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        side_effect=safety.GuardError("标题不是目标群")):
            with self.assertRaises(act.ActError):
                scheduler._query_reply(cfg, None, None, "装备", accept=lambda b: True)


class TestAutoSwitchChat(unittest.TestCase):
    """2026-11-23：不在目标群时自动切到默认群，切完必须重新校验通过。"""

    def setUp(self):
        scheduler._SWITCH_BACKOFF.update(target="", until=0.0)
        scheduler._SWITCH_DEAD.clear()
        self._patchers = [
            mock.patch.object(capture, "capture", return_value=object()),
            mock.patch.object(capture, "title_crops", return_value=[object()]),
            mock.patch("wxmacro.scheduler.record"),
            mock.patch("wxmacro.scheduler.snapshot", return_value=None),
        ]
        for p in self._patchers:
            p.start()

    def tearDown(self):
        for p in self._patchers:
            p.stop()
        mock.patch.stopall()

    def test_switch_then_verify_passes(self):
        calls = []

        def fake_switch(cfg, win, name):
            calls.append(name)

        with mock.patch("wxmacro.scheduler.safety.auto_switch_enabled", return_value=True), \
             mock.patch("wxmacro.scheduler.safety.default_target", return_value="部落4~15本2群"), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        side_effect=[safety.GuardError("当前不是目标群"),
                                     {"title_text": "部落4~15本2群(47)"}]), \
             mock.patch("wxmacro.scheduler.act.switch_chat", side_effect=fake_switch):
            info, _img = scheduler._ensure_chat(mock.Mock(), mock.Mock(), "boss_a")
        self.assertEqual(calls, ["部落4~15本2群"])
        self.assertEqual(info["title_text"], "部落4~15本2群(47)")

    def test_switch_disabled_keeps_refusal(self):
        with mock.patch("wxmacro.scheduler.safety.auto_switch_enabled", return_value=False), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        side_effect=safety.GuardError("当前不是目标群")), \
             mock.patch("wxmacro.scheduler.act.switch_chat") as sw:
            with self.assertRaises(safety.GuardError):
                scheduler._ensure_chat(mock.Mock(), mock.Mock())
        sw.assert_not_called()

    def test_switch_failure_keeps_refusal(self):
        from wxmacro import act

        with mock.patch("wxmacro.scheduler.safety.auto_switch_enabled", return_value=True), \
             mock.patch("wxmacro.scheduler.safety.default_target", return_value="部落4~15本2群"), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        side_effect=safety.GuardError("当前不是目标群")), \
             mock.patch("wxmacro.scheduler.act.switch_chat",
                        side_effect=act.ActError("切群失败：列表里没有")):
            with self.assertRaises(safety.GuardError):
                scheduler._ensure_chat(mock.Mock(), mock.Mock())

    def test_switch_but_still_wrong_raises_guard(self):
        with mock.patch("wxmacro.scheduler.safety.auto_switch_enabled", return_value=True), \
             mock.patch("wxmacro.scheduler.safety.default_target", return_value="部落4~15本2群"), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        side_effect=safety.GuardError("切过去还是错的")), \
             mock.patch("wxmacro.scheduler.act.switch_chat", return_value=True), \
             mock.patch("wxmacro.scheduler.time.sleep"):
            with self.assertRaises(safety.GuardError):
                scheduler._ensure_chat(mock.Mock(), mock.Mock())

    def test_fallback_candidates_use_effective_whitelist(self):
        # 2026-12-19 日志复盘：控制台收窄白名单后，兜底只能切当前生效白名单里的群，
        # 不能再用 config 旧 title_contains（切过去必然校验不过，还会拉满 600 秒退避）
        from wxmacro import act

        calls = []
        state = {"group": "别的群"}

        def fake_switch(cfg, win, name):
            calls.append(name)
            if name == "部落常驻":
                raise act.ActError("列表里没有")
            state["group"] = name

        def fake_verify(cfg, crops, needles=None):
            if state["group"] == "星辰备用群":
                return {"matched": "星辰备用群", "title_text": state["group"]}
            raise safety.GuardError("标题区没命中目标会话")

        with mock.patch("wxmacro.scheduler.safety.auto_switch_enabled", return_value=True), \
             mock.patch("wxmacro.scheduler.safety.default_target", return_value="部落常驻"), \
             mock.patch("wxmacro.scheduler.safety.target_needles",
                        return_value=["星辰备用群", "部落常驻"]), \
             mock.patch("wxmacro.scheduler.safety.verify_target", side_effect=fake_verify), \
             mock.patch("wxmacro.scheduler.act.switch_chat", side_effect=fake_switch):
            info, _img = scheduler._ensure_chat(mock.Mock(), mock.Mock(), "boss_a")
        self.assertEqual(calls, ["部落常驻", "星辰备用群"])
        self.assertEqual(info["matched"], "星辰备用群")

    def test_verify_after_switch_retries_until_title_refreshes(self):
        # 2026-12-19 日志复盘：点击切群成功但标题栏刷新慢，立刻校验仍读到旧群名；
        # 重试后读到新群名应判成功，不记切群失败
        calls = []
        verify_calls = {"n": 0}

        def fake_verify(cfg, crops, needles=None):
            verify_calls["n"] += 1
            if verify_calls["n"] <= 2:   # 初次校验 + 切群后第一次（旧标题）
                raise safety.GuardError("标题区没命中目标会话")
            return {"matched": "部落常驻", "title_text": "部落常驻"}

        with mock.patch("wxmacro.scheduler.safety.auto_switch_enabled", return_value=True), \
             mock.patch("wxmacro.scheduler.safety.default_target", return_value="部落常驻"), \
             mock.patch("wxmacro.scheduler.safety.target_needles", return_value=["部落常驻"]), \
             mock.patch("wxmacro.scheduler.safety.verify_target", side_effect=fake_verify), \
             mock.patch("wxmacro.scheduler.act.switch_chat",
                        side_effect=lambda cfg, win, name: calls.append(name)), \
             mock.patch("wxmacro.scheduler.time.sleep"):
            info, _img = scheduler._ensure_chat(mock.Mock(), mock.Mock(), "boss_a")
        self.assertEqual(calls, ["部落常驻"])
        self.assertEqual(verify_calls["n"], 3)
        self.assertEqual(info["matched"], "部落常驻")


class TestWindowAutoRestore(unittest.TestCase):
    """2026-12-04 主窗口被关掉时自动 Dock 还原；
    2026-12-07 用户要求最小化时先激活/取消最小化，不能干等。"""

    def setUp(self):
        self.cfg = mock.Mock()
        self.cfg.window = {"restore_if_minimized": True}
        scheduler._REOPEN_STATE["at"] = 0.0

    def tearDown(self):
        scheduler._REOPEN_STATE["at"] = 0.0

    def _patches(self, find_window, restore=(True, "ok"), reveal=(True, "已激活微信")):
        return [
            mock.patch.object(capture, "find_window", side_effect=find_window),
            mock.patch.object(capture, "owner_aliases", return_value=["微信"]),
            mock.patch.object(capture, "find_offscreen_twin", return_value=None),
            mock.patch.object(capture, "restore_via_dock", return_value=restore),
            mock.patch.object(capture, "reveal_window", return_value=reveal),
            mock.patch.object(capture, "capture", return_value=object()),
            mock.patch.object(capture, "pixel_scale", return_value=2.0),
            mock.patch.object(scheduler, "record"),
            mock.patch("wxmacro.scheduler.time.sleep"),
        ]

    def test_minimized_window_revealed_without_dock(self):
        win = object()
        ps = self._patches([capture.WindowNotFound("最小化"), win])
        for p in ps:
            p.start()
        try:
            got, img, scale = scheduler.prepare(self.cfg, mock.Mock(), pin=False)
            self.assertIs(got, win)
            capture.reveal_window.assert_called_once()
            capture.restore_via_dock.assert_not_called()
        finally:
            for p in ps:
                p.stop()

    def _always_missing(self):
        def find_window(_cfg):
            raise capture.WindowNotFound("没了")
        return find_window

    def test_restore_throttled_to_once_per_minute(self):
        scheduler._REOPEN_STATE["at"] = time.time()
        ps = self._patches(self._always_missing(), reveal=(False, "没找到微信进程"))
        for p in ps:
            p.start()
        try:
            with self.assertRaises(capture.WindowNotFound):
                scheduler.prepare(self.cfg, mock.Mock(), pin=False)
            capture.restore_via_dock.assert_not_called()
        finally:
            for p in ps:
                p.stop()

    def test_restore_failure_keeps_raising(self):
        ps = self._patches(self._always_missing(), restore=(False, "Dock 没有图标"),
                           reveal=(False, "没找到微信进程"))
        for p in ps:
            p.start()
        try:
            with self.assertRaises(capture.WindowNotFound):
                scheduler.prepare(self.cfg, mock.Mock(), pin=False)
        finally:
            for p in ps:
                p.stop()

    def test_dock_restore_when_reveal_cannot_bring_window_back(self):
        # 窗口藏进托盘（列表里完全没有）：reveal 激活了 App 但窗口仍不在，退回 Dock 还原
        win = object()
        calls = {"n": 0}

        def find_window(_cfg):
            calls["n"] += 1
            if calls["n"] <= 8:
                raise capture.WindowNotFound("没了")
            return win

        ps = self._patches(find_window)
        for p in ps:
            p.start()
        try:
            got, _, _ = scheduler.prepare(self.cfg, mock.Mock(), pin=False)
            self.assertIs(got, win)
            capture.restore_via_dock.assert_called_once()
        finally:
            for p in ps:
                p.stop()


class TestGroupSilentSwitch(unittest.TestCase):
    """2026-12-04 用户：同一群连续 180 秒没有任何合格回复，自动切下一个群。

    所有任务共享同一份计时：任意一条合格回复立即重置；切群成功后重新计时；
    切群不重发原指令；任务锁定群 / auto_switch 关闭 / 单群白名单都不切。
    """

    NAMES = ["部落4~15本①群", "部落4~15本2群", "星辰备用群"]

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="group_silent_")
        path = os.path.join(self.dir, "config.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(path)
        self.cfg.target = {"title_contains": list(self.NAMES), "auto_switch": True,
                           "silent_switch_after_sec": 180,
                           "default": self.NAMES[0]}
        scheduler._GROUP_STATE.update(name=self.NAMES[0], silent_since=time.time(),
                                      last_switch_at=0.0, last_to="")
        self._patchers = [
            mock.patch("wxmacro.scheduler.record"),
            mock.patch.object(capture, "capture", return_value=object()),
            mock.patch.object(capture, "title_crops", return_value=[object()]),
        ]
        for p in self._patchers:
            p.start()

    def tearDown(self):
        for p in self._patchers:
            p.stop()
        mock.patch.stopall()
        scheduler._GROUP_STATE.update(name="", silent_since=0.0,
                                      last_switch_at=0.0, last_to="")
        scheduler._task_group_ctx.set(None)
        shutil.rmtree(self.dir, ignore_errors=True)

    def _age(self, sec):
        """把当前群的沉默起点往前拨 sec 秒。"""
        scheduler._GROUP_STATE["silent_since"] = time.time() - sec

    def _silent(self, what="我的西行路"):
        return scheduler._note_group_silent(self.cfg, mock.Mock(), 2.0, what=what)

    def _switch_mocks(self, calls):
        def fake_switch(cfg, win, name):
            calls.append(name)

        return [
            mock.patch("wxmacro.scheduler.act.switch_chat", side_effect=fake_switch),
            mock.patch("wxmacro.scheduler.safety.verify_target",
                       return_value={"matched": "", "title_text": "x"}),
        ]

    def test_next_group_rotates_and_wraps(self):
        self.assertEqual(scheduler.next_group(self.cfg, self.NAMES[0]), self.NAMES[1])
        self.assertEqual(scheduler.next_group(self.cfg, self.NAMES[2]), self.NAMES[0])
        # 认不出当前群就从第一个开始
        self.assertEqual(scheduler.next_group(self.cfg, "不认识的群"), self.NAMES[0])

    def test_next_group_rotates_in_effective_whitelist(self):
        # 2026-12-19：target_override 收窄后静默切群也只在生效白名单里轮换
        with mock.patch("wxmacro.scheduler.safety.target_needles",
                        return_value=["星辰备用群", "部落常驻"]):
            self.assertEqual(scheduler.next_group(self.cfg, "星辰备用群"), "部落常驻")
            self.assertEqual(scheduler.next_group(self.cfg, "部落常驻"), "星辰备用群")

    def test_silent_sec_reads_config_with_default(self):
        self.assertEqual(scheduler.group_silent_sec(self.cfg), 180)
        self.cfg.target.pop("silent_switch_after_sec")
        self.assertEqual(scheduler.group_silent_sec(self.cfg), 180)   # 默认值兜底
        self.cfg.target["silent_switch_after_sec"] = "不是数字"
        self.assertEqual(scheduler.group_silent_sec(self.cfg), 180)
        self.cfg.target["silent_switch_after_sec"] = -5
        self.assertEqual(scheduler.group_silent_sec(self.cfg), 1)

    def test_no_switch_before_180_seconds(self):
        calls = []
        ps = self._switch_mocks(calls)
        for p in ps:
            p.start()
        try:
            self._age(179)
            self.assertFalse(self._silent())
            self.assertEqual(calls, [])
            self.assertEqual(scheduler._GROUP_STATE["name"], self.NAMES[0])
        finally:
            for p in ps:
                p.stop()

    def test_switch_at_180_seconds_and_restart_timer(self):
        calls = []
        ps = self._switch_mocks(calls)
        for p in ps:
            p.start()
        try:
            self._age(180)
            self.assertTrue(self._silent())
            self.assertEqual(calls, [self.NAMES[1]])
            self.assertEqual(scheduler._GROUP_STATE["name"], self.NAMES[1])
            # 切换成功后重新计时，不会立刻再切
            self.assertLess(time.time() - scheduler._GROUP_STATE["silent_since"], 5)
        finally:
            for p in ps:
                p.stop()

    def test_any_reply_resets_timer(self):
        self._age(179)
        scheduler._note_group_reply(self.cfg)
        self.assertLess(time.time() - scheduler._GROUP_STATE["silent_since"], 5)
        # 重置后再满 180 秒才允许切换
        self._age(179)
        calls = []
        ps = self._switch_mocks(calls)
        for p in ps:
            p.start()
        try:
            self.assertFalse(self._silent())
            self.assertEqual(calls, [])
        finally:
            for p in ps:
                p.stop()

    def test_group_change_restarts_timer(self):
        # 用户手动切到别的群：旧群的沉默时长不能算到新群头上
        self._age(170)
        with mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": self.NAMES[1], "title_text": "x"}):
            scheduler._ensure_chat(self.cfg, mock.Mock())
        self.assertEqual(scheduler._GROUP_STATE["name"], self.NAMES[1])
        self.assertLess(time.time() - scheduler._GROUP_STATE["silent_since"], 5)

    def test_restart_first_seen_does_not_switch(self):
        # 重启后 silent_since=0：首次识别当前群只开始计时，不立即切群
        scheduler._GROUP_STATE.update(name="", silent_since=0.0)
        calls = []
        ps = self._switch_mocks(calls)
        for p in ps:
            p.start()
        try:
            self.assertFalse(self._silent())
            self.assertEqual(calls, [])
            self.assertGreater(scheduler._GROUP_STATE["silent_since"], 0)
        finally:
            for p in ps:
                p.stop()

    def test_new_group_switches_again_after_180_seconds(self):
        calls = []
        ps = self._switch_mocks(calls)
        for p in ps:
            p.start()
        try:
            self._age(180)
            self._silent()
            self._age(60)
            self.assertFalse(self._silent())          # 新群还没满 180 秒
            self._age(180)
            self.assertTrue(self._silent())
            self.assertEqual(calls, [self.NAMES[1], self.NAMES[2]])
        finally:
            for p in ps:
                p.stop()

    def test_task_pinned_group_never_switched(self):
        # 乱斗必须留在百级群：任务锁了群就不许换（换走也会被下次校验拽回）
        scheduler._task_group_ctx.set({"name": "luandou", "group": "百级群"})
        calls = []
        ps = self._switch_mocks(calls)
        for p in ps:
            p.start()
        try:
            self._age(600)
            self.assertFalse(self._silent())
            self.assertEqual(calls, [])
        finally:
            for p in ps:
                p.stop()

    def test_auto_switch_off_never_switches(self):
        self.cfg.target["auto_switch"] = False
        calls = []
        ps = self._switch_mocks(calls)
        for p in ps:
            p.start()
        try:
            self._age(600)
            self.assertFalse(self._silent())
            self.assertEqual(calls, [])
        finally:
            for p in ps:
                p.stop()

    def test_single_group_never_switches(self):
        self.cfg.target["title_contains"] = [self.NAMES[0]]
        calls = []
        ps = self._switch_mocks(calls)
        for p in ps:
            p.start()
        try:
            self._age(600)
            self.assertFalse(self._silent())
            self.assertEqual(calls, [])
        finally:
            for p in ps:
                p.stop()

    def test_switch_failure_keeps_original_group(self):
        from wxmacro import act

        self._age(180)
        with mock.patch("wxmacro.scheduler.act.switch_chat",
                        side_effect=act.ActError("列表里没有这个群")) as sw:
            self.assertFalse(self._silent())
        self.assertTrue(sw.called)
        # 切失败不抛异常、不改当前群，下一轮满 180 秒仍可再试
        self.assertEqual(scheduler._GROUP_STATE["name"], self.NAMES[0])

    def test_query_reply_miss_switches_without_resend(self):
        """端到端：180 秒无合格回复 → 切下一个群，且不重发那条指令。"""
        calls = []
        sent = []

        def fake_type(cfg, win, scale, text):
            sent.append(text)

        self._age(200)
        with mock.patch.object(capture, "capture", return_value=object()), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": self.NAMES[0], "title_text": "x"}), \
             mock.patch.object(scheduler.ocr, "recognize", return_value=[]), \
             mock.patch.object(scheduler.act, "type_into_composer", side_effect=fake_type), \
             mock.patch.object(scheduler.act, "confirm_sent"), \
             mock.patch("wxmacro.scheduler.act.switch_chat",
                        side_effect=lambda cfg, win, name: calls.append(name)), \
             mock.patch("wxmacro.scheduler.time.sleep"):
            out = scheduler._query_reply(self.cfg, None, 2.0, "我的西行路",
                                         accept=lambda b: True, timeout=0.1, attempts=1)
        self.assertEqual(out, "")
        self.assertEqual(calls, [self.NAMES[1]])
        # 换群后不重发原指令（避免消耗指令在另一个群再打一遍）
        self.assertEqual(sent, ["我的西行路"])


class TestJiuzhouRoutine(unittest.TestCase):
    """九州战场（2026-11-22）：先查「我的九州」判攻/守，回复提示守方要能自动改防守。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="jiuzhou_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML + "\njiuzhou: {mode: auto}\n")
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, replies, mode="auto", chat=""):
        self.cfg.jiuzhou["mode"] = mode
        sent = []
        queue = list(replies)

        def fake_query_reply(cfg, win, scale, text, accept, timeout=30, changed=True, **kw):
            sent.append(text)
            return queue.pop(0) if queue else ""

        def fake_send_plain(cfg, win, scale, text, wait=1.5):
            sent.append(text)
            return {"ok": True}

        with mock.patch.object(scheduler, "_query_reply", side_effect=fake_query_reply), \
                mock.patch.object(scheduler, "_visible_chat_text", return_value=chat), \
                mock.patch.object(scheduler, "_send_plain", side_effect=fake_send_plain), \
                mock.patch.object(scheduler.time, "sleep"):
            out = scheduler._run_jiuzhou(self.cfg, None, None, self.state)
        return out, sent

    def test_random_directive_command_regenerates_in_range(self):
        task = {"command": "九州#1", "jiuzhou_random": True}
        with mock.patch.object(scheduler.random, "randint", side_effect=[1, 9, 5]) as rnd:
            commands = [scheduler.task_command(self.cfg, task, self.state) for _ in range(3)]
        self.assertEqual(commands, ["九州#1", "九州#9", "九州#5"])
        self.assertEqual(rnd.call_args_list, [mock.call(1, 9)] * 3)

    def _execute_random_directive(self, reply="🚶 九州出发\n目的地：【冀州】（5）",
                                  error=None, task=None, fixed=None):
        task = task or {
            "name": "jiuzhou_directive", "command": "九州#1",
            "jiuzhou_random": True, "interval_sec": 180,
            "window": ["20:00-21:00"], "weekdays": [4], "daily_max": 20,
        }
        fixed = fixed or datetime(2026, 12, 18, 20, 0, 0)
        calls = []

        def fake_query(cfg, win, scale, text, accept, timeout=30, changed=True, attempts=2):
            calls.append(text)
            if error is not None:
                raise error
            return reply

        with mock.patch.object(scheduler.random, "randint", return_value=5), \
                mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
                mock.patch("wxmacro.scheduler.safety.verify_target",
                           return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
                mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
                mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
                mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True, now=fixed)
        return out, calls

    def test_random_directive_success_updates_today_target(self):
        self.state.data["jiuzhou"] = {
            "day": "2000-01-01", "mode": "defend", "target": "雍州",
            "halt_day": "2000-01-01", "halt_why": "旧停发标记",
        }
        out, calls = self._execute_random_directive()
        self.assertEqual(out["status"], "sent")
        self.assertEqual(calls, ["九州#5"])
        data = self.state.data["jiuzhou"]
        self.assertEqual(data["day"], "2026-12-18")
        self.assertEqual(data["target"], "冀州")
        self.assertIsNone(data["mode"])
        self.assertIsNone(data["halt_day"])
        self.assertEqual(data["travel_at"], 0)

    def test_random_directive_send_failure_clears_target(self):
        from wxmacro import act
        self.state.data["jiuzhou"] = {"day": "2026-12-18", "target": "雍州"}
        out, calls = self._execute_random_directive(
            error=act.ActError("输入框发送失败"))
        self.assertEqual(out["status"], "failed")
        self.assertEqual(calls, ["九州#5"])
        self.assertIsNone(self.state.data["jiuzhou"]["target"])

    def test_random_directive_locked_rerolls_to_unlocked_state(self):
        from wxmacro import act
        self.state.data["jiuzhou"] = {
            "day": "2026-12-18", "target": "雍州",
            "locked_week": "2026-W51", "locked_states": ["冀州"],
        }
        # 候选 8 州（剔除冀州）中 random=5 → 兖州 → 九州#6
        out, calls = self._execute_random_directive(
            reply="🚶 九州出发\n目的地：【兖州】（6）")
        self.assertEqual(out["status"], "sent")
        self.assertEqual(calls, ["九州#6"])
        self.assertEqual(self.state.data["jiuzhou"]["target"], "兖州")

    def test_parse_jiuzhou_locked_state(self):
        self.assertEqual(
            scheduler.parse_jiuzhou_locked(
                "@龙霸天 ❌ 【冀州】本周已被占领锁死，请前往其他州"),
            "冀州")
        self.assertIsNone(scheduler.parse_jiuzhou_locked(
            "@龙霸天 🚶 九州出发 目的地：【荆州】（8）"))
        self.assertEqual(
            scheduler.parse_jiuzhou_locked("【雍州】本周已被占领锁死，请前往其他州"),
            "雍州")

    def test_locked_states_exclude_from_random_and_reset_weekly(self):
        friday = datetime(2026, 12, 18, 20, 0, 0)
        scheduler._jiuzhou_record_locked(self.state, "冀州", friday)
        self.assertEqual(scheduler._jiuzhou_locked_states(self.state, friday), ["冀州"])
        pool = scheduler._jiuzhou_random_candidates(self.state, friday)
        self.assertNotIn("冀州", pool)
        self.assertEqual(len(pool), 8)
        with mock.patch.object(scheduler.random, "randint", return_value=1) as rnd:
            cmd = scheduler.task_command(
                self.cfg, {"command": "九州#1", "jiuzhou_random": True}, self.state)
        self.assertEqual(cmd, "九州#1")
        self.assertNotIn("冀州", cmd)
        monday = datetime(2026, 12, 21, 20, 0, 0)
        self.assertEqual(scheduler._jiuzhou_locked_states(self.state, monday), [])

    def test_locked_reroll_skips_second_locked_state(self):
        friday = datetime(2026, 12, 18, 20, 0, 0)
        self.state.data["jiuzhou"] = {
            "day": "2026-12-18", "target": "冀州",
            "locked_week": "2026-W51", "locked_states": ["冀州"],
        }
        replies = iter([
            "@龙霸天 ❌ 【雍州】本周已被占领锁死，请前往其他州",
            "@龙霸天 🚶 九州出发\n目的地：【徐州】（2）",
        ])
        with mock.patch.object(scheduler.random, "randint", return_value=1), \
                mock.patch.object(scheduler, "_query_reply",
                                  side_effect=lambda *a, **k: next(replies)):
            target, reply = scheduler._jiuzhou_handle_locked(
                self.cfg, None, None, self.state, "冀州", now=friday)
        self.assertEqual(target, "徐州")
        self.assertIn("徐州", reply)
        data = self.state.data["jiuzhou"]
        self.assertEqual(data["target"], "徐州")
        self.assertEqual(sorted(data["locked_states"]), ["冀州", "雍州"])
        with mock.patch.object(scheduler.random, "randint", return_value=1):
            self.assertEqual(scheduler.task_command(
                self.cfg, {"command": "九州#1", "jiuzhou_random": True}, self.state),
                "九州#2")

    def test_travel_locked_reply_immediately_rerolls_and_retargets(self):
        # 群里说九州#5 → 冀州；赶路收到锁死回执 → 立即改派未锁死州并前往
        chat = "九州#5"
        queue = [
            "你在兖州，杀敌 0，攻城伤害 0",                       # probe 我的九州
            "@龙霸天 ❌ 【冀州】本周已被占领锁死，请前往其他州",  # 前往#冀州 回执
            "@龙霸天 🚶 九州出发\n目的地：【雍州】（1）",         # 立即改派九州#1
            "位置:【雍州】杀敌 0",                               # 轮询抵达
            "攻城伤害 1200",                                     # 九州进攻#a
        ]
        with mock.patch.object(scheduler.random, "randint", return_value=1), \
                mock.patch.object(scheduler, "_query_reply",
                                  side_effect=lambda *a, **k: queue.pop(0)), \
                mock.patch.object(scheduler, "_visible_chat_text", return_value=chat), \
                mock.patch.object(scheduler.time, "sleep"):
            out = scheduler._run_jiuzhou(self.cfg, None, None, self.state)
        self.assertEqual(out["status"], "sent")
        data = self.state.data["jiuzhou"]
        self.assertEqual(data["target"], "雍州")
        self.assertEqual(data["locked_states"], ["冀州"])

    def test_all_locked_skips_random_directive_without_send(self):
        for name in scheduler.JIUZHOU_STATES:
            scheduler._jiuzhou_record_locked(self.state, name)
        task = {
            "name": "jiuzhou_directive", "command": "九州#1",
            "jiuzhou_random": True, "interval_sec": 180,
            "window": ["20:00-21:00"], "weekdays": [4], "daily_max": 20,
        }
        self.assertEqual(scheduler.task_command(self.cfg, task, self.state), "")
        out, calls = self._execute_random_directive(task=task)
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(calls, [])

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

    def test_parse_defend_when_garrisoned(self):
        self.assertEqual(scheduler.parse_jiuzhou_mode("你正在雍州驻守，本宗已占领雍州"), "defend")
        self.assertEqual(scheduler.parse_jiuzhou_mode("本宗请用【九州防守#a】"), "defend")
        self.assertEqual(scheduler.parse_jiuzhou_mode("防守中，气血 88%"), "defend")

    def test_parse_attack_by_default(self):
        self.assertEqual(scheduler.parse_jiuzhou_mode("你在青州，可前往雍州攻城"), "attack")
        # 「本宗尚未占领」不能被「本宗…占」误判成防守
        self.assertEqual(scheduler.parse_jiuzhou_mode("本宗尚未占领雍州"), "attack")
        # 说明文字里的「防守」二字不算强信号
        self.assertEqual(
            scheduler.parse_jiuzhou_mode("进攻外宗，守军清空后再打城防；本宗占州时请改用防守"),
            "attack")
        self.assertEqual(scheduler.parse_jiuzhou_mode(""), "attack")

    def test_first_round_probes_then_reuses_mode(self):
        out, sent = self._run(["你在雍州，杀敌 0，攻城 0，气血 100%", "你发起进攻"])
        self.assertEqual(sent, ["我的九州", "九州进攻#a"])
        self.assertEqual(out["mode"], "attack")
        self.assertEqual(self.state.data["jiuzhou"]["mode"], "attack")
        out, sent = self._run(["攻城伤害 1200"])
        self.assertEqual(sent, ["九州进攻#a"], "当日已判定，第二轮不该再发我的九州")

    def test_probe_detects_defend(self):
        out, sent = self._run(["你正在雍州驻守，本宗已占领雍州", "守军反击"])
        self.assertEqual(sent, ["我的九州", "九州防守#a"])
        self.assertEqual(out["mode"], "defend")

    def test_reply_hint_switches_to_defend(self):
        out, sent = self._run(["你在雍州，未占领", "本宗请用【九州防守】", "守军反击"])
        self.assertEqual(sent, ["我的九州", "九州进攻#a", "九州防守#a"])
        self.assertTrue(out["switched"])
        self.assertEqual(out["mode"], "defend")
        self.assertEqual(self.state.data["jiuzhou"]["mode"], "defend")

    def test_forced_mode_skips_probe(self):
        out, sent = self._run(["进攻中"], mode="attack")
        self.assertEqual(sent, ["九州进攻#a"])
        self.assertEqual(out["mode"], "attack")

    def test_parse_siege_needs_explicit_hint(self):
        # 指令大全 2026-11-22：九州攻城#a 外宗优先扣城防
        self.assertEqual(scheduler.parse_jiuzhou_mode("本宗请用【九州攻城#a】"), "siege")
        self.assertEqual(scheduler.parse_jiuzhou_mode("守军已清空，请用九州攻城"), "siege")
        # 「可前往雍州攻城」只是说明文字，不改判
        self.assertEqual(scheduler.parse_jiuzhou_mode("你在青州，可前往雍州攻城"), "attack")
        self.assertEqual(
            scheduler.parse_jiuzhou_mode("进攻外宗，守军清空后再打城防；本宗占州时请改用防守"),
            "attack")

    def test_forced_siege_mode(self):
        out, sent = self._run(["城防 -1200"], mode="siege")
        self.assertEqual(sent, ["九州攻城#a"])
        self.assertEqual(out["mode"], "siege")

    def test_reply_hint_switches_to_siege(self):
        out, sent = self._run(["你在雍州，未占领", "守军已清空，请用【九州攻城】", "城防 -300"])
        self.assertEqual(sent, ["我的九州", "九州进攻#a", "九州攻城#a"])
        self.assertTrue(out["switched"])
        self.assertEqual(out["mode"], "siege")
        self.assertEqual(self.state.data["jiuzhou"]["mode"], "siege")

    def test_plain_attack_reply_does_not_switch(self):
        out, sent = self._run(["你在雍州，未占领", "你发起进攻，守军 3 人"])
        self.assertEqual(sent, ["我的九州", "九州进攻#a"])
        self.assertNotIn("switched", out)

    def test_ledger_written(self):
        self._run(["你在雍州，未占领", "进攻中"])
        path = os.path.join(self.cfg.state_dir, "jiuzhou.jsonl")
        self.assertTrue(os.path.exists(path))
        rows = []
        with open(path, encoding="utf-8") as fh:
            rows = [json.loads(x) for x in fh]
        self.assertEqual([r["event"] for r in rows], ["probe", "attack"])

    def test_not_open_halts_for_the_day(self):
        # 2026-11-27 实测：周五 20:48 在窗口内发「九州进攻#a」仍回
        # 「❌ 九州进攻仅 周五 20:00~21:00 开放」= 该号本周没参战资格。
        # 改发别的指令也救不了，必须当日停手，否则每 150 秒刷一条无效指令。
        out, sent = self._run(["你在兖州，杀敌 0，攻城伤害 1853848",
                               "❌ 九州进攻仅 周五 20:00~21:00 开放"])
        self.assertEqual(sent, ["我的九州", "九州进攻#a"])
        self.assertEqual(out["status"], "skipped")
        self.assertIn("未开放", out["why"])
        # 下一轮直接跳过：连「我的九州」都不再发
        out2, sent2 = self._run([])
        self.assertEqual(sent2, [])
        self.assertEqual(out2["status"], "skipped")
        self.assertIn("今日九州已停", out2["why"])
        with open(os.path.join(self.cfg.state_dir, "jiuzhou.jsonl"), encoding="utf-8") as fh:
            events = [json.loads(x).get("event") for x in fh]
        self.assertIn("closed", events)

    def test_travel_window_only_20_00_to_20_30(self):
        self.assertFalse(scheduler.jiuzhou_travel_open("19:46"))
        self.assertTrue(scheduler.jiuzhou_travel_open("20:00"))
        self.assertTrue(scheduler.jiuzhou_travel_open("20:30"))
        self.assertFalse(scheduler.jiuzhou_travel_open("20:31"))

    def test_not_entered_travels_then_attacks(self):
        # 2026-12-18 实测：19:45 提前赶路被拒 → 整晚「位置:未入场」；
        # 20:00~20:30 内读到未入场要主动补「前往#目标州」，抵达后再进攻。
        today = time.strftime("%Y-%m-%d")
        self.state.data["jiuzhou"] = {"day": today, "target": "雍州"}
        replies = [
            "@龙霸天 ===个人→九州战场===位置:未入场 杀敌人数:0",
            "@龙霸天 🚶 九州出发\n目的地：【雍州】（1）",
            "@龙霸天 ===个人→九州战场===位置:【雍州】杀敌人数:0",
            "攻城伤害 1200",
        ]
        with mock.patch.object(scheduler, "jiuzhou_travel_open", return_value=True):
            out, sent = self._run(replies, mode="attack")
        self.assertEqual(sent, ["我的九州", "前往#雍州", "我的九州", "九州进攻#a"])
        self.assertEqual(out["status"], "sent")

    def test_not_entered_after_travel_window_skips_attack(self):
        today = time.strftime("%Y-%m-%d")
        self.state.data["jiuzhou"] = {"day": today, "target": "雍州"}
        with mock.patch.object(scheduler, "jiuzhou_travel_open", return_value=False):
            out, sent = self._run(
                ["@龙霸天 ===个人→九州战场===位置:未入场 杀敌人数:0"], mode="attack")
        self.assertEqual(sent, ["我的九州"])
        self.assertEqual(out["status"], "skipped")
        self.assertIn("未入场", out["why"])

    # ---- 群里指路（用户 2026-12-04：群里说去哪就去哪，如「九州#5」）----

    def test_parse_jiuzhou_target_maps_number_to_state(self):
        self.assertEqual(scheduler.parse_jiuzhou_target("大家九州#5 集合"), "冀州")
        self.assertEqual(scheduler.parse_jiuzhou_target("九州#1"), "雍州")
        self.assertEqual(scheduler.parse_jiuzhou_target("九州#9"), "扬州")
        # 越界序号不算（九州共 9 州）
        self.assertIsNone(scheduler.parse_jiuzhou_target("九州#10"))
        self.assertIsNone(scheduler.parse_jiuzhou_target("九州#0"))
        # 州名形式
        self.assertEqual(scheduler.parse_jiuzhou_target("打冀州"), "冀州")
        self.assertEqual(scheduler.parse_jiuzhou_target("去雍州"), "雍州")
        self.assertEqual(scheduler.parse_jiuzhou_target("目标#兖州"), "兖州")

    def test_parse_jiuzhou_target_ignores_game_broadcast(self):
        # 全服榜单里的「5冀州」没有 # 前缀也没动词，不能当成指令
        self.assertIsNone(scheduler.parse_jiuzhou_target(
            "全服九州战场 1雍州 2徐州 5冀州 6兖州"))
        # 状态面板「赶往【兖州】」不含动词前缀
        self.assertIsNone(scheduler.parse_jiuzhou_target("位置:赶往【兖州】"))
        # 说明文字「可前往雍州攻城」——前往不在动词前缀里，不误判
        self.assertIsNone(scheduler.parse_jiuzhou_target("你在青州，可前往雍州攻城"))
        self.assertIsNone(scheduler.parse_jiuzhou_target(""))

    def test_parse_jiuzhou_target_latest_wins(self):
        # 可视区旧→新，后发的「九州#5」覆盖先发的「九州#2」
        self.assertEqual(scheduler.parse_jiuzhou_target("九州#2 九州#5"), "冀州")

    def test_parse_jiuzhou_location(self):
        self.assertEqual(
            scheduler.parse_jiuzhou_location("位置:赶往【兖州】(预计到达)"),
            ("兖州", True))
        self.assertEqual(
            scheduler.parse_jiuzhou_location("你在冀州，杀敌 0"), ("冀州", False))
        self.assertEqual(
            scheduler.parse_jiuzhou_location("位置:【雍州】"), ("雍州", False))
        self.assertEqual(scheduler.parse_jiuzhou_location(""), (None, False))

    def test_visible_chat_text_joins_ocr_lines(self):
        # ocr.recognize 返回的是 Line 列表，_visible_chat_text 必须拼成字符串；
        # 旧实现直接返回列表，丢给 ocr.normalize 会在 unicodedata.normalize 崩。
        lines = [scheduler.ocr.Line("九州#5", 0.9, 0, 0, 1, 1),
                 scheduler.ocr.Line("打冀州", 0.9, 0, 0, 1, 1)]
        with mock.patch.object(scheduler.ocr, "recognize", return_value=lines), \
                mock.patch.object(scheduler.capture, "capture", return_value="img"), \
                mock.patch.object(scheduler.capture, "crop_ratio", return_value="crop"):
            text = scheduler._visible_chat_text(self.cfg, None)
        self.assertIsInstance(text, str)
        # 两条指令拼在一起，最新一条（打冀州）覆盖九州#5
        self.assertEqual(scheduler.parse_jiuzhou_target(text), "冀州")

    def test_accept_rejects_mijing_and_other_player(self):
        # 攻击回执只认真正的九州回复，不收秘境播报/他人榜单（否则重伤检测失效）
        acc = scheduler._jiuzhou_accept(self.cfg, probe=False)
        self.assertTrue(acc("@龙霸天你对【兖州】使出伏魔掌,攻城伤害493499"))
        self.assertTrue(acc("@龙霸天 你已重伤，请前往其他州复活"))
        self.assertTrue(acc("九州进攻仅周五20:00~21:00开放"))
        # 秘境赶路播报也 @ 本机，但无九州强信号 → 拒收
        self.assertFalse(acc("@龙霸天秘境移动中万妖古域 预计到达21:00"))
        # 他人的全服榜单（@ 别人）→ 拒收
        self.assertFalse(acc("@日月亘 全服九州战场 1雍州 5冀州"))

    def test_directive_travels_to_target_then_attacks(self):
        # 群里说「九州#5」→ 冀州；当前在兖州 → 应先「前往#冀州」再进攻
        seen = []

        def fake_travel(cfg, win, scale, state, data, target, why=""):
            seen.append("前往#" + target)
            return True

        with mock.patch.object(scheduler, "_jiuzhou_travel_to", side_effect=fake_travel):
            out, sent = self._run(["你在兖州，杀敌 0", "攻城伤害 493499"], chat="九州#5")
        self.assertEqual(seen, ["前往#冀州"])
        # 探位置 → 赶路 → 进攻
        self.assertEqual(sent, ["我的九州", "九州进攻#a"])
        self.assertEqual(self.state.data["jiuzhou"]["target"], "冀州")
        self.assertEqual(out["status"], "sent")

    def test_travel_in_progress_skips_attack(self):
        # 正在赶往目标州（还没到）→ 这轮不发进攻，返回 traveling 等下一轮
        out, sent = self._run(["位置:赶往【冀州】(预计20:03到达)"], chat="九州#5")
        self.assertEqual(out["status"], "traveling")
        self.assertNotIn("九州进攻#a", sent)

    def test_no_directive_keeps_old_behavior(self):
        # 没指令时不赶路：只探 + 进攻
        out, sent = self._run(["你在兖州，杀敌 0", "攻城伤害 1200"], chat="")
        self.assertEqual(sent, ["我的九州", "九州进攻#a"])
        self.assertNotIn("前往", " ".join(sent))

    def test_down_reply_triggers_revive_travel(self):
        # 进攻回执重伤，且群里没指令 → 用默认雍州赶路复活
        seen = []

        def fake_travel(cfg, win, scale, state, data, target, why=""):
            seen.append("前往#" + target)
            return True

        with mock.patch.object(scheduler, "_jiuzhou_travel_to", side_effect=fake_travel):
            out, sent = self._run(
                ["你在兖州，杀敌 0", "@龙霸天 你已重伤，请前往其他州复活"], chat="")
        self.assertEqual(out["status"], "revived")
        self.assertEqual(seen, ["前往#雍州"])
        self.assertIn("九州进攻#a", sent)

    def test_directive_persists_after_chat_scrolls(self):
        # 第一轮读到指令存 target；第二轮指令滚出可视区（chat=""）仍沿用目标，
        # 且已在目标州就不再赶路、直接打
        with mock.patch.object(scheduler, "_jiuzhou_travel_to", return_value=True):
            self._run(["你在兖州，杀敌 0", "攻城伤害 1"], chat="九州#5")
        self.assertEqual(self.state.data["jiuzhou"]["target"], "冀州")
        with mock.patch.object(scheduler, "_jiuzhou_travel_to", return_value=True):
            out, sent = self._run(["你在冀州，杀敌 0", "攻城伤害 2"], chat="")
        self.assertNotIn("前往#冀州", sent)
        self.assertIn("九州进攻#a", sent)


class TestLuandouRoutine(unittest.TestCase):
    """乱斗（2026-11-22）：19:00 开打，冷却好的技能连发，散场立即停机。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="luandou_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML + "\nluandou: {skills: [a, q, w, e]}\n")
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, burst_blob="你击中对手"):
        sent = []

        def fake_burst(cfg, win, scale, commands, gap=0.8):
            sent.extend(commands)
            return [{"command": c, "ok": True, "verified": True} for c in commands]

        with mock.patch.object(scheduler, "_pre_sky_block", return_value=""), \
             mock.patch.object(scheduler, "_burst_send", side_effect=fake_burst), \
             mock.patch.object(scheduler, "_collect_burst_replies",
                               return_value=burst_blob):
            out = scheduler._run_luandou(self.cfg, None, None, self.state)
        return out, sent

    def test_fires_ready_skills_in_order(self):
        out, sent = self._run()
        self.assertEqual(sent, ["乱斗#a", "乱斗#q", "乱斗#w", "乱斗#e"])
        self.assertEqual(out["status"], "sent")
        self.assertEqual([f["skill"] for f in out["fired"]], ["a", "q", "w", "e"])
        self.assertEqual(self.state.data["luandou"]["rounds"], 1)

    def test_cast_marks_shared_pool_and_next_round_skips(self):
        # 发过的 q/w/e 写进共用池（300 秒），a 无 CD 不写；下一轮只剩 a
        self._run()
        pool = self.state.data["skill_cd"]
        self.assertNotIn("a", pool)
        for key in ("q", "w", "e"):
            self.assertGreater(pool[key], time.time() + 200)
        out2, sent2 = self._run()
        self.assertEqual(sent2, ["乱斗#a"])
        self.assertEqual(out2["status"], "sent")

    def test_pool_cooling_skips_without_sending(self):
        # 有冷却的技能都在共用池里 → 一条都不发，等冷却好了再来（a 无 CD 除外）
        self.cfg.luandou["skills"] = ["q", "w", "e"]
        self.state.data["skill_cd"] = {k: time.time() + 120 for k in "qwe"}
        out, sent = self._run()
        self.assertEqual(sent, [])
        self.assertEqual(out["status"], "skipped")
        self.assertIn("共用冷却", out["why"])

    def test_free_skill_a_never_blocked(self):
        # a（神威斩）无 CD：池子里写着也照发
        self.state.data["skill_cd"] = {k: time.time() + 120 for k in "aqwe"}
        out, sent = self._run()
        self.assertEqual(sent, ["乱斗#a"])

    def test_probe_round_stops_without_spamming_when_no_brawl(self):
        # 2026-12-07 好运气实测：乱斗没开时不再连发 4 条，先单条探路
        out, sent = self._run(burst_blob="❌ 当前没有进行中的乱斗")
        self.assertEqual(sent, ["乱斗#a"])
        self.assertEqual(out["status"], "skipped")
        self.assertIn("尚未开始", out["why"])
        self.assertFalse(self.state.data["luandou"].get("halt"))
        out2, sent2 = self._run(burst_blob="❌ 当前没有进行中的乱斗")
        self.assertEqual(sent2, ["乱斗#a"])

    def test_probe_halts_after_grace_when_still_no_brawl(self):
        # 超过 5 分钟仍然没有乱斗：判定散场/未参加，当天停机
        self.state.data["luandou"] = {"day": time.strftime("%Y-%m-%d"),
                                      "probe_at": time.time() - 400}
        out, sent = self._run(burst_blob="❌ 当前没有进行中的乱斗")
        self.assertEqual(sent, ["乱斗#a"])
        self.assertEqual(out["status"], "halted")
        self.assertIn("没有进行中的乱斗", self.state.data["luandou"]["halt"])

    def test_probe_passed_then_full_burst(self):
        _, sent = self._run()
        self.assertTrue(self.state.data["luandou"].get("probe_passed"))
        self.assertEqual(sent, ["乱斗#a", "乱斗#q", "乱斗#w", "乱斗#e"])

    def test_pool_cooling_only_blocks_cooling_skill(self):
        self.state.data["skill_cd"] = {"q": time.time() + 120}
        out, sent = self._run()
        self.assertEqual(sent, ["乱斗#a", "乱斗#w", "乱斗#e"])
        self.assertEqual(out["cooling"], ["q"])

    def test_halt_on_no_match(self):
        # 超过开场宽限期仍报没有乱斗 → 当天停机，不再空刷
        self.state.data["luandou"] = {"day": time.strftime("%Y-%m-%d"),
                                      "probe_at": time.time() - 400}
        out, sent = self._run("当前没有进行中的乱斗")
        self.assertEqual(out["status"], "halted")
        self.assertTrue(self.state.data["luandou"]["halt"])
        out2, sent2 = self._run()
        self.assertEqual(sent2, [], "当天已停机，再跑不该发指令")
        self.assertEqual(out2["status"], "skipped")

    def test_halt_on_not_signed(self):
        out, _ = self._run("你未报名本群乱斗，请先报名#乱斗")
        self.assertEqual(out["status"], "halted")
        self.assertIn("未报名", out["why"])

    def test_halt_writes_task_halt(self):
        # 散场停机必须同时写 task_halt，让 due() 当天不再派发 luandou_a，
        # 否则散场后仍在窗口内，下一轮仍 due，_ensure_chat 会把它切回百级群，
        # 把刚切回默认群的操作冲掉（用户 2026-12-10 乱斗打完不切回默认群）。
        self.state.data["luandou"] = {"day": time.strftime("%Y-%m-%d"),
                                      "probe_at": time.time() - 400}
        out, _ = self._run("当前没有进行中的乱斗")
        self.assertEqual(out["status"], "halted")
        self.assertEqual(self.state.data.get("task_halt", {}).get("luandou_a"),
                         time.strftime("%Y-%m-%d"))

    def test_custom_skills(self):
        self.cfg.luandou["skills"] = ["a", "e"]
        out, sent = self._run()
        self.assertEqual(sent, ["乱斗#a", "乱斗#e"])
        self.assertEqual([f["skill"] for f in out["fired"]], ["a", "e"])


class TestXiezuRoutine(unittest.TestCase):
    """域外邪族（2026-12-16 用户：四个技能都能发）：一轮连发 邪族#a/q/w/e。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="xiezu_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML + "\n")
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)
        self.task = {"name": "xiezu_a",
                     "halt_on": ["邪族已结束", "已消灭", "已阵亡", "被击败"]}

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, blobs=None):
        """blobs: 依次返回的回复文本（探路 + 补发），不足时复用最后一个。"""
        blobs = list(blobs or ["你对域外邪族造成 7386134 点伤害"])
        sent = []

        def fake_burst(cfg, win, scale, commands, gap=0.8):
            sent.extend(commands)
            return [{"command": c, "ok": True, "verified": True} for c in commands]

        def fake_collect(cfg, win, pre, want=4, **kw):
            return blobs.pop(0) if len(blobs) > 1 else blobs[0]

        with mock.patch.object(scheduler, "_pre_sky_block", return_value=""), \
             mock.patch.object(scheduler, "_burst_send", side_effect=fake_burst), \
             mock.patch.object(scheduler, "_collect_burst_replies",
                               side_effect=fake_collect):
            out = scheduler._run_xiezu(self.cfg, None, None, self.state, self.task)
        return out, sent

    def test_first_round_probe_then_all_four_skills(self):
        out, sent = self._run()
        self.assertEqual(sent, ["邪族#a", "邪族#q", "邪族#w", "邪族#e"])
        self.assertEqual(out["status"], "sent")
        self.assertEqual([f["skill"] for f in out["fired"]], ["a", "q", "w", "e"])
        self.assertTrue(self.state.data["xiezu"]["probe_passed"])

    def test_later_rounds_burst_four_at_once(self):
        self._run()
        out, sent = self._run()
        self.assertEqual(sent, ["邪族#a", "邪族#q", "邪族#w", "邪族#e"])
        self.assertEqual(self.state.data["xiezu"]["rounds"], 2)

    def test_probe_halt_sends_only_one_command(self):
        # 当天首轮探路就读到「已结束」：只发过 a，不再补 q/w/e
        out, sent = self._run(["邪族已结束，感谢参与"])
        self.assertEqual(sent, ["邪族#a"])
        self.assertEqual(out["status"], "halted")
        self.assertIn("邪族已结束", out["why"])

    def test_halt_writes_task_halt_and_skips_rest_of_day(self):
        self._run(["你对域外邪族造成 7386134 点伤害",
                   "『域外邪族』已消灭，本场结束"])
        self.assertEqual(
            self.state.data.get("task_halt", {}).get("xiezu_a"),
            time.strftime("%Y-%m-%d"))
        out2, sent2 = self._run()
        self.assertEqual(sent2, [], "当天已停机，再跑不该发指令")
        self.assertEqual(out2["status"], "skipped")


class TestWanlingRoutine(unittest.TestCase):
    """万灵驯骑 / 墟域探索（2026-12-08）：开启→逐次墟域搜寻，旗子不足/战斗/超时各分支。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="wanling_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        # per_round 调小让测试跑得快；search_cap 给足防呆余量
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML + "\nwanling: {per_round: 2, search_cap: 4, "
                            "max_rounds_per_day: 1}\n")
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, open_reply="消耗1万灵旗，开启墟域探索", search_replies=None, task=None):
        sent = []
        replies = list(search_replies or [])

        def fake_query(cfg, win, scale, text, accept, timeout=30, changed=True, attempts=2):
            sent.append(text)
            if text == "万灵驯骑":
                return open_reply
            if text == "墟域搜寻":
                return replies.pop(0) if replies else ""
            return ""

        with mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
             mock.patch.object(scheduler, "_stopped", return_value=False):
            out = scheduler._run_routine(self.cfg, None, 1.0, "wanling",
                                         state=self.state, task=task or {})
        return out, sent

    def test_open_then_full_round(self):
        # 开启成功 → 本 tick 只搜寻一次（搜寻半小时冷却）；下一 tick 再搜，满 per_round 本轮完成
        out, sent = self._run(search_replies=["发现灵兽踪迹", "获得喜好物，本次探索剩余0次"])
        self.assertEqual(sent, ["万灵驯骑", "墟域搜寻"])
        self.assertEqual(out["status"], "sent")
        self.assertEqual(out["searched"], 1)
        self.assertEqual(self.state.data["wanling"]["rounds"], 1)
        self.assertTrue(self.state.data["wanling"]["active"])
        out2, sent2 = self._run(search_replies=["获得喜好物，本次探索剩余0次"])
        self.assertEqual(sent2, ["墟域搜寻"])
        self.assertEqual(out2["status"], "done")
        self.assertFalse(self.state.data["wanling"]["active"])

    def test_flag_insufficient_halts(self):
        out, sent = self._run(open_reply="万灵旗不足，无法开启探索")
        self.assertEqual(sent, ["万灵驯骑"])
        self.assertEqual(out["status"], "halted")
        self.assertIn("万灵旗不足", self.state.data["wanling"]["halt"])

    def test_max_rounds_per_day(self):
        self.state.data["wanling"] = {"day": time.strftime("%Y-%m-%d"), "rounds": 1,
                                      "active": False, "searched": 0, "halt": None}
        out, sent = self._run()
        self.assertEqual(sent, [])
        self.assertEqual(out["status"], "skipped")
        self.assertIn("达上限", out["why"])

    def test_already_active_resumes_without_reopen(self):
        # 已有进行中的轮次（重启/手动开过）→ 不再发万灵驯骑，直接接着搜寻
        self.state.data["wanling"] = {"day": time.strftime("%Y-%m-%d"), "rounds": 1,
                                      "active": True, "opened_at": time.time(),
                                      "searched": 0, "halt": None}
        out, sent = self._run(search_replies=["发现神骑异象"])
        self.assertNotIn("万灵驯骑", sent)
        self.assertEqual(sent, ["墟域搜寻"])
        self.assertEqual(out["status"], "sent")
        out2, sent2 = self._run(search_replies=["获得灵兽，剩余0次"])
        self.assertEqual(sent2, ["墟域搜寻"])
        self.assertEqual(out2["status"], "done")

    def test_battle_uses_tame_skills(self):
        # 2026-12-13：战斗不再暂停，按配置顺序发驯骑技能。
        out, sent = self._run2({
            "万灵驯骑": ["开启墟域探索"],
            "墟域搜寻": ["遭遇灵兽袭击，气血100/100，战斗中"],
            "驯骑#a": ["获得喜好物"],
        })
        self.assertEqual(out["status"], "sent")
        self.assertIn("驯骑#a", sent)
        self.assertEqual(sent.count("墟域搜寻"), 1)

    def test_unread_replies_pause(self):
        # 连续读不出回执 → 暂停防盲发
        out, sent = self._run(search_replies=["", ""])
        self.assertEqual(out["status"], "retry")
        self.assertIn("读不出", out["why"])

    def test_round_end_reply_stops_round(self):
        out, sent = self._run(search_replies=["本轮探索次数已用完"])
        self.assertEqual(out["status"], "done")
        self.assertFalse(self.state.data["wanling"]["active"])
        self.assertEqual(sent.count("墟域搜寻"), 1)

    # ---- 搜寻冷却（2026-12-08 真实回执：半小时一次）----
    def test_cd_left_parser(self):
        f = scheduler._wanling_cd_seconds
        self.assertEqual(f("墟域搜寻冷却中，剩余13分36秒"), 816)
        self.assertEqual(f("墟域搜寻冷却中，剩余 45秒"), 45)
        self.assertEqual(f("墟域搜寻冷却中，剩余13分"), 780)
        self.assertIsNone(f("墟域搜寻冷却中"))
        self.assertIsNone(f(""))

    def test_search_cd_reply_not_counted_and_reschedules(self):
        # 冷却回执不算一次搜寻、不走交互，按剩余 13分36秒 +10s 缓冲重排，到点重试。
        before = time.time()
        out, sent = self._run(
            search_replies=["@龙霸天\n❌墟域搜寻冷却中，剩余13分36秒，墟域搜寻半小时一次"],
            task={"name": "wanling"})
        self.assertEqual(out["status"], "skipped")
        self.assertIn("冷却", out["why"])
        self.assertEqual(out["searched"], 0)
        self.assertEqual(self.state.data["wanling"]["searched"], 0)
        self.assertTrue(self.state.data["wanling"]["active"])
        self.assertEqual(sent, ["万灵驯骑", "墟域搜寻"])   # 只发一次搜寻，不连发
        nfa = self.state.data["tasks"].get("wanling", {}).get("next_fire_at")
        self.assertIsNotNone(nfa)
        self.assertAlmostEqual(nfa - before, 13 * 60 + 36 + 10, delta=5)
        task = {"name": "wanling", "interval_sec": 1800}
        due, why = self.state.due(task, self.cfg, now=before)
        self.assertFalse(due)
        self.assertIn("冷却重试中", why)
        due, _ = self.state.due(task, self.cfg, now=nfa + 1)
        self.assertTrue(due)

    def test_search_cd_unknown_seconds_polls_soon(self):
        before = time.time()
        out, _ = self._run(search_replies=["❌墟域搜寻冷却中"], task={"name": "wanling"})
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(self.state.data["wanling"]["searched"], 0)
        nfa = self.state.data["tasks"].get("wanling", {}).get("next_fire_at")
        self.assertAlmostEqual(nfa - before, 60, delta=5)

    def test_search_success_sets_cd_override(self):
        # 成功搜寻一次后按 search_cd_sec=1800 +10s 重排下一次，不再当轮连发。
        before = time.time()
        out, sent = self._run(search_replies=["发现灵兽踪迹"], task={"name": "wanling"})
        self.assertEqual(out["status"], "sent")
        self.assertEqual(sent.count("墟域搜寻"), 1)
        nfa = self.state.data["tasks"].get("wanling", {}).get("next_fire_at")
        self.assertIsNotNone(nfa)
        self.assertAlmostEqual(nfa - before, 1800 + 10, delta=5)

    def test_next_fire_override_consumed_on_entry(self):
        # 到点放行后 routine 进函数即消费覆盖（retry 分支不写新覆盖，键应被清掉）。
        self.state.data.setdefault("tasks", {}).setdefault("wanling", {})["next_fire_at"] = time.time() - 1
        out, _ = self._run(search_replies=[""], task={"name": "wanling"})
        self.assertEqual(out["status"], "retry")
        self.assertNotIn("next_fire_at", self.state.data["tasks"].get("wanling", {}))

    # ---- 实测交互分支（2026-12-08 真实回执）----
    def _run2(self, script):
        """script: {指令: [回执,...]}，按顺序弹出；没配的指令返回 ''。"""
        sent = []
        pool = {k: list(v) for k, v in script.items()}

        def fake_query(cfg, win, scale, text, accept, timeout=30, changed=True, attempts=2):
            sent.append(text)
            lst = pool.get(text)
            return lst.pop(0) if lst else ""

        with mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
             mock.patch.object(scheduler, "_stopped", return_value=False):
            out = scheduler._run_routine(self.cfg, None, 1.0, "wanling",
                                         state=self.state, task={})
        return out, sent

    def test_bag_count_parser(self):
        self.assertEqual(scheduler._wanling_bag_count("[105] 驯灵符 (3)"), 3)
        self.assertEqual(scheduler._wanling_bag_count("驯灵符x2"), 2)
        self.assertEqual(scheduler._wanling_bag_count("背包中没有名称含「驯灵符」的物品"), 0)
        self.assertIsNone(scheduler._wanling_bag_count("背包已使用 92/210"))

    def test_purchase_reply_gold_parser(self):
        f = scheduler._purchase_reply_gold
        self.assertEqual(f("购买成功获得:驯灵符x1 消耗:每10,000,000"), 10000000)
        self.assertEqual(f("购买成功 初阶驯灵符x1 消耗金币：50万"), 500000)
        self.assertEqual(f("购买成功，扣除金币 1亿"), 100000000)
        self.assertIsNone(f("购买成功 初阶驯灵符x1"))

    def test_trace_picks_random_direction(self):
        trace = "循迹而行 你发现三条可能的追踪路线 请发送：东 / 南 / 西"
        out, sent = self._run2({
            "万灵驯骑": ["消耗1万灵旗，开启墟域探索"],
            "墟域搜寻": [trace, "发现灵兽踪迹"],
            "东": ["发现灵兽踪迹"], "南": ["发现灵兽踪迹"], "西": ["发现灵兽踪迹"],
        })
        self.assertEqual(out["status"], "sent")
        self.assertTrue(any(d in sent for d in ("东", "南", "西")), sent)

    # ---- 线索追踪（2026-12-12 用户报「墟域搜寻后没有追踪神兽或灵兽」）----
    LING_CLUE = ("@龙霸天q墟域搜寻结束!折断的枝桠间残留着一缕灵息,指向不远处的兽影。"
                 "你判断那正是【六牙白象】留下的踪迹。是否追踪?发送【追踪灵兽】继续,"
                 "或【放弃踪迹】线索有效至22:47(随本轮探索,最长12小时)|本轮剩余搜寻:5次")
    SHENQI_CLUE = ("@龙霸天天地异象!你在远古森林深处发现了一道巨大的金色兽痕。"
                   "你隐约察觉到附近可能存在上古神骑【太玄青鸾】!是否追踪?发送【追踪神骑】继续,"
                   "或【放弃踪迹】线索有效至22:47(随本轮探索,最长12小时)|本轮剩余搜寻:7次")

    def test_track_ling_when_prompted(self):
        out, sent = self._run2({
            "万灵驯骑": ["消耗1万灵旗，开启墟域探索"],
            "墟域搜寻": [self.LING_CLUE, "发现灵兽踪迹"],
            "追踪灵兽": ["你追上了【六牙白象】的踪迹"],
        })
        self.assertIn("追踪灵兽", sent)
        self.assertEqual(out["status"], "sent")

    def test_track_shenqi_when_prompted(self):
        out, sent = self._run2({
            "万灵驯骑": ["开启墟域探索"],
            "墟域搜寻": [self.SHENQI_CLUE, "发现神骑异象"],
            "追踪神骑": ["你追上了上古神骑【太玄青鸾】"],
        })
        self.assertIn("追踪神骑", sent)
        self.assertNotIn("追踪灵兽", sent)

    def test_pending_clue_uses_remembered_track_cmd(self):
        # 首轮只读到神骑线索但追踪回执读不出（retry）→ 下轮搜寻被「未完成线索」拒绝，
        # 必须沿用上次的追踪指令继续追，而不是空耗搜寻次数。
        self._run2({
            "万灵驯骑": ["开启墟域探索"],
            "墟域搜寻": [self.SHENQI_CLUE],
            "追踪神骑": [""],
        })
        self.assertEqual(self.state.data["wanling"]["pending_track"], "追踪神骑")
        out, sent = self._run2({
            "墟域搜寻": ["@龙霸天x当前有未完成的驯骑线索,请先完成或【放弃踪迹】",
                        "发现神骑异象"],
            "追踪神骑": ["你追上了上古神骑【太玄青鸾】"],
        })
        self.assertIn("追踪神骑", sent)
        self.assertEqual(out["status"], "sent")
        self.assertIsNone(self.state.data["wanling"]["pending_track"])

    def test_track_cmd_parser(self):
        f = scheduler._wanling_track_cmd
        sec = {}
        self.assertEqual(f(self.LING_CLUE, sec), "追踪灵兽")
        self.assertEqual(f(self.SHENQI_CLUE, sec), "追踪神骑")
        # 读不出回执里的指令时按关键词兜底
        self.assertEqual(f("附近有灵兽踪迹，是否追踪", sec), "追踪灵兽")
        self.assertEqual(f("附近有上古神兽痕迹，是否追踪", sec), "追踪神骑")
        self.assertEqual(f("当前有未完成的驯骑线索", sec, {"pending_track": "追踪灵兽"}),
                         "追踪灵兽")
        self.assertIsNone(f("当前有未完成的驯骑线索", sec))

    def test_feed_pauses_when_feed_cmd_empty(self):
        beast = "【山海龙鲤】对【灵草】很感兴趣！认可度+15 当前认可度：50/100"
        out, sent = self._run2({
            "万灵驯骑": ["开启墟域探索"],
            "墟域搜寻": [beast],
        })
        self.assertEqual(out["status"], "paused")
        self.assertIn("投喂", out["why"])
        self.assertIn("灵草", out["why"])

    def test_tame_uses_talisman_from_bag(self):
        can = "已满足投喂驯服条件，可使用驯灵符签订骑契"
        out, sent = self._run2({
            "万灵驯骑": ["开启墟域探索"],
            "墟域搜寻": [can, "发现灵兽踪迹"],
            "背包 驯灵符": ["[105] 驯灵符 (2)"],
            "使用 驯灵符": ["签订骑契成功，获得坐骑"],
        })
        self.assertIn("背包 驯灵符", sent)
        self.assertIn("使用 驯灵符", sent)
        self.assertEqual(out["status"], "sent")

    def test_tame_pauses_when_no_talisman_and_no_buy_cmd(self):
        can = "已满足投喂驯服条件，可使用驯灵符签订骑契"
        out, sent = self._run2({
            "万灵驯骑": ["开启墟域探索"],
            "墟域搜寻": [can],
            "背包 驯灵符": ["背包中没有名称含「驯灵符」的物品"],
        })
        self.assertEqual(out["status"], "paused")
        self.assertIn("驯灵符", out["why"])

    def test_full_tame_flow_with_configured_cmds(self):
        # 全链路：发现灵兽→投喂凡草到满足→背包没符→买初阶符→驯服成功
        self.cfg.wanling["per_round"] = 1
        self.cfg.wanling["feed_cmd"] = "投喂 凡草"
        self.cfg.wanling["buy_cmd"] = "金币购买#初阶驯灵符"
        out, sent = self._run2({
            "万灵驯骑": ["开启墟域探索"],
            "墟域搜寻": ["【山海龙鲤】对【灵草】很感兴趣！当前认可度：50/100"],
            "投喂 凡草": ["认可度+15 当前认可度：65/100", "已满足投喂驯服条件，可使用驯灵符签订骑契"],
            "背包 驯灵符": ["背包中没有名称含「驯灵符」的物品"],
            "金币购买#初阶驯灵符": ["购买成功 初阶驯灵符x1 消耗金币：50万"],
            "使用 驯灵符": ["签订骑契成功，获得坐骑"],
        })
        self.assertEqual(out["status"], "done")
        self.assertEqual(sent.count("投喂 凡草"), 2)
        self.assertIn("金币购买#初阶驯灵符", sent)
        self.assertIn("使用 驯灵符", sent)
        with open(os.path.join(self.cfg.state_dir, "goldshop.jsonl"), encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual(rows[-1]["gold"], 500000)

    def test_feed_pauses_when_no_grass(self):
        # 背包没草：只发一次投喂就暂停，不空发、不自动买草
        self.cfg.wanling["feed_cmd"] = "投喂 凡草"
        out, sent = self._run2({
            "万灵驯骑": ["开启墟域探索"],
            "墟域搜寻": ["【山海龙鲤】对【灵草】很感兴趣 当前认可度：50/100"],
            "投喂 凡草": ["背包没有凡草"],
        })
        self.assertEqual(out["status"], "paused")
        self.assertIn("草", out["why"])
        self.assertEqual(sent.count("投喂 凡草"), 1)

    def test_trace_actual_clue_format(self):
        clue = ("====🌫️踪迹扑朔==== 灵兽气息时浓时淡，三条兽径各有可能。"
                "你发现三条可能的追踪路线：东：岩缝渗水 南：灵草气息 西：花香兽息。"
                "请发送：东 / 南 / 西")
        out, sent = self._run2({
            "万灵驯骑": ["开启墟域探索"],
            "墟域搜寻": [clue],
            "东": ["发现灵兽踪迹"], "南": ["发现灵兽踪迹"], "西": ["发现灵兽踪迹"],
        })
        self.assertEqual(out["status"], "sent")
        self.assertTrue(any(d in sent for d in ("东", "南", "西")), sent)

    def test_shenqi_four_skills_then_capture_at_20pct(self):
        # 用户 2026-12-13 神骑真实格式：不能看到规则文字就提前用符，
        # 必须 a/q/w/e 打到 20% 以下再查背包、使用初阶驯灵符。
        self.cfg.wanling["per_round"] = 1
        self.cfg.wanling["use_cmd"] = "使用 初阶驯灵符"
        out, sent = self._run2({
            "万灵驯骑": ["开启墟域探索"],
            "墟域搜寻": [self.SHENQI_CLUE],
            "追踪神骑": ["你发现了上古神骑【万钧应龙】！❤️生命：5,000,000/5,000,000 "
                         "请发送【驯骑#a/q/w/e】与神骑战斗。生命降至20%以下后可使用驯灵符捕获"],
            "驯骑#a": ["❤️生命：4,000,000/5,000,000 请发送【驯骑#a/q/w/e】"],
            "驯骑#q": ["❤️生命：3,000,000/5,000,000 请发送【驯骑#a/q/w/e】"],
            "驯骑#w": ["❤️生命：2,000,000/5,000,000 请发送【驯骑#a/q/w/e】"],
            "驯骑#e": ["❤️生命：900,000/5,000,000 生命降至20%以下后可使用驯灵符捕获"],
            "背包 驯灵符": ["[105] 初阶驯灵符 (2)"],
            "使用 初阶驯灵符": ["签订骑契成功，获得坐骑"],
        })
        self.assertEqual(out["status"], "done")
        seq = [x for x in sent if x.startswith("驯骑#")]
        self.assertEqual(seq, ["驯骑#a", "驯骑#q", "驯骑#w", "驯骑#e"])
        self.assertIn("使用 初阶驯灵符", sent)
        self.assertGreater(sent.index("使用 初阶驯灵符"), sent.index("驯骑#e"))

    def test_shenqi_never_feeds_even_with_approval_text(self):
        # 用户 2026-12-13：神骑/神兽不投喂；后续回执不带「神骑」也要记住种类。
        self.cfg.wanling["per_round"] = 1
        self.cfg.wanling["feed_cmd"] = "投喂 {item}"
        out, sent = self._run2({
            "万灵驯骑": ["开启墟域探索"],
            "墟域搜寻": [self.SHENQI_CLUE],
            "追踪神骑": ["发现上古神骑【万钧应龙】 ❤️生命：5,000,000/5,000,000 请发送【驯骑#a/q/w/e】"],
            "驯骑#a": ["认可度：10/100 ❤️生命：4,000,000/5,000,000 请发送【驯骑#a/q/w/e】"],
            "驯骑#q": ["获得坐骑"],
        })
        self.assertEqual(out["status"], "done")
        self.assertIn("驯骑#q", sent)
        self.assertFalse(any(x.startswith("投喂") for x in sent), sent)

    def test_tame_failure_continues_battle_then_feeds_and_retries(self):
        # 灵兽驯服失败进入狂暴：续发技能；途中按喜好物投喂仙草，满足后再用符。
        self.cfg.wanling["per_round"] = 1
        self.cfg.wanling["feed_cmd"] = "投喂 {item}"
        self.cfg.wanling["use_cmd"] = "使用 初阶驯灵符"
        out, sent = self._run2({
            "万灵驯骑": ["开启墟域探索"],
            "墟域搜寻": ["已满足投喂驯服条件，可使用驯灵符签订骑契 ❤️生命：2,000,000/2,000,000"],
            "背包 驯灵符": ["[105] 初阶驯灵符 (3)", "[105] 初阶驯灵符 (2)"],
            "使用 初阶驯灵符": [
                "❌驯服失败！【初阶驯灵符】未能压制灵兽的灵魂抗性。"
                "【山海龙鲤】进入狂暴状态，可继续投喂或战斗。本次成功率：30%",
                "签订骑契成功，获得坐骑",
            ],
            "驯骑#a": ["【山海龙鲤】对【仙草】很感兴趣！认可度+20 当前认可度：45/100"],
            "投喂 仙草": ["当前认可度：65/100 已满足投喂驯服条件（可使用驯灵符）"],
        })
        self.assertEqual(out["status"], "done")
        self.assertEqual(sent, [
            "万灵驯骑", "墟域搜寻", "背包 驯灵符", "使用 初阶驯灵符",
            "驯骑#a", "投喂 仙草", "背包 驯灵符", "使用 初阶驯灵符",
        ])


class TestLetaiRoutine(unittest.TestCase):
    """擂台赛（2026-11-29）：报名 + 进攻（技能 CD 独立）+ 战况查询。"""

    PANEL = ("=====擂台技能=====【神威斩】可用【天帝之怒】可用"
             "【神恩】可用【天道】可用")
    PANEL_CD = ("=====擂台技能=====【神威斩】可用【天帝之怒】cd:20:15:00"
                "【神恩】cd:20:15:00【天道】cd:20:15:00")

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="letai_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML + "\nletai: {skills: [a, q, w, e]}\n")
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)
        self.task = {"name": "letai_a", "interval_sec": 60}

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run_attack(self, panel=None, burst_blob="你击中对手"):
        panel = self.PANEL if panel is None else panel
        sent, queries = [], []

        def fake_query(cfg, win, scale, text, accept, timeout=30, **kw):
            queries.append(text)
            return panel if text == "擂台技能" else ""

        def fake_burst(cfg, win, scale, commands, gap=0.8):
            sent.extend(commands)
            return [{"command": c, "ok": True, "verified": True} for c in commands]

        with mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
             mock.patch.object(scheduler, "_pre_sky_block", return_value=""), \
             mock.patch.object(scheduler, "_burst_send", side_effect=fake_burst), \
             mock.patch.object(scheduler, "_collect_burst_replies", return_value=burst_blob):
            out = scheduler._run_letai(self.cfg, None, None, self.state, self.task)
        return out, sent, queries

    def test_attack_fires_all_four_skills(self):
        out, sent, queries = self._run_attack()
        self.assertIn("擂台技能", queries)
        self.assertEqual(sent, ["擂台#a", "擂台#q", "擂台#w", "擂台#e"])
        self.assertEqual(out["status"], "sent")
        # 擂台独立池：不写共用 skill_cd，不碰争霸
        self.assertNotIn("skill_cd", self.state.data)
        self.assertEqual(self.state.data["letai"]["rounds"], 1)

    def test_attack_uses_panel_cd_ready_only(self):
        # 面板显示 q/w/e 还在 CD（cd:20:15:00），只有 a 就绪。
        # cd 是墙钟时间，固定 now=10:00 避免晚上跑测试时 20:15 已过被当成就绪。
        fixed = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0).timestamp()
        with mock.patch.object(scheduler.time, "time", return_value=fixed):
            out, sent, _ = self._run_attack(panel=self.PANEL_CD)
        self.assertEqual(sent, ["擂台#a"])
        self.assertEqual(out["ready"], ["a"])

    def test_attack_panel_unreadable_skips(self):
        out, sent, _ = self._run_attack(panel="")
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(sent, [])
        self.assertIn("读不出", out["why"])

    def test_attack_halt_on_not_signed(self):
        out, sent, _ = self._run_attack(panel="你尚未报名擂台赛，请先报名#擂台赛")
        self.assertEqual(out["status"], "halted")
        self.assertEqual(sent, [])
        self.assertTrue(self.state.data["letai"]["halt"])
        out2, sent2, _ = self._run_attack()  # 当日已停，再跑不发
        self.assertEqual(sent2, [])
        self.assertEqual(out2["status"], "skipped")

    def test_attack_halt_on_burst_stop(self):
        out, sent, _ = self._run_attack(burst_blob="你已被淘汰，擂台赛结束")
        self.assertEqual(out["status"], "halted")
        self.assertEqual(len(sent), 4)  # 技能已连发，之后才判散场

    def test_attack_non_window_skips_without_halt(self):
        reply = "@龙霸天\n❌ 当前非进攻窗口，无法发起进攻\n进攻窗口：每轮 8 分钟，20点开始"
        out, sent, _ = self._run_attack(burst_blob=reply)
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(len(sent), 4)
        self.assertFalse(self.state.data["letai"]["halt"])
        self.assertEqual(self.state.data["letai"]["rounds"], 0)
        out2, _, _ = self._run_attack()
        self.assertEqual(out2["status"], "sent")

    def test_attack_rest_period_reschedules_next_window(self):
        reply = "@龙霸天 当前为休整期，无法进攻；下一轮进攻窗口约46秒后开启"
        fixed = datetime.now().replace(hour=20, minute=9, second=0, microsecond=0).timestamp()
        with mock.patch.object(scheduler.time, "time", return_value=fixed):
            out, _, _ = self._run_attack(burst_blob=reply)
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(out["wait"], 48)
        self.assertEqual(self.state.data["tasks"]["letai_a"]["next_fire_at"], fixed + 48)
        self.assertFalse(self.state.due(self.task, self.cfg, now=fixed + 47)[0])
        self.assertTrue(self.state.due(self.task, self.cfg, now=fixed + 48)[0])

    def test_custom_skills(self):
        self.cfg.letai["skills"] = ["a", "e"]
        out, sent, _ = self._run_attack()
        self.assertEqual(sent, ["擂台#a", "擂台#e"])

    def test_signup_once_then_skip(self):
        def fake_query(cfg, win, scale, text, accept, timeout=30, **kw):
            return "报名成功，擂台赛报名人数 24"

        with mock.patch.object(scheduler, "_query_reply", side_effect=fake_query):
            out = scheduler._run_letai_signup(self.cfg, None, None, self.state)
            self.assertEqual(out["status"], "sent")
            self.assertTrue(self.state.data["letai"]["signed"])
            out2 = scheduler._run_letai_signup(self.cfg, None, None, self.state)
            self.assertEqual(out2["status"], "skipped")
            self.assertIn("已报名", out2["why"])

    def test_status_queries_both_with_cd_wait(self):
        replies = {"擂台战况": "你的队伍：张三 血量 80%，对手 李四",
                   "擂台赛": "擂台赛报名 24 人，1/8 决赛"}

        def fake_query(cfg, win, scale, text, accept, timeout=30, **kw):
            return replies.get(text, "")

        with mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
             mock.patch.object(scheduler.time, "sleep") as sleeper:
            out = scheduler._run_letai_status(self.cfg, None, None, self.state)
        self.assertEqual(out["status"], "sent")
        self.assertEqual([q["cmd"] for q in out["queries"]], ["擂台战况", "擂台赛"])
        self.assertTrue(all(q["reply"] != "读不出" for q in out["queries"]))
        self.assertIn(mock.call(11), sleeper.call_args_list)  # 官方同群查询 CD 10 秒

    def test_status_not_selected_halts_attack(self):
        def fake_query(cfg, win, scale, text, accept, timeout=30, **kw):
            return "@龙霸天 你已报名但未入选（序号第144，本场取前96人）"

        with mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
             mock.patch.object(scheduler.time, "sleep"):
            out = scheduler._run_letai_status(self.cfg, None, None, self.state)
        self.assertEqual(len(out["queries"]), 1)  # 已明确未入选，不再刷第二条查询
        self.assertEqual(self.state.data["letai"]["halt"], "未入选")
        out2, sent, _ = self._run_attack()
        self.assertEqual(out2["status"], "skipped")
        self.assertEqual(sent, [])


class TestSharedSkillCd(unittest.TestCase):
    """技能共用冷却池（用户 2026-11-22）：非争霸活动共用一份，争霸仍看自己的面板。

    池子落在 state.data["skill_cd"] = {a/q/w/e: 可再发时间戳}；a（神威斩）
    无 CD 不受限；时长按活动自己的 skill_cd_sec，没配走 skills.cd_sec。
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="skillcd_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML + "\nskills: {cd_sec: 300, free_skills: [a]}\n"
                             "luandou: {skills: [a, q, w, e]}\n")
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_cd_sec_prefers_activity_override(self):
        # 世界boss 自己的 600 秒优先，乱斗没配 → 走 skills.cd_sec=300
        self.assertEqual(scheduler._skill_cd_sec(self.cfg, "worldboss"), 600)
        self.assertEqual(scheduler._skill_cd_sec(self.cfg, "luandou"), 300)
        self.assertEqual(scheduler._skill_cd_sec(self.cfg), 300)

    def test_cd_sec_without_skills_section_defaults_300(self):
        cfg = Config.load(self.cfg_path)
        cfg.raw.pop("skills", None)
        cfg.raw["worldboss"] = {}
        self.assertEqual(scheduler._skill_cd_sec(cfg, "worldboss"), 300)
        self.assertEqual(scheduler._free_skills(cfg), {"a"})

    def test_mark_then_ready_roundtrip(self):
        now = time.time()
        scheduler._mark_skill_cd(self.state, self.cfg, ["q", "w", "a"], kind="luandou", now=now)
        ready, cooling = scheduler._skills_ready(self.state, self.cfg, ["a", "q", "w", "e"],
                                                 now=now + 10)
        self.assertEqual(ready, ["a", "e"])          # a 无 CD、e 没发过
        self.assertEqual([k for k, _ in cooling], ["q", "w"])
        self.assertAlmostEqual(cooling[0][1], 290, delta=2)
        # 冷却到点再问就都就绪了
        ready2, cooling2 = scheduler._skills_ready(self.state, self.cfg, ["q", "w"],
                                                   now=now + 301)
        self.assertEqual(ready2, ["q", "w"])
        self.assertEqual(cooling2, [])

    def test_pool_shared_across_activities(self):
        # 乱斗发过 q → 世界boss 这一轮就不再发 q（用户要的「其他活动共用冷却」）
        now = time.time()
        scheduler._mark_skill_cd(self.state, self.cfg, ["q"], kind="luandou", now=now)
        ready, cooling = scheduler._skills_ready(self.state, self.cfg, ["e", "w", "q"],
                                                 now=now + 30)
        self.assertEqual(ready, ["e", "w"])
        self.assertEqual([k for k, _ in cooling], ["q"])

    def test_worldboss_marks_longer_cd_than_luandou(self):
        now = time.time()
        scheduler._mark_skill_cd(self.state, self.cfg, ["w"], kind="luandou", now=now)
        self.assertAlmostEqual(self.state.data["skill_cd"]["w"], now + 300, delta=1)
        scheduler._mark_skill_cd(self.state, self.cfg, ["w"], kind="worldboss", now=now)
        self.assertAlmostEqual(self.state.data["skill_cd"]["w"], now + 600, delta=1)

    def test_free_skills_never_pooled(self):
        scheduler._mark_skill_cd(self.state, self.cfg, ["a"], kind="luandou")
        self.assertNotIn("a", self.state.data.get("skill_cd") or {})

    def test_state_without_pool_is_all_ready(self):
        ready, cooling = scheduler._skills_ready(self.state, self.cfg, ["a", "q", "w", "e"])
        self.assertEqual(ready, ["a", "q", "w", "e"])
        self.assertEqual(cooling, [])


class TestRealActivityCadence(unittest.TestCase):
    """真实 config.yaml：三项活动半小时一次、次数 24/8/5（用户 2026-11-23）。"""

    @classmethod
    def setUpClass(cls):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cls.cfg = Config.load(os.path.join(root, "config.yaml"))

    def _task(self, name):
        return next(t for t in self.cfg.tasks if t["name"] == name)

    def test_daguai_half_hour_cooldown_eight_times(self):
        # 2026-11-27 用户更正：游戏冷却就是半小时，按实际发送时间计时，
        # 每 30 分钟一次、满 8 次当天自动停（不再用固定 8 时点）。
        t = self._task("daguai")
        self.assertEqual(int(t["interval_sec"]), 1800)
        self.assertEqual(int(t["daily_max"]), 8)
        self.assertNotIn("at", t)
        self.assertNotIn("at_grace_sec", t)
        # 凌晨静默时段照打，否则 01:00-08:00 会拦掉两次导致额度打不满。
        self.assertIs(t.get("ignore_quiet"), True)

    def test_wanling_ignores_quiet_hours(self):
        # 2026-12-18 用户：万灵不设置静默，凌晨也照常搜寻。
        self.assertIs(self._task("wanling").get("ignore_quiet"), True)

    def test_letai_one_minute_cadence_full_window(self):
        # 2026-11-29 用户据官方玩法加密：60 秒一轮，daily_max 42 留边界余量，
        # 避免配额提前烧完空窗。2026-12-06 游戏改为 20 点整开战、每轮 8 分钟，
        # 窗口统一按 20:00-20:30 配置。
        t = self._task("letai_a")
        self.assertEqual(int(t["interval_sec"]), 60)
        self.assertEqual(int(t["daily_max"]), 42)
        self.assertEqual(t["window"], ["20:00-20:30"])
        self.assertEqual(t["weekdays"], [6])

    def test_hehuan_half_hour_five_times_enabled(self):
        t = self._task("hehuan_mozhu")
        self.assertEqual(t["interval_sec"], 1800)
        # 2026-11-26：daily_max 是「任务触发次数」（含收尾补打），真实召唤上限看 max_summons
        self.assertEqual(t["daily_max"], 8)
        self.assertEqual(int(t.get("max_summons") or 5), 5)
        self.assertIs(t.get("enabled"), True)

    def test_zhaixing_tower_runs_all_day(self):
        t = self._task("zhaixing_tower")
        self.assertFalse(t.get("window"))
        self.assertIs(t.get("ignore_quiet"), True)

    def test_equip_strengthen_default_priority_and_interval(self):
        t = self._task("equip_strengthen")
        self.assertEqual(t["routine"], "equip_strengthen")
        self.assertEqual(t["interval_sec"], 1800)
        sec = self.cfg.raw.get("equip_strengthen") or {}
        self.assertEqual(sec.get("bag_cmd"), "背包#强化石")
        self.assertEqual(sec.get("slots"), [10, 3, 1, 2, 4, 5, 6, 7, 8, 9])

    def test_worldboss_summon_half_hour_24(self):
        sec = self.cfg.raw.get("worldboss") or {}
        self.assertEqual(int(sec.get("summon_min_sec")), 1800)
        self.assertEqual(int(sec.get("summon_max")), 24)

    def test_worldboss_skill_cd_fallback_is_120(self):
        # 2026-11-23：读不到面板时的兜底改成 120 秒（实测游戏 CD 20~90 秒），
        # 避免 5 分钟一轮里明明 CD 已过却只发得出 a
        sec = self.cfg.raw.get("worldboss") or {}
        self.assertEqual(int(sec.get("skill_cd_sec")), 120)
        self.assertEqual(scheduler._skill_cd_sec(self.cfg, "worldboss"), 120)

    def test_input_mode_default_inject(self):
        # 2026-11-23：默认不占用剪贴板
        self.assertEqual((self.cfg.raw.get("send") or {}).get("input_mode"), "inject")

    def test_webui_autostart_scheduler_enabled(self):
        # 2026-11-23：服务启动即自动拉起定时循环（不用手动点网页按钮）
        self.assertIs((self.cfg.raw.get("webui") or {}).get("autostart_scheduler"), True)


class TestDaguaiCooldownSchedule(unittest.TestCase):
    """2026-11-27：按实际发送时间冷却 30 分钟，满 8 次当天停。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="wx-daguai-cooldown-")
        yaml = YAML.replace(
            "- {name: daguai, command: 打怪, interval_sec: 1860, daily_max: 8}",
            "- {name: daguai, command: 打怪, interval_sec: 1800, daily_max: 8, "
            "ignore_quiet: true}")
        path = os.path.join(self.dir, "config.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(yaml)
        self.cfg = Config.load(path)
        self.state = safety.State(self.cfg)
        self.task = next(t for t in self.cfg.tasks if t["name"] == "daguai")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    @staticmethod
    def _ts(hour, minute):
        return datetime(2026, 11, 25, hour, minute).timestamp()

    def test_cooldown_between_sends(self):
        t0 = self._ts(3, 0)
        ok, why = self.state.due(self.task, self.cfg, t0)
        self.assertTrue(ok, why)
        self.state.mark_fired("daguai", when=t0)

        ok, why = self.state.due(self.task, self.cfg, self._ts(3, 20))  # 20 分钟
        self.assertFalse(ok, why)
        self.assertIn("需 1800s", why)

        ok, why = self.state.due(self.task, self.cfg, self._ts(3, 30))  # 满 30 分钟
        self.assertTrue(ok, why)

    def test_eight_sends_then_stop(self):
        base = self._ts(0, 0)
        fired = 0
        for step in range(40):  # 4 小时，每步 10 分钟
            now = base + step * 600
            ok, why = self.state.due(self.task, self.cfg, now)
            if ok:
                self.state.mark_fired("daguai", when=now)
                fired += 1
        self.assertEqual(fired, 8)
        ok, why = self.state.due(self.task, self.cfg, base + 40 * 600)
        self.assertFalse(ok)
        self.assertIn("今日已达任务上限 8 次", why)


class TestTaskCounterSync(unittest.TestCase):
    """所有带上限的当日次数都写共享库，按微信号昵称区分实例（2026-11-28 用户）。"""

    TASK_CAPS = {
        "luandou_a": 15, "hehuan_mozhu": 8, "daguai": 8, "xixing_nan": 26,
        "xiezu_a": 6, "feisheng_signup": 1, "feisheng_a": 13, "jiuzhou_battle": 20,
    }

    def _cfg(self, mentions=("@默认昵称",)):
        """轻量 cfg：只需 tasks / raw / state_dir，不读任何文件。"""
        cfg = mock.Mock()
        cfg.tasks = []
        for n, c in self.TASK_CAPS.items():
            t = {"name": n, "daily_max": c}
            if n == "hehuan_mozhu":
                t["max_summons"] = 5   # 合欢真实召唤上限 5，不同于任务轮次上限 8
            cfg.tasks.append(t)
        cfg.raw = {
            "mission": {"reply_mentions": list(mentions)},
            "worldboss": {"summon_max": 24},
            "zhaixing_tower": {"exchange_daily_max": 1},
        }
        cfg.state_dir = tempfile.mkdtemp(prefix="counter_sync_")
        self.addCleanup(shutil.rmtree, cfg.state_dir, ignore_errors=True)
        return cfg

    def _state(self, counts=None):
        state = mock.Mock()
        counts = dict(counts or {})
        state.task_sent_today.side_effect = lambda name: int(counts.get(name) or 0)
        state.data = {}
        return state

    def test_all_capped_tasks_written_with_caps(self):
        cfg = self._cfg()
        state = self._state({n: 2 for n in ("luandou_a", "daguai", "xixing_nan",
                                            "xiezu_a", "feisheng_signup",
                                            "feisheng_a", "jiuzhou_battle")})
        today = time.strftime("%Y-%m-%d")
        state.data["hehuan_day"] = {"date": today, "summons": 3}
        rows = {k: (v, cap) for k, v, cap in scheduler._counter_rows(cfg, state)}
        # hehuan_mozhu 按真实召唤写 hehuan（cap=5），不按任务轮次
        for name, cap in (("luandou_a", 15), ("daguai", 8), ("xixing_nan", 26),
                          ("xiezu_a", 6), ("feisheng_signup", 1),
                          ("feisheng_a", 13), ("jiuzhou_battle", 20)):
            self.assertEqual(rows[name], (2, cap), name)
        self.assertEqual(rows["hehuan"], (3, 5))
        self.assertNotIn("hehuan_mozhu", rows)

    def test_worldboss_and_exchange_counters(self):
        cfg = self._cfg()
        state = self._state()
        today = time.strftime("%Y-%m-%d")
        state.data["worldboss"] = {"day": today, "quota_used": 7, "quota_total": 24}
        state.data["zhaixing_tower"] = {"day": today, "exchange_day_count": 1}
        rows = {k: (v, cap) for k, v, cap in scheduler._counter_rows(cfg, state)}
        self.assertEqual(rows["worldboss_summon"], (7, 24))
        self.assertEqual(rows["zhaixing_exchange"], (1, 1))

    def test_sync_uses_nickname_instance_and_writes_all(self):
        # 默认读 config 昵称；控制台 mission.json 覆盖优先；instance 全是昵称
        cfg = self._cfg()
        state = self._state({"daguai": 4})
        with mock.patch.object(scheduler.ledgerdb, "set_counter") as sc:
            scheduler._sync_counter(cfg, state)
        self.assertGreater(sc.call_count, 1)  # 全量刷，不止一行
        for call in sc.call_args_list:
            self.assertEqual(call[1]["instance"], "默认昵称")
            self.assertEqual(call[1]["day"], time.strftime("%Y-%m-%d"))
        # 控制台覆盖：mission.json 的 reply_mentions 优先
        with open(os.path.join(cfg.state_dir, "mission.json"), "w", encoding="utf-8") as fh:
            json.dump({"cfg_override": {"reply_mentions": ["@测试昵称"]}}, fh)
        with mock.patch.object(scheduler.ledgerdb, "set_counter") as sc:
            scheduler._sync_counter(cfg, state)
        for call in sc.call_args_list:
            self.assertEqual(call[1]["instance"], "测试昵称")

    def test_nickname_strips_at_and_falls_back(self):
        cfg = self._cfg(mentions=["@龙霸天"])
        self.assertEqual(scheduler.counter_instance(cfg), "龙霸天")
        # 2026-12-19：同号多群昵称被连写时只取第一段，控制台仍是一个微信号
        self.assertEqual(scheduler.counter_instance(self._cfg(mentions=["@飞龙在天2@飞龙在天"])),
                         "飞龙在天2")
        self.assertEqual(scheduler.counter_instance(
            self._cfg(mentions=["@飞龙在天2", "@飞龙在天"])), "飞龙在天2")
        # 没配昵称 → 回退 ledgerdb.instance_name（用 mock 固定返回值验证链路）
        cfg2 = self._cfg(mentions=[])
        with mock.patch.object(scheduler.ledgerdb, "instance_name", return_value="mac"):
            self.assertEqual(scheduler.counter_instance(cfg2), "mac")

    def test_db_error_never_raises(self):
        # 台账写库失败不能影响发送主流程
        cfg = self._cfg()
        state = self._state({"daguai": 1})
        with mock.patch.object(scheduler.ledgerdb, "set_counter",
                               side_effect=RuntimeError("db down")):
            scheduler._sync_counter(cfg, state)  # 不抛


class TestTaskNoteHeartbeat(unittest.TestCase):
    """每轮任务结论写共享库（2026-11-28）：远端才能分清「没跑」和「跑了被拦」。"""

    def setUp(self):
        self._saved = dict(scheduler._TASK_NOTE)
        scheduler._TASK_NOTE.clear()
        self.addCleanup(self._restore)

    def _restore(self):
        scheduler._TASK_NOTE.clear()
        scheduler._TASK_NOTE.update(self._saved)

    def _cfg(self):
        cfg = mock.Mock()
        cfg.state_dir = tempfile.mkdtemp(prefix="tasknote_")
        self.addCleanup(shutil.rmtree, cfg.state_dir, ignore_errors=True)
        return cfg

    def test_writes_status_and_reason(self):
        cfg = self._cfg()
        task = {"name": "zhengba_a"}
        with mock.patch.object(scheduler.ledgerdb, "append", return_value=True) as ap:
            scheduler._note_task_result(cfg, task, {"status": "skipped",
                                                    "why": "争霸技能回复读不出，跳过本轮"})
        ap.assert_called_once()
        ledger, row = ap.call_args[0][1], ap.call_args[0][2]
        self.assertEqual(ledger, "task")
        self.assertEqual(row["task"], "zhengba_a")
        self.assertEqual(row["status"], "skipped")
        self.assertEqual(row["why"], "争霸技能回复读不出，跳过本轮")

    def test_same_result_throttled_for_ten_minutes(self):
        cfg = self._cfg()
        task = {"name": "zhengba_a"}
        res = {"status": "skipped", "why": "技能全在冷却，120 秒后再查"}
        with mock.patch.object(scheduler.ledgerdb, "append", return_value=True) as ap:
            for _ in range(3):
                scheduler._note_task_result(cfg, task, res)
        self.assertEqual(ap.call_count, 1)
        # 结论一变（例如真的发出去了）立刻再记一条
        with mock.patch.object(scheduler.ledgerdb, "append", return_value=True) as ap:
            scheduler._note_task_result(cfg, task, {"status": "sent", "why": "已连发 争霸#a"})
        self.assertEqual(ap.call_count, 1)
        # 各任务各自节流，互不影响
        with mock.patch.object(scheduler.ledgerdb, "append", return_value=True) as ap:
            scheduler._note_task_result(cfg, {"name": "daguai"}, res)
        self.assertEqual(ap.call_count, 1)

    def test_ignores_empty_result(self):
        cfg = self._cfg()
        with mock.patch.object(scheduler.ledgerdb, "append", return_value=True) as ap:
            scheduler._note_task_result(cfg, {"name": "x"}, None)
            scheduler._note_task_result(cfg, {"name": "x"}, "sent")
            scheduler._note_task_result(cfg, {"name": "x"}, {"why": "没 status"})
            scheduler._note_task_result(cfg, None, {"status": "sent"})
        ap.assert_not_called()

    def test_db_error_never_raises(self):
        cfg = self._cfg()
        with mock.patch.object(scheduler.ledgerdb, "append",
                               side_effect=RuntimeError("db down")):
            scheduler._note_task_result(cfg, {"name": "zhengba_a"}, {"status": "sent"})


LEVEL10_YAML = """
window: {owner: 微信}
target: {title_contains: ["部落4~15本①群", "百级群"]}
regions:
  title: {x0: 0.19, y0: 0.0, x1: 0.8, y1: 0.06}
  messages: {x0: 0.19, y0: 0.06, x1: 1.0, y1: 0.81}
  composer: {x0: 0.2, y0: 0.82, x1: 0.97, y1: 0.95}
limits: {per_day_max: 200, min_interval_sec: 1, jitter_pct: 0.0, quiet_hours: []}
forbidden: [寻宝boss]
tasks:
  - {name: daily_level10, command: 领取10级奖励, routine: level10, at: ["08:00"]}
  - {name: luandou_a, command: "乱斗#a", interval_sec: 120, window: ["19:00-19:30"], routine: luandou, daily_max: 15,
     group: {name: 百级群, match: 百级群}}
"""


class TestLevel10Routine(unittest.TestCase):
    """每满 10 级领一次（用户 2026-11-28）：读台账等级 → 到档才发，100 已领、下次 110。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="level10_")
        path = os.path.join(self.dir, "config.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(LEVEL10_YAML)
        self.cfg = Config.load(path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _seed_level(self, level, day=None):
        day = day or time.strftime("%Y-%m-%d")
        path = os.path.join(self.cfg.state_dir, "level.jsonl")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": day + "T08:00:00", "event": "level", "level": level},
                                ensure_ascii=False) + "\n")

    def _run(self, replies=()):
        sent = []
        queue = list(replies)

        def fake(cfg, win, scale, text, accept=None, timeout=30, changed=True, **kw):
            sent.append(text)
            return queue.pop(0) if queue else ""

        with mock.patch.object(scheduler, "_query_reply", side_effect=fake):
            out = scheduler._run_level10(self.cfg, None, None, self.state)
        return out, sent

    def test_skip_below_next_tier(self):
        self._seed_level(105)
        out, sent = self._run()
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(sent, [])                     # 没到档，一条都不发
        self.assertIn("110", out["why"])

    def test_claim_when_reached(self):
        self._seed_level(110)
        out, sent = self._run(["恭喜获得 10 级奖励"])
        self.assertEqual(out["status"], "sent")
        self.assertEqual(sent, ["领取10级奖励"])
        self.assertEqual(self.state.data["level10"]["claimed"], 110)
        self.assertIn("120", out["why"])

    def test_query_role_when_ledger_missing_today(self):
        # 台账里只有前天的等级 → 发「角色」查一次，并写进台账
        self._seed_level(108, day="2026-01-01")
        out, sent = self._run(["等级：112 金币：1,000 战力：2,000", "领取成功"])
        self.assertEqual(sent[0], "角色")
        self.assertEqual(out["status"], "sent")
        with open(os.path.join(self.cfg.state_dir, "level.jsonl"), encoding="utf-8") as fh:
            rows = [json.loads(x) for x in fh if x.strip()]
        self.assertEqual(rows[-1]["level"], 112)

    def test_role_reply_unreadable_fails(self):
        out, sent = self._run(["啊这什么也不是"])
        self.assertEqual(out["status"], "failed")
        self.assertIn("等级读不出", out["why"])

    def test_only_once_per_day(self):
        self._seed_level(115)
        self._run(["领取成功"])
        before = self.state.data["level10"]["claimed"]
        out, sent = self._run([])
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(sent, [])
        self.assertIn("今天已经领过", out["why"])
        self.assertEqual(self.state.data["level10"]["claimed"], before)

    def test_game_refusal_does_not_mark_claimed(self):
        self._seed_level(110)
        out, sent = self._run(["该等级奖励已领取"])
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(self.state.data["level10"].get("claimed", 100), 100)
        self.assertNotIn("claim_day", self.state.data["level10"])

    def test_ledger_level_reads_latest(self):
        self._seed_level(101)
        self._seed_level(107)
        level, ts = scheduler._ledger_level(self.cfg)
        self.assertEqual(level, 107)
        self.assertTrue(ts.startswith(time.strftime("%Y-%m-%d")))

    def _seed_claim(self, claimed, day=None):
        day = day or time.strftime("%Y-%m-%d")
        path = os.path.join(self.cfg.state_dir, "level.jsonl")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": day + "T08:00:05", "event": "claim",
                                 "level": claimed, "claimed": claimed},
                                ensure_ascii=False) + "\n")

    def test_ledger_claim_blocks_duplicate_today(self):
        # state 被别的线程旧快照覆盖丢了 level10 字段，台账里今天领过 → 不重复领
        self._seed_level(110)
        self._seed_claim(110)
        out, sent = self._run()
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(sent, [])
        self.assertIn("今天已经领过", out["why"])

    def test_claimed_tier_recovered_from_ledger(self):
        # 台账说已领到 110（昨天领的），现在 112 级 → 下次 120，今天不发
        self._seed_level(112)
        self._seed_claim(110, day="2026-01-01")
        out, sent = self._run()
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(sent, [])
        self.assertIn("120", out["why"])


class TestTaskGroup(unittest.TestCase):
    """任务级目标群：乱斗必须在「百级群」里（用户 2026-11-28）。"""

    def test_string_and_dict_forms(self):
        self.assertEqual(scheduler._task_group(None, {"group": "百级群"}),
                         (["百级群"], "百级群"))
        self.assertEqual(scheduler._task_group(None, {"group": {"name": "百级群", "match": "百级"}}),
                         (["百级"], "百级群"))
        self.assertEqual(scheduler._task_group(None, {"name": "x"}), ([], ""))
        self.assertEqual(scheduler._task_group(None, None), ([], ""))

    def test_group_task_verifies_that_group_and_switches(self):
        d = tempfile.mkdtemp(prefix="grp_")
        try:
            path = os.path.join(d, "config.yaml")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(LEVEL10_YAML)
            cfg = Config.load(path)
            task = next(t for t in cfg.tasks if t["name"] == "luandou_a")
            seen = []

            def fake_verify(cfg_, crops, needles=None):
                seen.append(needles)
                if len(seen) == 1:
                    raise safety.GuardError("不在百级群")
                return {"matched": "百级群", "title_text": "部落常驻百级群"}

            with mock.patch.object(scheduler.capture, "capture", return_value=object()), \
                 mock.patch.object(scheduler.capture, "title_crops", return_value=[object()]), \
                 mock.patch("wxmacro.scheduler.safety.verify_target", side_effect=fake_verify), \
                 mock.patch.object(scheduler.act, "switch_chat") as sw, \
                 mock.patch.object(scheduler, "_record_switch"):
                token = scheduler._task_group_ctx.set(task)
                try:
                    info, _ = scheduler._ensure_chat(cfg, object())
                finally:
                    scheduler._task_group_ctx.reset(token)
            self.assertEqual(seen, [["百级群"], ["百级群"]])
            sw.assert_called_once()
            self.assertEqual(sw.call_args[0][2], "百级群")   # 按百级群切，不是默认群
            self.assertEqual(info["matched"], "百级群")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_no_group_keeps_whitelist(self):
        # 没配 group 的任务：needles 为空，_ensure_chat 仍走白名单（行为不变）
        self.assertEqual(scheduler._task_group(None, None), ([], ""))
        self.assertEqual(scheduler._task_group(None, {"name": "daguai"}), ([], ""))


class TestLuandouPriority(unittest.TestCase):
    """19:00 起乱斗优先，其他任务让路；散场（halt）后自动恢复（用户 2026-11-28）。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ldpri_")
        path = os.path.join(self.dir, "config.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(LEVEL10_YAML)
        self.cfg = Config.load(path)
        self.state = safety.State(self.cfg)
        now = datetime.now()
        self.window = "%s-%s" % ((now - timedelta(minutes=1)).strftime("%H:%M"),
                                (now + timedelta(minutes=30)).strftime("%H:%M"))
        for t in self.cfg.tasks:
            if t["name"] == "luandou_a":
                t["window"] = [self.window]

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_other_tasks_blocked_in_window(self):
        why = scheduler._luandou_priority_block(self.cfg, self.state, "daguai")
        self.assertTrue(why and "乱斗优先" in why)

    def test_luandou_tasks_not_blocked(self):
        self.assertIsNone(scheduler._luandou_priority_block(self.cfg, self.state, "luandou_a"))
        self.assertIsNone(scheduler._luandou_priority_block(self.cfg, self.state, "luandou_signup"))

    def test_halt_resumes_other_tasks(self):
        self.state.data["luandou"] = {"day": time.strftime("%Y-%m-%d"), "halt": "没有进行中的乱斗"}
        self.assertIsNone(scheduler._luandou_priority_block(self.cfg, self.state, "daguai"))


class TestLuandouRestoreChat(unittest.TestCase):
    """2026-12-09 用户：乱斗散场/窗口结束后把群从百级群切回默认群，只切一次。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ldrestore_")
        path = os.path.join(self.dir, "config.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(LEVEL10_YAML)
        self.cfg = Config.load(path)
        self.state = safety.State(self.cfg)
        self.day = time.strftime("%Y-%m-%d")
        self.state.data["luandou"] = {"day": self.day}
        self.default = "部落4~15本2群"
        # _GROUP_STATE 是模块级共享，每个用例前清干净（假定当前在百级群）
        scheduler._GROUP_STATE.update(name="部落常驻", silent_since=0.0)

    def tearDown(self):
        scheduler._GROUP_STATE.update(name="", silent_since=0.0)
        shutil.rmtree(self.dir, ignore_errors=True)

    def _set_window(self, start_dt, end_dt):
        span = "%s-%s" % (start_dt.strftime("%H:%M"), end_dt.strftime("%H:%M"))
        for t in self.cfg.tasks:
            if t["name"] == "luandou_a":
                t["window"] = [span]

    def _run(self):
        calls = []

        def fake_switch(cfg, win, target):
            calls.append(target)

        with mock.patch.object(scheduler.act, "switch_chat", side_effect=fake_switch), \
             mock.patch.object(scheduler.safety, "default_target", return_value=self.default), \
             mock.patch.object(scheduler.safety, "verify_target",
                               return_value={"matched": self.default, "title_text": self.default}), \
             mock.patch.object(scheduler.capture, "capture", return_value=object()), \
             mock.patch.object(scheduler.capture, "title_crops", return_value=[]), \
             mock.patch.object(scheduler, "record"), \
             mock.patch.object(scheduler, "record_ledger"):
            ok = scheduler._luandou_restore_chat_if_done(self.cfg, object(), self.state)
        return ok, calls

    def test_halt_triggers_restore(self):
        self.state.data["luandou"]["halt"] = "没有进行中的乱斗"
        ok, calls = self._run()
        self.assertTrue(ok)
        self.assertEqual(calls, [self.default])
        self.assertEqual(self.state.data["luandou"].get("restored"), self.day)

    def test_window_past_triggers_restore(self):
        now = datetime.now()
        self._set_window(now - timedelta(hours=3), now - timedelta(hours=2))
        ok, calls = self._run()
        self.assertTrue(ok)
        self.assertEqual(calls, [self.default])

    def test_in_window_no_restore(self):
        now = datetime.now()
        self._set_window(now - timedelta(hours=1), now + timedelta(hours=1))
        ok, calls = self._run()
        self.assertFalse(ok)
        self.assertEqual(calls, [])

    def test_only_once_per_day(self):
        self.state.data["luandou"].update(halt="已结束", restored=self.day)
        ok, calls = self._run()
        self.assertFalse(ok)
        self.assertEqual(calls, [])

    def test_already_on_default_no_switch(self):
        scheduler._GROUP_STATE["name"] = self.default
        self.state.data["luandou"]["halt"] = "已结束"
        ok, calls = self._run()
        self.assertFalse(ok)  # 已在默认群，不再切，但会标 restored
        self.assertEqual(calls, [])
        self.assertEqual(self.state.data["luandou"].get("restored"), self.day)

    def test_other_day_no_restore(self):
        self.state.data["luandou"] = {"day": "1999-01-01", "halt": "已结束"}
        ok, calls = self._run()
        self.assertFalse(ok)
        self.assertEqual(calls, [])


class TestLetaiRestoreChat(unittest.TestCase):
    """2026-12-13 用户：擂台未入选/散场后也要切回默认群（与乱斗同坑），只切一次。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ltrestore_")
        path = os.path.join(self.dir, "config.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(LEVEL10_YAML)
        self.cfg = Config.load(path)
        self.state = safety.State(self.cfg)
        self.day = time.strftime("%Y-%m-%d")
        self.state.data["letai"] = {"day": self.day}
        self.default = "部落4~15本2群"
        scheduler._GROUP_STATE.update(name="部落常驻", silent_since=0.0)

    def tearDown(self):
        scheduler._GROUP_STATE.update(name="", silent_since=0.0)
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self):
        calls = []

        def fake_switch(cfg, win, target):
            calls.append(target)

        with mock.patch.object(scheduler.act, "switch_chat", side_effect=fake_switch), \
             mock.patch.object(scheduler.safety, "default_target", return_value=self.default), \
             mock.patch.object(scheduler.safety, "verify_target",
                               return_value={"matched": self.default, "title_text": self.default}), \
             mock.patch.object(scheduler.capture, "capture", return_value=object()), \
             mock.patch.object(scheduler.capture, "title_crops", return_value=[]), \
             mock.patch.object(scheduler, "record"), \
             mock.patch.object(scheduler, "record_ledger"):
            ok = scheduler._letai_restore_chat_if_done(self.cfg, object(), self.state)
        return ok, calls

    def test_halt_triggers_restore(self):
        self.state.data["letai"]["halt"] = "未入选"
        ok, calls = self._run()
        self.assertTrue(ok)
        self.assertEqual(calls, [self.default])
        self.assertEqual(self.state.data["letai"].get("restored"), self.day)

    def test_only_once_per_day(self):
        self.state.data["letai"].update(halt="未入选", restored=self.day)
        ok, calls = self._run()
        self.assertFalse(ok)
        self.assertEqual(calls, [])

    def test_other_day_no_restore(self):
        self.state.data["letai"] = {"day": "1999-01-01", "halt": "未入选"}
        ok, calls = self._run()
        self.assertFalse(ok)
        self.assertEqual(calls, [])


class TestLevel10AndLuandouConfig(unittest.TestCase):
    """真实 config.yaml：十级奖励 08:00 读台账，乱斗报名 13:00 且限百级群。"""

    @classmethod
    def setUpClass(cls):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cls.cfg = Config.load(os.path.join(root, "config.yaml"))

    def _task(self, name):
        return next(t for t in self.cfg.tasks if t["name"] == name)

    def test_level10_daily_0800_with_routine(self):
        t = self._task("daily_level10")
        self.assertIs(t.get("enabled"), True)
        # 2026-12-01：让开 08:00 的六界应援，错到 08:03（仍在该任务宽限内）
        self.assertEqual(t["at"], ["08:03"])
        self.assertEqual(t.get("routine"), "level10")

    def test_luandou_signup_1840_in_baiji_group(self):
        t = self._task("luandou_signup")
        # 2026-12-09 用户：报名改到 18:40（19:00 开打，提前 20 分钟）
        self.assertEqual(t["at"], ["18:40"])
        self.assertEqual(scheduler._task_group(self.cfg, t)[0], ["百级群"])

    def test_luandou_skills_group_and_window(self):
        t = self._task("luandou_a")
        # 2026-12-09 用户：乱斗超过 19:10 就结束，窗口收窄到 19:00-19:10
        self.assertEqual(t["window"], ["19:00-19:10"])
        self.assertEqual(scheduler._task_group(self.cfg, t)[0], ["百级群"])

    def test_zhengba_five_minute_rhythm(self):
        """用户 2026-11-28：单数点每 5 分钟发四个技能，到 :50 停。"""
        t = self._task("zhengba_a")
        self.assertEqual(int(t["interval_sec"]), 300)   # 5 分钟一轮（技能 cd 长度）
        self.assertEqual(self.cfg.zhengba.get("skills"), ["a", "q", "w", "e"])
        # 2026-11-29 用户放开：fire_on 不配置 = 不设白名单，三台都真发技能
        self.assertIsNone(self.cfg.zhengba.get("fire_on"))
        spans = t["window"]
        self.assertEqual(len(spans), 7, "09/11/13/15/17/19/21 七个单数点窗口")
        for span in spans:
            start, end = span.split("-")
            h0, m0 = [int(x) for x in start.split(":")]
            h1, m1 = [int(x) for x in end.split(":")]
            self.assertEqual(h0, h1, "窗口不跨小时：%s" % span)
            self.assertEqual(m0, 0, "整点开打：%s" % span)
            self.assertEqual(m1, 50, "单数点 50 分结束：%s" % span)
            self.assertEqual(h0 % 2, 1, "只在单数点开打：%s" % span)
            # 09:00 / 09:05 / … / 09:45 共 10 轮，:50 已出窗（窗口左闭右开）
            self.assertEqual((m1 - m0) * 60 // int(t["interval_sec"]), 10)


class TestLiujieStrategyOptimization(unittest.TestCase):
    """争霸胜率优化：独立样本窗口、predict 软减分、真实策略结算。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="liujie_strategy_opt_")
        self.addCleanup(shutil.rmtree, self.dir, True)
        path = os.path.join(self.dir, "config.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(YAML + """
liujie:
  faction: 妖族
  amount: 1000000
  bet_default: 1000000
  strategy: auto
  auto_pool: [follow, avoid, "off", predict]
  auto_window: 2
  auto_min_samples: 2
  auto_fallback: follow
  avoid_penalty: 0.5
""")
        self.cfg = Config.load(path)
        self.state = safety.State(self.cfg)

    @staticmethod
    def _result(result, strategy):
        return {"ts": "2026-11-25T21:00:00", "event": "result",
                "result": result, "bet": {"faction": "佛", "strategy": strategy}}

    def _write_events(self, events):
        with open(os.path.join(self.cfg.state_dir, "liujie.jsonl"), "w", encoding="utf-8") as fh:
            for event in events:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")

    def test_auto_window_is_per_strategy(self):
        self._write_events([
            self._result("win", "follow"), self._result("win", "follow"),
            self._result("win", "predict"), self._result("lose", "predict"),
        ])
        stats = scheduler.liujie_strategy_stats(self.cfg, self.state)
        self.assertEqual((stats["follow"]["wins"], stats["follow"]["n"]), (2, 2))
        self.assertEqual((stats["predict"]["wins"], stats["predict"]["n"]), (1, 2))
        self.assertEqual(scheduler.liujie_strategy(self.cfg, self.state), "follow")

    def test_predict_soft_penalty_leaves_off_unchanged(self):
        rounds = [{"first": {"faction": "佛"}, "ranked": []}]
        self.state.data["liujie_last_winner"] = {"faction": "佛", "name": "佛教"}
        self.cfg.liujie["strategy"] = "predict"
        predicted = scheduler.predict_next_support(self.cfg, self.state, rounds=rounds, peer=[])
        scores = {row["name"]: row["score"] for row in predicted["scores"]}
        self.assertEqual(scores["佛教"], 0.5)
        self.assertIsNone(predicted["exclude"])

        self.cfg.liujie["strategy"] = "off"
        off = scheduler.predict_next_support(self.cfg, self.state, rounds=rounds, peer=[])
        scores = {row["name"]: row["score"] for row in off["scores"]}
        self.assertEqual(scores["佛教"], 1.0)

    def test_result_preserves_effective_strategy(self):
        self.state.data["liujie_bet"] = {
            "faction": "佛", "amount": 1000000, "date": "2026-11-25",
            "strategy": "adaptive", "effective": "predict",
        }
        task = {"name": "liujie_record", "command": "六界榜单"}
        scheduler.archive_liujie_board(
            self.cfg, self.state, task, "本轮积分 佛教：12345678 神族：9999999", None,
            now=datetime(2026, 11, 25, 21, 50), command="六界榜单")
        with open(os.path.join(self.cfg.state_dir, "liujie.jsonl"), encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh]
        result = next(row for row in rows if row.get("event") == "result")
        self.assertEqual(result["bet"]["effective"], "predict")
        self.assertEqual(scheduler.liujie_strategy_stats(self.cfg)["predict"]["n"], 1)


class TestLiujieRace(unittest.TestCase):
    """实战赛马：3 场守擂 + 1 场挑战，按真实结算推进。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="liujie_race_")
        self.addCleanup(shutil.rmtree, self.dir, True)
        path = os.path.join(self.dir, "config.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(YAML + """
liujie:
  faction: 妖族
  amount: 1000000
  bet_after_loss: 1000000
  bet_win_min: 5000000
  bet_default: 10000000
  append_amount: 1000000
  use_prediction: false
  use_support_board: true
  strategy: race
  race_pool: [predict, follow, "off"]
  avoid_peer: false
  daily_budget: 80000000
tasks:
  - {name: liujie_support, command: 兜底, liujie_action: support, at: ["08:00"], log_to: liujie}
""")
        self.cfg = Config.load(path)
        self.state = safety.State(self.cfg)

    @staticmethod
    def _result(strategy, outcome, seq, amount=1000000):
        return {"ts": "2026-11-25T08:%02d:00" % seq, "event": "result",
                "result": outcome, "refund": amount * 5 if outcome == "win" else 0,
                "bet": {"faction": "佛", "effective": strategy, "amount": amount}}

    def _write_events(self, events):
        with open(os.path.join(self.cfg.state_dir, "liujie.jsonl"), "w", encoding="utf-8") as fh:
            for event in events:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")

    def _settle_current(self, seq, outcome="lose"):
        selected = scheduler.liujie_race_selection(self.cfg, self.state)
        slot = "%02d:00" % (8 + seq * 2)
        bet = {"faction": "佛", "amount": 1000000, "date": "2026-11-25",
               "slot": slot, "round_id": "2026-11-25#" + slot,
               "strategy": "race", "effective": selected["strategy"], "race": selected}
        return scheduler.settle_liujie_race(
            self.cfg, self.state, bet, outcome, now=datetime(2026, 11, 25, 9 + seq * 2, 50))

    def test_samples_insufficient_predict_starts_and_amount_is_fixed(self):
        selected = scheduler.liujie_race_selection(self.cfg, self.state)
        self.assertEqual(selected["champion"], "predict")
        self.assertEqual(selected["strategy"], "predict")
        self.assertEqual(selected["next_challenger"], "follow")
        predicted = scheduler.predict_next_support(self.cfg, self.state, peer=[])
        self.assertEqual(predicted["strategy"], "race")
        self.assertEqual(predicted["effective_strategy"], "predict")
        self.assertEqual(predicted["amount"], 1000000)

    def test_initial_champion_uses_smoothed_rate_and_real_net(self):
        events = [self._result("predict", "lose", i) for i in range(6)]
        events += [self._result("follow", "lose" if i == 0 else "win", i + 6)
                   for i in range(6)]
        self._write_events(events)
        stats = scheduler.liujie_race_stats(self.cfg, self.state)
        self.assertEqual(stats["follow"]["n"], 6)
        self.assertAlmostEqual(stats["follow"]["score"], 6 / 12)
        self.assertAlmostEqual(stats["follow"]["avg_net"], 19000000 / 6)
        selected = scheduler.liujie_race_selection(self.cfg, self.state)
        self.assertEqual(selected["champion"], "follow")
        self.assertEqual(selected["next_challenger"], "off")

    def test_each_strategy_uses_its_own_latest_twenty_samples(self):
        self._write_events([self._result("follow", "win", 0)] + [
            self._result("follow", "lose", i) for i in range(1, 21)])
        stats = scheduler.liujie_race_stats(self.cfg, self.state)["follow"]
        self.assertEqual((stats["n"], stats["wins"], stats["losses"]), (20, 0, 20))
        self.assertAlmostEqual(stats["score"], 1 / 26)
        self.assertEqual(stats["avg_net"], -1000000)

    def test_three_defenses_then_challenge_and_restart_recovery(self):
        for seq in range(3):
            selected = scheduler.liujie_race_selection(self.cfg, self.state)
            self.assertEqual(selected["strategy"], "predict")
            self.assertEqual(selected["defenses"], seq)
            self._settle_current(seq)
            if seq == 1:
                self.state = safety.State(self.cfg)
        challenge = scheduler.liujie_race_selection(self.cfg, self.state)
        self.assertEqual(challenge["role"], "challenger")
        self.assertEqual(challenge["strategy"], "follow")
        self.assertEqual(challenge["cycle_position"], 4)
        stats = {
            "predict": {"n": 6, "score": 0.40, "avg_net": 100},
            "follow": {"n": 6, "score": 0.50, "avg_net": 200},
        }
        with mock.patch.object(scheduler, "liujie_race_stats", return_value=stats):
            settled = self._settle_current(3, "win")
        self.assertTrue(settled["promoted"])
        after = scheduler.liujie_race_selection(self.cfg, safety.State(self.cfg))
        self.assertEqual(after["champion"], "follow")
        self.assertEqual(after["next_challenger"], "off")
        self.assertEqual(after["defenses"], 0)

    def test_challenger_must_pass_sample_rate_and_net_gates(self):
        stats = {"follow": {"n": 6, "score": 0.5, "avg_net": 200},
                 "predict": {"n": 6, "score": 0.4, "avg_net": 100}}
        self.assertTrue(scheduler.liujie_race_can_promote(stats, "follow", "predict"))
        self.assertFalse(scheduler.liujie_race_can_promote(stats, "predict", "follow"))
        for key, value in (("n", 5), ("score", 0.4), ("avg_net", 100)):
            changed = {k: dict(v) for k, v in stats.items()}
            changed["follow"][key] = value
            self.assertFalse(scheduler.liujie_race_can_promote(changed, "follow", "predict"), key)

    def test_sixth_real_challenge_result_can_promote_immediately(self):
        self.state.data["liujie_race"] = {"champion": "predict", "next_challenger": "follow",
                                          "defenses": 3}
        events = [self._result("predict", "lose", i) for i in range(6)]
        events += [self._result("follow", "lose", i + 6) for i in range(5)]
        self._write_events(events)
        selected = scheduler.liujie_race_selection(self.cfg, self.state)
        self.assertEqual(selected["role"], "challenger")
        self.state.data["liujie_bet"] = {
            "faction": "佛", "amount": 1000000, "date": "2026-11-25",
            "slot": "14:00", "round_id": "2026-11-25#14:00",
            "strategy": "race", "effective": "follow", "race": selected,
        }
        scheduler.archive_liujie_board(
            self.cfg, self.state, {"name": "liujie_record", "command": "六界榜单"},
            "本轮积分 佛教：12345678 神族：9999999", None,
            now=datetime(2026, 11, 25, 15, 50), command="六界榜单")
        stats = scheduler.liujie_race_stats(self.cfg, self.state)
        self.assertEqual((stats["follow"]["n"], stats["follow"]["wins"]), (6, 1))
        self.assertGreater(stats["follow"]["score"], stats["predict"]["score"])
        self.assertGreater(stats["follow"]["avg_net"], stats["predict"]["avg_net"])
        self.assertEqual(self.state.data["liujie_race"]["champion"], "follow")
        self.assertTrue(self.state.data["liujie_race"]["last_result"]["promoted"])

    def _execute(self, now, peer=None):
        task = next(t for t in self.cfg.tasks if t["name"] == "liujie_support")
        replies = {"我的阵营": "当前所属阵营:未应援本次累计应援金币:0"}
        with mock.patch.object(scheduler, "prepare", return_value=(None, object(), 1.0)), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(safety, "verify_target", return_value={"title_text": "测试"}), \
             mock.patch.object(scheduler.act, "type_into_composer", return_value={"verified": "ocr"}), \
             mock.patch.object(scheduler.act, "confirm_sent", return_value={"ok": True}), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"), \
             mock.patch.object(scheduler, "_query_reply",
                               side_effect=lambda c, w, s, t, **kw: replies.get(t, "")), \
             mock.patch.object(scheduler, "peer_excluded", return_value=list(peer or [])), \
             mock.patch.object(scheduler.random, "choice",
                               side_effect=AssertionError("赛马不得随机覆盖参赛策略")), \
             mock.patch("wxmacro.scheduler.time.sleep"):
            out = scheduler.execute_task(self.cfg, self.state, task, execute=True, now=now)
        with open(os.path.join(self.cfg.state_dir, "liujie.jsonl"), encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh]
        return out, rows

    def test_execute_bypasses_support_board_and_first_round_random(self):
        out, rows = self._execute(datetime(2026, 11, 25, 8, 0))
        self.assertEqual(out["status"], "sent")
        bet = self.state.data["liujie_bet"]
        self.assertEqual(bet["amount"], 1000000)
        self.assertEqual((bet["strategy"], bet["effective"]), ("race", "predict"))
        self.assertEqual((bet["slot"], bet["round_id"]), ("08:00", "2026-11-25#08:00"))
        events = {row["event"] for row in rows}
        self.assertIn("race_pick", events)
        self.assertNotIn("support_board_pick", events)
        self.assertNotIn("support_first_random", events)

    def test_peer_override_is_separate_and_not_counted_as_pure_sample(self):
        self.state.data["liujie_race"] = {"champion": "follow", "next_challenger": "off",
                                          "defenses": 0}
        self.state.data["liujie_last_winner"] = {"faction": "佛", "name": "佛教"}
        out, rows = self._execute(datetime(2026, 11, 25, 8, 0), peer=["佛"])
        self.assertEqual(out["status"], "sent")
        bet = self.state.data["liujie_bet"]
        self.assertEqual(bet["effective"], "follow")
        self.assertNotEqual(bet["faction"], "佛")
        self.assertTrue(bet["race_peer_avoid"])
        events = {row["event"] for row in rows}
        self.assertIn("race_peer_avoid", events)
        self.assertNotIn("peer_avoid", events)
        scheduler.archive_liujie_board(
            self.cfg, self.state, {"name": "liujie_record", "command": "六界榜单"},
            "本轮积分 %s：12345678 神族：9999999" % scheduler.FACTION_FULL[bet["faction"]],
            None, now=datetime(2026, 11, 25, 9, 50), command="六界榜单")
        self.assertEqual(scheduler.liujie_race_stats(self.cfg, self.state)["follow"]["n"], 0)
        self.assertEqual(scheduler.liujie_strategy_stats(self.cfg, self.state)["follow"]["n"], 0)


class TestWindowsConfigZhengbaWatchOnly(unittest.TestCase):
    """windows/config.yaml 争霸策略。2026-11-29 用户放开：VM 也真发技能
    （不配 fire_on = 不设白名单），保留间隔与技能断言防误改。"""

    def test_windows_fire_on_unset_means_firing(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cfg = Config.load(os.path.join(root, "windows", "config.yaml"))
        self.assertIsNone(cfg.zhengba.get("fire_on"))  # 没配 = 全员进攻
        t = next(x for x in cfg.tasks if x["name"] == "zhengba_a")
        self.assertEqual(int(t["interval_sec"]), 300)
        self.assertEqual(cfg.zhengba.get("skills"), ["a", "q", "w", "e"])


class TestQueryFallbackBlocks(unittest.TestCase):
    """只读查询无 @ 锚点兜底（2026-11-30 灵植园读不出修复）。"""

    def _line(self, text, x, w=0.2):
        return scheduler.ocr.Line(text, 0.9, x, 0.0, w, 0.02)

    def test_long_panel_without_anchor_is_recovered(self):
        # 长面板把自己的 @龙霸天 顶出可视区：_sky_blocks 切出 0 块
        lines = [
            self._line("灵植园等级：Lv.2", 0.10),
            self._line("土地：6/24", 0.10),
            self._line("【聚灵草】已成熟，可收获", 0.11),
            self._line("【聚灵草】已成熟，可收获", 0.11),
        ]
        self.assertEqual(scheduler._sky_blocks(lines), [])
        blocks = scheduler._fallback_query_blocks(lines, lines)
        self.assertEqual(len(blocks), 1)
        blob = blocks[0]
        self.assertIn("土地:6/24", blob)   # ocr.normalize 统一半角冒号
        st = scheduler._garden_page_state(blob)
        self.assertEqual(st["mature"], 2)

    def test_right_side_bubble_splits_blocks(self):
        # 右侧自己发的气泡隔断，不能把前后两块面板拼成一块
        lines = [
            self._line("【聚灵草】已成熟，可收获", 0.10),
            self._line("我的灵植园#2", 0.75),
            self._line("灵植园经验：100/2000", 0.10),
        ]
        blocks = scheduler._fallback_query_blocks(lines, lines)
        self.assertEqual(len(blocks), 2)
        self.assertIn("已成熟", blocks[0])
        self.assertNotIn("已成熟", blocks[1])

    def test_empty_tail_returns_no_blocks(self):
        self.assertEqual(scheduler._fallback_query_blocks([], []), [])


class TestSafePrint(unittest.TestCase):
    """2026-12-07 日志修复：GBK 控制台打印 ¥ 不得让 run_loop 崩掉。"""

    def test_normal_text_prints_once(self):
        with mock.patch("builtins.print") as p:
            scheduler._safe_print("普通文本")
        p.assert_called_once_with("普通文本")

    def test_gbk_unencodable_falls_back_to_replace(self):
        calls = []

        def flaky_print(text):
            calls.append(text)
            if len(calls) == 1:
                raise UnicodeEncodeError("gbk", "¥", 0, 1, "illegal multibyte sequence")

        stdout = mock.Mock(encoding="gbk")
        with mock.patch("builtins.print", side_effect=flaky_print), \
             mock.patch.object(scheduler.sys, "stdout", stdout):
            scheduler._safe_print("【伏魔掌】暴击!¥")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("¥", calls[1])
        self.assertIn("暴击", calls[1])


class TestBurstSendResilient(unittest.TestCase):
    """2026-12-07 用户要求：发技能不要等，也不许一条失败就整轮放弃。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="burst_")
        path = os.path.join(self.dir, "config.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(path)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, fake_type, commands):
        with mock.patch.object(scheduler.act, "type_into_composer", side_effect=fake_type), \
             mock.patch.object(scheduler.act, "confirm_sent", return_value={"ok": True}), \
             mock.patch.object(scheduler, "_guard_chat"), \
             mock.patch.object(scheduler.capture, "reveal_window",
                               return_value=(True, "已激活微信")) as reveal, \
             mock.patch.object(scheduler.time, "sleep"):
            out = scheduler._burst_send(self.cfg, object(), 2.0, commands, gap=0)
        return out, reveal

    def test_capture_failure_retries_after_reveal_then_continues(self):
        calls = []

        def fake_type(cfg, win, scale, text, raise_app=True):
            calls.append(text)
            if text == "boss#q" and calls.count("boss#q") == 1:
                raise capture.CaptureError("截图失败：could not create image from window")
            return {"verified": True, "win": win}

        out, reveal = self._run(fake_type, ["boss#e", "boss#q", "boss#a"])
        self.assertEqual([o["ok"] for o in out], [True, True, True])
        self.assertEqual(calls, ["boss#e", "boss#q", "boss#q", "boss#a"])
        self.assertTrue(reveal.called)

    def test_persistent_failure_does_not_block_remaining_skills(self):
        def fake_type(cfg, win, scale, text, raise_app=True):
            if text == "boss#w":
                raise capture.CaptureError("截图失败：could not create image from window")
            return {"verified": True, "win": win}

        out, _ = self._run(fake_type, ["boss#w", "boss#a"])
        self.assertFalse(out[0]["ok"])
        self.assertIn("截图失败", out[0]["why"])
        self.assertTrue(out[1]["ok"])


class TestMissionBusyGate(unittest.TestCase):
    """排位让路：秘境线程最近还在发指令时算「不空闲」（用户 2026-12-16）。"""

    def _cfg(self, td):
        from types import SimpleNamespace

        return SimpleNamespace(state_dir=td, paiwei={})

    def _write(self, td, ts):
        os.makedirs(os.path.join(td, "logs"), exist_ok=True)
        path = os.path.join(td, "logs", time.strftime("%Y%m%d") + ".jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": ts, "event": "mission", "detail": "已发送：秘境"},
                                ensure_ascii=False) + "\n")

    def test_busy_when_mission_spoke_recently(self):
        with tempfile.TemporaryDirectory() as td:
            self._write(td, time.strftime("%Y-%m-%dT%H:%M:%S"))
            self.assertTrue(scheduler._mission_recent_busy(self._cfg(td)))

    def test_idle_after_mission_quiet(self):
        with tempfile.TemporaryDirectory() as td:
            old = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 300))
            self._write(td, old)
            self.assertFalse(scheduler._mission_recent_busy(self._cfg(td)))

    def test_idle_without_log(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertFalse(scheduler._mission_recent_busy(self._cfg(td)))


class TestDualFinishFallback(unittest.TestCase):
    """2026-12-17 用户（Windows 端）：打怪 8/8、合欢 5/5 做完却不切双修。

    两个卡死点：①「状态」回执读不出就整轮跳过，收尾分支永远走不到；
    ②满额后残留的 hehuan_boss_alive 让 _dd_hehuan_done 永远 False。这里锁住兜底。
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="dual_fallback_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML)
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _seed(self, phase="dungeon", elapsed=600, daguai=8, hehuan=5,
              hehuan_fired=0, boss_alive=False):
        now = time.time()
        self.state.data["dual_dungeon"] = {"phase": phase,
                                           "started_at": now - elapsed,
                                           "changed_at": 0}
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        daily = self.state.data.setdefault("daily_tasks", {})
        daily.setdefault("daguai", {})[day] = daguai
        daily.setdefault("hehuan_mozhu", {})[day] = hehuan_fired
        self.state.data["hehuan_day"] = {"date": day, "summons": hehuan}
        if boss_alive:
            self.state.data["hehuan_boss_alive"] = day
        self.state.save()

    def _run(self, query_replies=()):
        task = next(t for t in self.cfg.tasks if t["name"] == "dungeon_close")
        sent = []

        def fake_send(cfg, win, scale, text, wait=1.5):
            sent.append(text)
            return {"command": text, "ok": True, "verified": "ocr"}

        replies = iter(query_replies)

        def fake_query(cfg, win, scale, text, accept, timeout=30,
                       changed=True, attempts=2, **kw):
            try:
                return next(replies)
            except StopIteration:
                return ""

        with mock.patch.object(scheduler, "prepare", return_value=(object(), object(), 2.0)), \
             mock.patch("wxmacro.scheduler.safety.verify_target",
                        return_value={"matched": "部落4~15本①群", "title_text": "x"}), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(scheduler, "_send_plain", side_effect=fake_send), \
             mock.patch.object(scheduler, "_query_reply", side_effect=fake_query), \
             mock.patch.object(scheduler, "_peek_reply", return_value=""), \
             mock.patch.object(scheduler, "_pre_sky_block", return_value=""), \
             mock.patch.object(scheduler, "_burst_send", return_value=[]), \
             mock.patch.object(scheduler, "snapshot", return_value="shot.png"):
            out = scheduler.execute_task(self.cfg, self.state, task, True)
        return out, sent

    def test_status_unreadable_finishes_when_tasks_done(self):
        # 「状态」读不出 + 打怪/合欢都做完 + 本地记录在副本 → 仍要结束副本切双修
        self._seed()
        out, sent = self._run(query_replies=("",))
        self.assertEqual(out["status"], "sent")
        self.assertEqual(sent, ["结束副本", "双修"])
        self.assertTrue(self.state.data["dual_dungeon"]["waiting_dual"])
        self.assertIn("状态", out["why"])

    def test_status_unreadable_skips_when_tasks_left(self):
        self._seed(daguai=6)
        out, sent = self._run(query_replies=("",))
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(sent, [])

    def test_status_unreadable_fallback_throttled(self):
        self._seed()
        self._run(query_replies=("",))
        out, sent = self._run(query_replies=("",))
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(sent, [])
        self.assertIn("已补发过", out["why"])

    def test_stale_alive_flag_cleared_when_hehuan_exhausted(self):
        # 满额后残留的待打标记 + 合欢任务今日已到达触发上限 → 标记失效，副本正常收尾
        self._seed(hehuan_fired=5, boss_alive=True)
        self.assertTrue(scheduler._dd_hehuan_done(self.cfg, self.state))
        self.assertNotIn("hehuan_boss_alive", self.state.data)
        out, sent = self._run(query_replies=(STATUS_DUNGEON_SHORT,))
        self.assertEqual(sent, ["结束副本", "双修"])

    def test_stale_alive_flag_still_blocks_when_hehuan_can_run(self):
        # 合欢任务今天还会被派发（触发次数没用完）→ 仍要先把 boss 打掉
        self._seed(hehuan_fired=2, boss_alive=True)
        self.assertFalse(scheduler._dd_hehuan_done(self.cfg, self.state))
        out, sent = self._run(query_replies=(STATUS_DUNGEON_SHORT,))
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(sent, [])


class TestReplyHaltTail(unittest.TestCase):
    """回复停机可回看多段 @（2026-12-17 飞升台：群里插话把游戏回执挤上去）。"""

    BLOB = ("飞升台#a 黑神话星辰 @龙霸天 x本场飞升台已结束,周五可【领取飞升台奖励】"
            " 路人甲 @龙霸天 有人吗")

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="halt_tail_")
        self.cfg_path = os.path.join(self.dir, "config.yaml")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            fh.write(YAML + "\n")
        self.cfg = Config.load(self.cfg_path)
        self.state = safety.State(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _task(self, **extra):
        task = {"name": "feisheng_a", "halt_on": ["本场飞升台已结束"]}
        task.update(extra)
        return task

    def test_default_only_last_segment(self):
        # 默认只看最后一条 @ 回复：被插话盖住就认不到（旧行为回归保护）
        self.assertIsNone(scheduler.apply_reply_halt(
            self.cfg, self.state, self._task(), self.BLOB))

    def test_halt_tail_scans_back(self):
        hit = scheduler.apply_reply_halt(
            self.cfg, self.state, self._task(halt_tail=3), self.BLOB)
        self.assertEqual(hit, "本场飞升台已结束")
        self.assertEqual(self.state.data["task_halt"]["feisheng_a"],
                         time.strftime("%Y-%m-%d"))


class TestClippedReplyScroll(unittest.TestCase):
    """2026-12-19：Windows 小窗口里长面板回复顶部被滚出可视区，OCR 只剩页脚按钮行，
    读回复超过阈值仍没命中 accept 时滚轮往上翻再 OCR 一次，读完滚回底部。"""

    class _L:
        def __init__(self, text, x=10, w=200, confidence=0.9):
            self.text = text
            self.x = x
            self.w = w
            self.confidence = confidence

    def test_query_reply_scrolls_up_and_restores(self):
        from wxmacro import act
        cfg = mock.Mock(raw={"mission": {"reply_mentions": ["@好运气"]}},
                        region=lambda name: (0.25, 0.055, 1.0, 0.83))
        win = mock.Mock(x=0.0, y=0.0, width=1080, height=790)
        footer = [self._L("【提交任务】【放弃任务】【前往#编号】【探索地点】【离开秘境】58")]
        full = [self._L("@好运气"), self._L("巫界秘境"), self._L("界域:巫界·蛮荒巫域"),
                self._L("地点:【巫王墓】(17)"), self._L("本地探索:0/3")]
        seq = iter([[], footer, full])
        with mock.patch.object(scheduler, "CLIPPED_SCROLL_AFTER", 0.0), \
             mock.patch.object(scheduler, "_guard_chat"), \
             mock.patch.object(scheduler, "_note_group_reply"), \
             mock.patch.object(scheduler, "_stopped", return_value=False), \
             mock.patch.object(scheduler.time, "sleep"), \
             mock.patch.object(capture, "capture", return_value=object()), \
             mock.patch.object(capture, "crop_ratio", side_effect=lambda img, r: img), \
             mock.patch.object(capture, "pixel_scale", return_value=1.0), \
             mock.patch.object(capture, "size_of", return_value=(1080, 790)), \
             mock.patch.object(scheduler.ocr, "recognize",
                               side_effect=lambda *a, **k: next(seq, footer)), \
             mock.patch.object(act, "type_into_composer", return_value={"verified": "ocr"}), \
             mock.patch.object(act, "confirm_sent", return_value={"ok": True}), \
             mock.patch.object(act, "scroll_at") as scroll:
            blob = scheduler._query_reply(cfg, win, 1.0, "秘境",
                                          accept=lambda b: "本地探索" in b,
                                          timeout=5, changed=True)
        self.assertIn("本地探索", blob)
        self.assertEqual(scroll.call_args_list[0].args[2], scheduler.CLIPPED_SCROLL_UP)
        self.assertEqual(scroll.call_args_list[1].args[2], -scheduler.CLIPPED_SCROLL_DOWN)


if __name__ == "__main__":
    unittest.main(verbosity=2)
