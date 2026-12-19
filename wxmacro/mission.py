"""秘境任务自动化：探索地点、找传送阵、挑战镇魂 BOSS。

基于「每步先查状态」的自愈式循环：先发【秘境】拿当前地点/探索次数/
是否在战斗，再决定下一步动作。回复解析全部走 OCR 归一化文本的关键词，
不做精确匹配；群里其他玩家的消息会把我的回复顶出屏幕，所以任何关键
决策都以【秘境】状态查询为准，错过了事件也只浪费一条指令。
"""

import collections
import json
import os
import re
import threading
import time
from collections import deque
from datetime import datetime

from . import act, capture, ocr, safety, scheduler

# ---- 纯文本解析（可单测，输入均为 ocr.normalize 后的文本） ----

RE_LOCATION = re.compile(r"(?:当前位置|地点)[:：]?【(.+?)】[（(](\d+)[）)]")
RE_EXPLORES = re.compile(r"本地探索[:：]?(\d+)/(\d+)")
# 分母被 OCR 吃掉时仍能读出「已探索 n 次」，统一按固定 3 次门槛判断。
RE_EXPLORES_N = re.compile(r"本地探索[:：]?(\d+)(?:/\d+)?")
# 2026-12-05 用户：每个地点强制探索 3 次才允许换点；探尽回执等效完成 3 次。
REQUIRED_EXPLORES = 3
RE_LEFT = re.compile(r"还剩(\d+)分(\d+)秒")
RE_ETA = re.compile(r"预计到达[:：](\d+)[:：](\d+)")
# 归一化去空格后「距离68 4分46秒」会粘连成「距离684分46秒」，
# 距离必须回退到「后面是完整的 X分Y秒 或行尾」的那一段
RE_MAP = re.compile(r"(\d{1,2})\s*【(.+?)】\s*距离\s*(\d+)(?=[\dA-Za-z？]{1,3}分[\dA-Za-z？]{1,3}秒|$)")
RE_TODAY = re.compile(r"(\d{1,2})[.．、][^【]{0,10}?【探索(\d)次")
RE_REMAIN = re.compile(r"敌方剩余[:：]\s*([0-9OolISBZ？]+)")
RE_TASK = re.compile(r"[（(](\d+)/(\d+)[）)]")

# 白名单：秘境任务只用这些指令，宁缺勿滥。
# 进入秘境支持界域全名（太古龙界/九尾妖界，用户 2026-11-20 六个界轮换）；
# 买通行令指令由 config mission.buy_pass_command 动态放行（见 _type）
SAFE_RE = re.compile(
    r"^(秘境|技能|状态|回血|骑乘#1|探索地点|搜索资源|进入传送阵|放弃传送阵|提交任务|提交物品|接受任务|秘境试炼"
    r"|离开秘境|秘境地图|秘境返程|今日秘境(?:收益|\s*#?\s*[神佛道巫妖龙]界)"
    r"|前往#\d{1,2}|进入秘境#[神佛道巫妖龙太古尾九]{1,6}界"
    r"|挑战镇魂#\d{1,2}|秘境#[aqwe]|秘境逃跑|升级阵法#\d{1,2}"
    r"|刻画#(?:[1-9]|10)#(?:生门|开门|乾|兑|离|震|巽|坎|艮|坤))$"
)

# 秘境战斗与世界boss同款：a=神威斩(无CD) q=天帝之怒 w=神恩浩荡 e=天道裁决，
# 面板上带数字的技能也能放（数字是技能数值不是冷却，用户 2026-11-20 核实）。
# 用户 2026-11-25：秘境与世界boss冷却共用（同一组技能），池子由 scheduler 统一
# 维护在 .wxmacro/skill_cd_shared.json；放空（CD 中）也写进这个共用池，跨战斗
# 和世界boss都避开，不再用 mission.json 里各自为政的 skill_cast。
SKILL_ORDER = ("a", "q", "w", "e")  # 全部就绪时按 a/q/w/e 顺序出手
SKILL_CD_SEC = 600  # 保留给旧配置/兼容；实际冷却时长以共用池 worldboss.skill_cd_sec 为准

# ---- 当日界域台账（用户 2026-11-21）----
# 指令大全：每界每天仅可手动进入一次（当日已扫/已进过的界不可再进）。
# 旧逻辑不记进过哪些界、也不验证「进入秘境#X」的回复，今天妖界已进过时
# 就会不断「今日秘境妖界 → 秘境 → 背包 → 进入秘境#九尾妖界」死循环刷屏。
# 现在把「今日已进入 / 今日进不去」的界按日期记进 mission.json：
# 进入成功才记，失败/不在该界就跳过该界，全满或连续失败即停机，次日 0 点自动重置。
REALM_UNAVAILABLE = (
    "当前不在该界", "不在该界", "今日已进", "已进过", "不可再进",
    "今日已扫", "无法重复进入", "当天已进过",
)
# 只有明确表示「该界今天已进过 / 不可再进」的回复，才能把界域记入今日 blocked。
# 状态页（双修中 / 入副本探索中）、位置反馈（当前不在该界）都不算今日拒绝——
# 2026-12-16：进入神界/巫界时读到屏幕残留的「双修中/副本探索中」状态页，被
# 误判成失败并标记 blocked，凑齐 6 界就假报「今日全部做完」。收窄到下面这些
# 硬拒绝词，没命中就只走自愈重试，不污染今天的界域台账。
REALM_DAILY_REFUSED = (
    "今日已进", "已进过", "不可再进", "当天已进过", "无法重复进入", "今日已扫",
)
# 角色状态页（非秘境进入回执）：机器人没回「进入秘境」时，消息区残留的这类
# 页面会被 orphan-fallback 当成回复收下。绝不能当进入结果，更不能据此拉黑界域。
STATUS_PAGE_HINTS = (
    "我的状态", "双修中", "入副本", "副本探索中", "持续时长", "当前血量",
)
ENTER_FAIL_MARKERS = (
    "不足", "没有", "失败", "无法", "不在秘境", "已进过", "不可再进", "今日已",
    "请先", "需要",
)
ENTER_OK_MARKERS = ("界域", "地点", "本地探索", "落地", "当前位置", "已消耗", "消耗1张", "进入成功", "已进入")

# 升级阵法回复页脚固定带「基础/稀有:进入秘境#界名 镇魂:传送阵挑战或扫荡」，
# 里面有「材料不足」「进入秘境」等字样。旧逻辑被 _accept_enter 收下后又被
# classify_enter_reply 判成「进入失败」，写错误日志、污染界域台账（2026-11-22 事故）。
# 命中这些页脚特征即判为阵法回复，绝不参与进入判定。
ZHENFA_REPLY_HINTS = (
    "基础/稀有", "基础／稀有", "镇魂:传送阵", "镇魂：传送阵",
    "传送阵挑战或扫荡", "升级阵法",
)


def _is_zhenfa_reply(b):
    s = ocr.normalize(b or "")
    return any(k in s for k in ZHENFA_REPLY_HINTS)


def classify_enter_reply(b):
    """「进入秘境#X」回复 → (是否确认进入成功, 原因)。

    严格判定：宁可停手也不能把别的活动回复（西行履历等）当成进入成功，
    否则会像 22:12 那样误判后反复重进、反复刷「秘境」。
    """
    s = ocr.normalize(b or "")
    if not s:
        return False, "回复读不到"
    if _is_zhenfa_reply(s):
        return False, "回复是升级阵法页脚（串台）"
    if any(k in s for k in ENTER_FAIL_MARKERS):
        return False, "回复含失败/不可再进提示"
    if any(k in s for k in ENTER_OK_MARKERS):
        return True, ""
    return False, "回复不像进入成功"


def pick_skill(ready):
    for key in SKILL_ORDER:
        if ready.get(key):
            return key
    return "a"

_DIGIT_FIX = {"O": "0", "o": "0", "l": "1", "I": "1", "S": "5", "B": "8", "Z": "2", "？": "7"}


# 机器人回复经常晚到（10s+），send_wait 会把上一条指令的回复错配给
# 下一条查询。给每条指令配"回复内容过滤器"，只认内容对得上的回复。
def _accept_any(b):
    return True


def _accept_status(b):
    # 2026-12-02 用户：「❌ 秘境战斗未结束。发送【秘境#a/q/w/e】出手」也算有效状态，
    # 含义是战斗还在继续、必须继续发技能，不能当无回复空等。
    # 2026-12-19：裸「地点」会被面板页脚「【探索地点】」命中（长回复顶部被滚出可视区时
    # 只剩页脚 → accept 误判成有效状态 → 解析全空 →「状态回复未识别」）。地点必须带冒号。
    return bool(re.search(r"地点[：:]", b)) or any(k in b for k in (
        "界域", "战斗进行中", "秘境战斗未结束", "任务已完成", "发现资源",
        "途中", "预计到达", "敌方剩余", "镇魂之战", "没有可提交", "本地探索",
        "气血", "不在秘境",
    ))


RE_MAP_ENTRY = re.compile(r"\d{1,2}\s*【")


def _accept_map(b):
    # 状态回复的页脚也会出现「回复【秘境地图】查看可到达地点」，
    # 只有带编号地点列表（如 02【龙渊】）的才是真地图回复
    return RE_MAP_ENTRY.search(b) is not None


def _accept_today(b):
    # 必须带「1.天门【探索3次】」式编号列表才认；赶路等状态回复里也有
    # 「秘境」「探索」字样，会抢在真正的今日秘境回复前被误收
    return RE_TODAY.search(b) is not None


def _accept_gain(b):
    """「今日秘境收益」的回复：带「收益」字样才算。

    状态页（地点/本地探索）和今日秘境列表都不能当收益收下，否则会把收益
    数值写成 0 或把上一条回复的文本存进 gain。
    """
    if "本地探索" in b or RE_TODAY.search(b):
        return False
    return "收益" in b or ("今日" in b and ("获得" in b or "累计" in b))


def _accept_enter(b):
    """「进入秘境#X」的回复：界域状态页 / 坐骑提示 / 各种拒绝理由。

    过闸后还要过 classify_enter_reply，防止别的活动回复（西行履历、
    世界 boss 等）被当成「已进入」。
    """
    if _is_zhenfa_reply(b):
        return False   # 阵法页脚含「不足/进入秘境」，绝不能当进入回复收下
    if _is_role_status_page(b):
        return False   # 双修中 / 入副本探索中等状态页是串台，不是进入回执
    return any(k in b for k in (
        "界域", "地点", "本地探索", "进入秘境", "坐骑", "通行令", "落地",
        "不在秘境", "不足", "无法", "失败", "已进", "进过", "不可再进", "消耗",
    ))


def _accept_explore(b):
    return any(k in b for k in (
        "探索", "遭遇", "灵材", "传送阵", "宝箱", "商人", "新任务", "寻常", "妖兽", "资源", "获得",
        # 2026-11-23 用户：「此地已经被你反复搜寻，暂时没有新的发现」= 此地已探尽，
        # 该换地点了。以前这句不在关键词里，被当成「没回复」→ 原地反复发「探索地点」死循环。
        "反复搜寻", "没有新的发现",
    ))


def _accept_resource(b):
    return "搜索资源" in b or "获得" in b


def _accept_battle(b):
    # 2026-12-01 用户：「❌ 秘境战斗未结束。发送【秘境#a/q/w/e】出手，或【秘境逃跑】」
    # 也是战斗回执（战斗还在继续、游戏催你出手），必须接受并交给 fight 继续放技能；
    # 旧逻辑不认它 → send_wait 超时 → 连算 3 次 miss → 静默 2 分钟，秘境技能停发。
    if "秘境战斗未结束" in b or "请先完成秘境" in b:
        return True
    return any(k in b for k in ("造成", "敌方剩余", "战斗胜利", "你击败了", "倒下了", "镇魂之战", "气血", "反击"))


# 2026-11-27 用户截图：挑战失败、气血 0、被传送回【魔翠谷】之后，旧逻辑把战败
# 回执当成普通战斗文本（里面也有「造成 26747 点伤害」「敌方剩余 88237」），
# 继续一条条发「秘境#a」；主循环又从状态页读到「战斗进行中」反复进 fight，
# 三分钟连发十几条。战败必须先认出来、立刻停手。
RE_BATTLE_DEAD = re.compile(r"(?:挑战失败|你已阵亡|气血[：:]\s*0(?!\d)|被传送回)")


def _battle_dead(b):
    """战斗回执是否表示我方气血归零（挑战失败 / 气血：0 / 被传送回）。"""
    if not b:
        return False
    return bool(RE_BATTLE_DEAD.search(b.replace(" ", "")))


RE_BATTLE_REALM_HP = re.compile(r"秘境气血[：:]\s*(\d+)(?:[/／](\d+))?")


def _battle_realm_hp(b):
    """战斗回执里的秘境气血：返回（当前，上限或 None）。"""
    m = RE_BATTLE_REALM_HP.search((b or "").replace(" ", ""))
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)) if m.group(2) else None


def _accept_heal(b):
    """「回血」回执：回血成功 / 血量已满 / 技能冷却中 都算读到了。"""
    return any(k in b for k in ("回血", "血量", "气血", "技能冷却", "冷却"))


def _accept_skill(b):
    # 技能面板：技能名紧跟「可用」，或在冷却计数（如 100/338）
    return "技能" in b and ("可用" in b or "/" in b)


def _accept_hp(b):
    # 「状态」回复里的血量行（生命/血量/气血 x/y）
    return "血" in b or "生命" in b


def _accept_hall(b):
    return "镇魂" in b or "传送阵" in b


def _is_status_page(b):
    """秘境状态页样貌：页脚常驻【提交任务】【任务已完成】等字样，会把
    迟到的状态页误当成指令回执（2026-11-29 用户截图：每 30 秒重复提交）。"""
    return any(k in b for k in ("本地探索", "【探索地点】", "【秘境地图】",
                                "坐骑速度", "【前往#编号】"))


# 2026-12-19 巫界秘境新排版（🗺️ 巫界秘境 / 界域：巫界 · 蛮荒巫域·上古祭天 /
# 地点：【天雷古道】（18）★★★★☆ / 本地探索：3/3 / 任务行 / 空行 / 页脚）比旧版高：
# Windows 小窗口里底部「本地探索:3/3」可见、顶部「地点：【…】(18)」被顶出可视区，
# accept 因命中「本地探索」提前放行 → 解析不出地点 → 卡在「状态回复未识别」。
# 这类被裁断的面板要滚动补读再把上下两段拼起来。
_STATUS_PAGE_MARKS = ("本地探索", "坐骑速度", "秘境地图", "前往#编号", "界域")
# 不一定带完整面板字段、但本身就能处理的有效回复（战斗/赶路/事件等）
_STATUS_SELF_CONTAINED = (
    "不在秘境", "战斗进行中", "秘境战斗未结束", "遭遇", "敌方剩余",
    "途中不能探索", "预计到达", "发现资源", "传送阵", "遇见故人",
    "任务已完成", "没有可提交", "上交", "秘境试炼", "可接", "新任务",
    "镇魂之战",
)


def status_page_incomplete(b):
    """秘境状态页被窗口截断（有面板特征，但地点或本地探索缺一项）→ True。"""
    s = ocr.normalize(b or "")
    if not s:
        return False
    if parse_location(s) and parse_explores(s) is not None:
        return False
    if any(k in s for k in _STATUS_SELF_CONTAINED):
        return False
    return any(k in s for k in _STATUS_PAGE_MARKS) or bool(re.search(r"地点[：:]", s))


def _is_role_status_page(b):
    """角色状态页（双修中 / 入副本探索中等），不是秘境指令回执。

    机器人没回「进入秘境」时，消息区残留的这类状态页会被 orphan-fallback
    当成回复收下。绝不能当进入结果，更不能据此把界域标记成今日不可再进——
    否则「没做完」会被凑齐 6 界、误报成「全部做完」（2026-12-16 神界/巫界事故）。
    注意与 _is_status_page 区分：后者用于提交任务判定，关键词含「本地探索」，
    会误拦进入成功回复，故进入判定单独用本函数。
    """
    s = ocr.normalize(b or "")
    return any(k in s for k in STATUS_PAGE_HINTS)


def _accept_submit(b):
    """「提交任务」回执：任务完成/获得奖励/材料不足都算收到；
    状态页样貌的不算（页脚带【提交任务】会误命中）。"""
    if _is_status_page(b):
        return False
    submit_hint = any(k in b for k in (
        "任务完成", "没有可提交", "提交任务", "提交物品", "上交", "材料不足", "奖励"))
    battle_hint = any(k in b for k in (
        "造成", "点伤害", "敌方剩余", "战斗胜利", "你击败了", "倒下了", "镇魂之战", "反击"))
    if battle_hint and not submit_hint:
        return False
    return any(k in b for k in ("任务", "提交", "奖励", "获得", "不足", "物品", "上交"))


def _accept_travel(b):
    if any(k in b for k in ("无法", "不可", "不在", "失败")):
        return False
    return any(k in b for k in ("正在路上", "预计到达", "出发", "途中"))


# 「背包#秘境」按名称关键字列出背包物品。买令前必须先确认背包里还有没有通行令：
# 2026-11-21 用户发现一天买了 2 张还在买，就是因为没查背包、且把并发的
# 「个人西行履历」错当成买令回复。读不出来一律停手，绝不猜「没有」。
# 背包列表实测格式（2026-11-19 截图）：「[102] 秘境通行令 (1)」+「背包已使用 92/210」，
# 数量写在括号里；买令回执则是「秘境通行令x1(背包#102)」。两种都要认。
#
# 2026-11-22 事故：没有通行令时「背包#秘境」回的是不在秘境的提示
# 「你当前不在秘境中。金币商店购买【秘境通行令】（1000万）…」，
# 旧正则把价格 1000 当成持有量 → 跳过购买 → 直接进秘境 → 进不去 → 连错 4 轮停机。
# 现在价格数字（后面跟 万/金/元…）不算持有量，且带着「怎么买」提示时判为 0 张。
RE_PASS_COUNT = re.compile(r"通行令[^0-9]{0,4}(?:[x×*]\s*|\(\s*)(\d{1,4})")
RE_BAG_SLOT = re.compile(r"\[\d+\]")
# 数字紧跟这些字就是价格（1000万 / 1000金币），不是持有量
PRICE_TAIL = "万金元银铜两"
# 读不出持有量、但回复在讲「去哪买/多少钱」→ 手上没有令
PASS_PRICE_HINTS = ("万金币", "万）", "万)", "1000万", "金币商店", "商店购买",
                    "可购买", "售价", "价格", "消耗1张")


def _pass_count(s):
    """背包回复里的通行令持有量；价格（1000万）与离谱大数都不算，读不出返回 None。"""
    for m in RE_PASS_COUNT.finditer(s):
        n = int(m.group(1))
        tail = s[m.end():m.end() + 1]
        if tail and tail in PRICE_TAIL:
            continue          # 「通行令x1000万金币」是价格
        if n > 99:
            continue          # 一次只买 1 张，两位数以上不可能是持有量
        return n
    return None


def parse_bag_pass(blob):
    """背包回复 → 秘境通行令持有数；None = 读不出来（必须停手，不能猜）。"""
    s = ocr.normalize(blob or "")
    if not s:
        return None
    # 只认背包类回复，挡掉同时段其他活动的回复（西行履历/世界boss 等）
    if not any(k in s for k in ("背包", "通行令", "未找到", "暂无", "物品")):
        return None
    if "通行令" in s:
        if any(k in s for k in ("没有秘境通行令", "未找到秘境通行令", "无秘境通行令",
                                "通行令x0", "通行令×0", "通行令*0", "通行令(0)")):
            return 0
        n = _pass_count(s)
        if n is not None:
            return n
        # 名称出现但读不出数量：讲「金币商店购买/1000万」说明手上没有令，
        # 按 0 张交给买令流程（用户 2026-11-22：没令就 金币购买#33 再进）；
        # 否则仍按「至少 1 张」保守处理，宁可不买也绝不重复买
        if any(k in s for k in PASS_PRICE_HINTS):
            return 0
        return 1
    # 2026-12-13 用户实测：「背包#秘境」没令时回
    # 「背包中没有名称含「秘境」的物品」——旧逻辑只认「未找到/暂无」，
    # 这句读成 None（读不出）→ 直接停手不买，用户要求这种就买 1 张令。
    if any(k in s for k in ("没有名称含", "没有名称包含", "无名称含", "不含名称")):
        return 0
    if any(k in s for k in ("未找到", "暂无", "没有找到", "背包为空", "无物品")):
        return 0
    # 完整背包列表（带 [编号] 或「背包已使用 x/y」页脚）里没有通行令 → 确实缺令
    if "背包已使用" in s or RE_BAG_SLOT.search(s):
        return 0
    return None


PASS_SHORT_MARKERS = (
    "通行令不足", "没有通行令", "无通行令", "缺少通行令", "需要通行令",
    "请先购买", "购买通行令", "通行令不够", "携带通行令", "消耗通行令",
)
# 2026-11-22 事故日志（mission.log 3019/3032）里的真实回复是
# 「@sky需要【秘境通行令】(金币商店1000万)」：名称被【】包住，上面的连续
# 关键词一个都命中不了，只能靠「要去商店买 / 标价 1000万」的语义判断缺令。
PASS_NEED_HINTS = ("金币商店", "商店购买", "1000万", "请先购买", "需要【")
PASS_BOUGHT_HINTS = ("购买成功", "已获得", "获得:")


def is_pass_short(b):
    """「进入秘境#X」的回复是否在说「缺通行令」（该补买，而不是换界/停机）。"""
    s = ocr.normalize(b or "")
    if not s:
        return False
    if any(k in s for k in REALM_UNAVAILABLE):
        return False   # 今日已进过之类的拒绝，买令也没用，别白扣金币
    if any(k in s for k in PASS_BOUGHT_HINTS):
        return False   # 买令回执串台，绝不能再买一张
    if any(k in s for k in PASS_SHORT_MARKERS):
        return True
    return "通行令" in s and any(k in s for k in PASS_NEED_HINTS)


def _accept_bag(b):
    """只收能判断持有量的背包回复，避免下一条指令的回复串台。"""
    return parse_bag_pass(b) is not None


def _accept_buy_pass(b):
    """买令回复必须像「购买成功/通行令/金币不足」，别把别人的活动回执当成功。"""
    s = ocr.normalize(b)
    return any(k in s for k in ("购买成功", "通行令", "金币不足", "无法购买", "购买失败"))


# ---- 升级阵法：查「缺的材料在哪个秘境」（用户 2026-11-22）----
# 探索完一个界后发「升级阵法#N」，回复里会点名要去的界域（材料只在特定秘境出）。
# 只认六个界域名（含全名），不猜材料名——读不到就当没有需求，绝不乱改界域顺序。
RE_REALM_NAME = re.compile(r"(太古龙界|九尾妖界|神界|龙界|佛界|道界|巫界|妖界)")
FULL_TO_SHORT = {"太古龙界": "龙界", "九尾妖界": "妖界"}

# 2026-11-22 真实回复（用户贴的原文，_reply_block 是 "".join(normalize(行))，
# 换行已被吃掉，只能按「材料×需求(现有)」出现的位置切段）：
#   ❌ 材料不足：
#   虚空晶砂×90（现89）　→神界、道界
#   逆转符骨×15（现13）　→神界、道界
#   混沌灵石×15（现12）　→神界、道界
#   基础/稀有：进入秘境#界名　镇魂：传送阵挑战或扫荡
# 即：每种材料后面直接跟着「能在哪个界打到」，逐条映射后才能知道该去哪个界。
RE_NEED_ITEM = re.compile(r"([\u4e00-\u9fa5]+)[×x*](\d{1,4})\([^\d()]{0,3}(\d{1,4})\)")
# 材料名前可能粘着「材料不足/还差」之类的引导词，逐层剥掉
_ITEM_NOISE = ("材料不足", "材料", "不足", "缺少", "需要", "还需", "还差", "缺", "现有")
# 换行被 "".join 吃掉，上一行的「→神界、道界」会粘到下一个材料名前面，也要剥掉
_REALM_WORDS = ("太古龙界", "九尾妖界", "神界", "龙界", "佛界", "道界", "巫界", "妖界")


def _clean_material(name):
    s = name or ""
    for _ in range(8):
        before = s
        s = s.lstrip("　 、→>＝=:：/|」")
        for w in _REALM_WORDS:
            if s.startswith(w):
                s = s[len(w):]
        for pre in _ITEM_NOISE:
            if s.startswith(pre) and len(s) - len(pre) >= 2:
                s = s[len(pre):]
        if s == before:
            break
    return s[-6:]


def parse_zhenfa_needs(blob, realm_order):
    """「升级阵法#N」回复 → 缺料明细（每项带「去哪几个界打」）。

    返回 [{'material','need','have','short','realms','source'}]；
    读到界域名才算需求，读不到返回空列表（调用方保持原界域顺序）。
    """
    s = ocr.normalize(blob or "")
    prepared = []
    for m in RE_NEED_ITEM.finditer(s):
        name = _clean_material(m.group(1))
        if not name:
            continue
        # 材料名真实起点（剥掉前缀噪声后），下一段的界域归属到本段
        prepared.append((m, name, m.end(1) - len(name)))
    out = []
    for i, (m, name, _start) in enumerate(prepared):
        need, have = int(m.group(2)), int(m.group(3))
        end = prepared[i + 1][2] if i + 1 < len(prepared) else len(s)
        seg = s[m.end():end]
        found = {FULL_TO_SHORT.get(x, x) for x in RE_REALM_NAME.findall(seg)}
        realms = [r for r in realm_order if r in found]
        source = ""
        if not realms and ("传送阵" in seg or "扫荡" in seg):
            source = "传送阵"      # 镇魂类材料只在传送阵/扫荡出，去秘境没用
        out.append({"material": name, "need": need, "have": have,
                    "short": max(0, need - have), "realms": realms,
                    "source": source})
    return out


def merge_zhenfa_needs(items, realm_order):
    """多件阵法的缺料合并：同名材料需求累加、持有取最大、界域取并集。"""
    merged, order = {}, []
    for it in items or []:
        name = it.get("material")
        if not name:
            continue
        cur = merged.get(name)
        if cur is None:
            merged[name] = dict(it, realms=list(it.get("realms") or []), arrays=1)
            order.append(name)
            continue
        cur["arrays"] = int(cur.get("arrays") or 1) + 1
        cur["need"] += int(it.get("need") or 0)
        cur["have"] = max(int(cur.get("have") or 0), int(it.get("have") or 0))
        both = set(cur["realms"]) | set(it.get("realms") or [])
        cur["realms"] = [r for r in realm_order if r in both]
        cur["source"] = cur.get("source") or it.get("source") or ""
    for name in order:
        cur = merged[name]
        cur["short"] = max(0, int(cur["need"]) - int(cur["have"]))
    return [merged[n] for n in order]


def rank_zhenfa_realms(materials, realm_order):
    """按「该界能补的缺口总量」排序界域，缺口大的优先，同缺口按配置顺序。

    全都不缺料（或没读到界域）→ 返回空列表，调用方回退到原来的轮换顺序。
    """
    score = {}
    for it in materials or []:
        for r in it.get("realms") or []:
            score[r] = score.get(r, 0) + int(it.get("short") or 0)
    ranked = [r for r in realm_order if score.get(r, 0) > 0]
    ranked.sort(key=lambda r: -score[r])       # 稳定排序：同分保留配置顺序
    return ranked


def parse_zhenfa_realms(blob, realm_order):
    """「升级阵法#N」回复 → 提到的界域短名列表（按 realm_order 去重排序）。"""
    s = ocr.normalize(blob or "")
    found = set()
    for it in parse_zhenfa_needs(s, realm_order):
        found.update(it["realms"])
    if not found:
        for m in RE_REALM_NAME.finditer(s):
            found.add(FULL_TO_SHORT.get(m.group(1), m.group(1)))
    return [r for r in realm_order if r in found]


def _accept_zhenfa(b):
    """阵法升级回复：成功升级 / 材料不足 / 点名界域，都算有效回复。"""
    return any(k in b for k in ("阵", "不足", "缺", "材料", "成功", "升级"))


# ---- 镇魂/扫荡掉落：阵灵 + 金币（用户 2026-11-24「统计阵灵打了多少个」）----
# 真实战报（2026-11-24 07:xx OCR，脏字很多）：
#   @sky×镇魂之战胜利你施展【神威斩】,造成28381点伤害你击败了【长生古神】
#   获得:3金币×517,623万象阵灵×1
#   @skyx镇魂之战胜利你施展【神恩浩荡】,造成25862点伤害你击败了【玄武残魂】
#   获得:每金币x198,950玄武阵灵x
# OCR 会把「金币」读成「金市/金市/菌金币/每金币」，数字前的脏字一律不管；
# 阵灵后面的 ×1 偶尔读丢，按 1 计（战报固定掉 1 个）。
RE_ZHENHUN_WIN = re.compile(r"镇魂之战胜利")
RE_ZHENHUN_BOSS = re.compile(r"击败了【([^】]{2,12})】")
RE_DROP_GOLD = re.compile(r"(?:金币|金市)[×xX*＊]?\s*([\d,，]{2,12})")
RE_DROP_LING = re.compile(r"([\u4e00-\u9fa5]{2,6}阵灵)[×xX*＊]?\s*(\d{0,3})")
# 扫荡领取：「随机阵灵×8」一次多种独立抽
RE_SWEEP_LING = re.compile(r"随机阵灵[×xX*＊]?\s*(\d{1,3})")


def parse_zhenling_drops(blob):
    """战斗/扫荡回复 → 阵灵掉落列表 [{'boss','kind','n','gold'}]。

    只认「镇魂之战胜利」块（截到下一处胜利或 90 字），避免把指令说明里的
    「觉醒阵灵」当成掉落；扫荡的「随机阵灵×N」单独识别（无 boss）。
    读不到阵灵返回空列表——调用方据此不记账。
    """
    s = ocr.normalize(blob or "")
    if not s:
        return []
    out = []
    marks = [m.start() for m in RE_ZHENHUN_WIN.finditer(s)]
    for i, start in enumerate(marks):
        end = marks[i + 1] if i + 1 < len(marks) else min(len(s), start + 90)
        seg = s[start:end]
        boss_m = RE_ZHENHUN_BOSS.search(seg)
        boss = boss_m.group(1) if boss_m else ""
        gold_m = RE_DROP_GOLD.search(seg)
        gold = int(re.sub(r"[,，]", "", gold_m.group(1))) if gold_m else 0
        for kind, num in RE_DROP_LING.findall(seg):
            n = int(num) if num.isdigit() and int(num) > 0 else 1
            out.append({"boss": boss, "kind": kind, "n": n, "gold": gold})
            gold = 0        # 同一战报的金币只算给第一个阵灵
    if not out:
        m = RE_SWEEP_LING.search(s)
        if m:
            n = int(m.group(1))
            g = RE_DROP_GOLD.search(s)
            out.append({"boss": "", "kind": "随机阵灵", "n": n,
                        "gold": int(re.sub(r"[,，]", "", g.group(1))) if g else 0})
    return out


class MissionError(Exception):
    pass


def _num(s):
    s = "".join(_DIGIT_FIX.get(ch, ch) for ch in s)
    m = re.search(r"\d+", s)
    return int(m.group()) if m else None


def parse_location(b):
    m = RE_LOCATION.search(b)
    return (m.group(1), int(m.group(2))) if m else None


def parse_explores(b):
    """已探索次数；分母没读到时也认「本地探索:3」，别把整条状态丢掉。"""
    m = RE_EXPLORES.search(b) or RE_EXPLORES_N.search(b)
    return int(m.group(1)) if m else None


def parse_eta_minutes(b, now=None):
    m = RE_ETA.search(b)
    if not m:
        return None
    now = now or datetime.now()
    hh, mm = int(m.group(1)), int(m.group(2))
    mins = (hh - now.hour) * 60 + (mm - now.minute)
    if mins < 0:
        mins += 24 * 60
    return mins


def parse_travel_secs(b):
    m = RE_LEFT.search(b)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    eta = parse_eta_minutes(b)
    return eta * 60 if eta is not None else None


RE_ANY_LOC = re.compile(r"(\d{1,2})【(.+?)】")
# 界域只认「界域:太古龙界」「=====龙界秘境=====」这类锚定写法，
# 防止把「龙门」「神兵谷」之类地点名误判成界域；全名前缀（太古/九尾等）可选，
# 否则「界域:九尾妖界」会解析不出来，探测实际界域永远失败 → 反复刷「秘境」
RE_REALM = re.compile(r"(?:界域|={4,})[:：=]*(?:太古|万古|九尾|上古|洪荒)?([神佛道巫妖龙])[界域]")


def parse_map(b):
    """秘境地图 -> [(编号, 名称, 距离)]。

    地图有两种排版：单栏「01【龙门】距离80 5分36秒」能被 RE_MAP 带距离解析；
    两栏排版（右列是分秒/到达时间）OCR 排序后文本交错，距离读不出来，
    退回只取「编号【名称】」的宽松解析，距离未知按 999。
    """
    with_dist = [(int(n), name, int(d)) for n, name, d in RE_MAP.findall(b)]
    any_loc = [(int(n), name, 999) for n, name in RE_ANY_LOC.findall(b)]
    if len(with_dist) >= len(any_loc) and with_dist:
        return with_dist
    return any_loc


def parse_today(b):
    return {int(n): int(c) for n, c in RE_TODAY.findall(b)}


def parse_realm(b):
    m = RE_REALM.search(b)
    return m.group(1) + "界" if m else None


def _today_all_done(b, per=3):
    """今日秘境回复里所有点是否都探索满（全部⭐）：读到的点≥18 且每点都探索满 per 次。"""
    counts = parse_today(b)
    return len(counts) >= 18 and all(c >= per for c in counts.values())


def today_progress(b, per=3):
    """「今日秘境X」回复 → 探索程度：已探索点数 / 各点次数合计。

    用户 2026-11-23：查探索程度就用「今日秘境 巫界」。回复是
    「1.九黎寨【探索3次】2.龙渊【探索0次】…」20 行，per 是每个点每天
    能探索的次数（默认 3，对应当前点的「本地探索 x/3」）。
    读不到列表返回 None（调用方保留上一次的进度，别清零）。
    """
    counts = parse_today(b)
    if not counts:
        return None
    pts = len(counts)
    return {"points": pts,
            "done": sum(1 for c in counts.values() if c >= per),
            "explores": sum(counts.values()),
            "max_explores": pts * per}


# ---- 今日秘境收益（用户 2026-11-23 05:23 告知的查询指令）----
# 「今日秘境收益」的真实回复到写这段时还没有样本，所以只做宽松抽取：
# 带标签的数字（金币/经验）+「材料×N」清单。抽不到也把原文存下来给控制台看，
# 绝不因为解析不了就当成「没回复」再去重发（那才会刷屏）。
RE_GAIN_MONEY = re.compile(r"金币[:：]?\s*([\d,，]{1,12})\s*([万亿])?")
RE_GAIN_EXP = re.compile(r"经验[:：]?\s*([\d,，]{1,12})\s*([万亿])?")
RE_GAIN_ITEM = re.compile(r"([\u4e00-\u9fa5]{2,10})[×xX*]\s*(\d{1,6})")
_GAIN_UNIT = {"万": 10000, "亿": 100000000}


def _gain_num(digits, unit=""):
    s = re.sub(r"[,，]", "", digits or "")
    return int(s) * _GAIN_UNIT.get(unit or "", 1) if s.isdigit() else None


def parse_gain(blob):
    """「今日秘境收益」回复 → {raw, gold, exp, items}（读到多少算多少）。"""
    s = ocr.normalize(blob or "")
    out = {"raw": s[:600], "gold": None, "exp": None, "items": []}
    m = RE_GAIN_MONEY.search(s)
    if m:
        out["gold"] = _gain_num(m.group(1), m.group(2))
    m = RE_GAIN_EXP.search(s)
    if m:
        out["exp"] = _gain_num(m.group(1), m.group(2))
    out["items"] = [[n, int(c)] for n, c in RE_GAIN_ITEM.findall(s)][:20]
    return out


def gain_summary(info):
    """收益摘要（日志/控制台一行）：金币、经验、材料；都没有就给原文。"""
    parts = []
    if info.get("gold") is not None:
        parts.append("金币 %s" % format(info["gold"], ","))
    if info.get("exp") is not None:
        parts.append("经验 %s" % format(info["exp"], ","))
    items = info.get("items") or []
    if items:
        parts.append("材料 " + "、".join("%s×%d" % (n, c) for n, c in items[:6]))
    if parts:
        return "；".join(parts)
    return (info.get("raw") or "").strip()[:120] or "回复里没读到数字"


def parse_remain(b):
    m = RE_REMAIN.search(b)
    return _num(m.group(1)) if m else None


def parse_task_progress(b):
    """找「任务/×」语境里的 (当前/总数)，只有当前>=总数才返回。"""
    for m in RE_TASK.finditer(b):
        ctx = b[max(0, m.start() - 40): m.start()]
        if ("任务" in ctx or "×" in ctx or "x" in ctx) and int(m.group(1)) >= int(m.group(2)):
            return int(m.group(1)), int(m.group(2))
    return None


RE_TASK_PROGRESS = re.compile(r"任务进度[:：]\s*(\d{1,4})\s*/\s*(\d{1,4})")

# 2026-12-04 用户：超过 5 只怪的秘境击杀任务不做，直接发【秘境逃跑】放弃。
FLEE_KILL_TOTAL = 5
RE_BATTLE_CTX = ("造成", "敌方", "战斗", "遭遇", "倒下了", "守关")


def parse_big_kill_progress(b):
    """战斗回执里「任务进度 a/b」且 b>5、还没打完 → (a,b)，否则 None。"""
    s = b or ""
    if not any(k in s for k in RE_BATTLE_CTX):
        return None
    m = RE_TASK_PROGRESS.search(s)
    if not m:
        return None
    a, t = int(m.group(1)), int(m.group(2))
    return (a, t) if a < t and t > FLEE_KILL_TOTAL else None


def parse_task_progress_any(b):
    """任务进度（没完成也返回）：(当前, 总数)；没有进度返回 None。

    2026-12-02 用户：击杀类任务「任务进度：15/20」要一路打到够数，不能赢一场
    就退回主循环慢慢等。旧 parse_task_progress 只在 当前>=总数 时返回，
    这里要的是「还没打完」的进度。
    """
    s = b or ""
    m = RE_TASK_PROGRESS.search(s)
    if m:
        return int(m.group(1)), int(m.group(2))
    for m in RE_TASK.finditer(s):
        ctx = s[max(0, m.start() - 40): m.start()]
        if "任务" in ctx or "×" in ctx or "x" in ctx:
            return int(m.group(1)), int(m.group(2))
    return None


# ---- 采集类任务的「提示：前往【X】（NN），抵达后【搜索资源】」----
# 2026-12-02 用户面板（卡在【太白星君】采集天金砂 2/20）：
#   【太白星君】采集天金砂×20（2/20）
#   提示：前往【九尾湖】（02），抵达后【搜索资源】必得天金砂×18
# 旧逻辑只认「发现资源」才搜索，提示里的目的地没人跟，任务永远做不完。
RE_HINT_TRAVEL = re.compile(r"提示[:：]\s*前往【([^】]+)】[（(]\s*(\d{1,2})\s*[）)]")


def parse_task_travel_hint(blob):
    """采集任务的目的地提示 → {'place','no'}；没有提示返回 None。"""
    s = ocr.normalize(blob or "")
    m = RE_HINT_TRAVEL.search(s)
    if not m:
        return None
    return {"place": m.group(1), "no": int(m.group(2))}


# 2026-12-13 用户：「北冥寒珠」这类采集任务必须做，不能只顺路。
# 关键词同时覆盖奖励名（北冥寒珠）、NPC 名（龙渊采珠人）、材料名（玄冰晶），
# 状态页只显示其中任意一种都能识别。可用 config mission.must_gather 覆盖。
MUST_GATHER_DEFAULT = ("北冥寒珠", "龙渊采珠人", "玄冰晶")

# 2026-12-13 用户实测：「❌ 只能沿路线前往下一站」——不能跳着 前往#N。
# 拒绝回执里会带完整路线「…再回去路线1-2-6-7-3-5-9-…-8-4」，解析缓存后逐站走。
RE_ROUTE = re.compile(r"路线\s*[:：]?\s*(\d{1,2}(?:-\d{1,2})+)")


def parse_route(blob):
    """「路线1-2-6-…-4」→ [1,2,6,…,4]；没有返回 None。"""
    m = RE_ROUTE.search(blob or "")
    if not m:
        return None
    return [int(x) for x in m.group(1).split("-")]


# ---- 击杀类新任务（用户 2026-11-22：要打 4 只以上怪物的任务一律不接）----
# 真实回复样本（2026-11-22 07:38，群里机器人回执）：
#   你在【龙门】遇见了【雷兽猎人】「猎手要二十只雷兽的牙。」
#   任务:击杀妖兽x20(可接)完成奖励:3金币×1,000,000九霄雷珠x1【接受任务】接取...
# 状态页也会常驻「新任务:击杀妖兽x20」。只在「任务:/新任务:」描述块里取击杀数，
# 免得把「完成奖励:金币×1,000,000」或 NPC 台词「三十只」当成目标数量。
KILL_TASK_UNKNOWN = -1
KILL_WORDS = ("击杀", "讨伐", "消灭", "斩杀", "猎杀", "击败", "击退", "清剿")
RE_TASK_HEAD = re.compile(r"(?<!当前)(?:新任务|任务)[:：]")
RE_KILL_NUM = re.compile(
    r"(?:击杀|讨伐|消灭|斩杀|猎杀|击败|击退|清剿)"
    r"[^0-9一二三四五六七八九十x×*]{0,8}"
    r"[x×*]?([0-9OolISBZ？]{1,3}|[一二三四五六七八九十]{1,4})"
)
_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9}


def _task_count(s):
    """'20' / OCR 混淆的 '2O' / 中文 '二十'、'四' → int；读不出返回 None。"""
    s = "".join(_DIGIT_FIX.get(ch, ch) for ch in s)
    if s.isdigit():
        return int(s)
    if "十" in s:
        a, _, b = s.partition("十")
        if (not a or a in _CN_NUM) and (not b or b in _CN_NUM):
            return (_CN_NUM.get(a, 1) if a else 1) * 10 + (_CN_NUM.get(b, 0) if b else 0)
        return None
    return _CN_NUM.get(s)


def parse_kill_task(blob):
    """可接的击杀任务 → 需要打的怪物数。

    不是击杀任务返回 None；是击杀任务但数量读不出返回 KILL_TASK_UNKNOWN
    （OCR 抖动时宁可不接，也不能接了直接开战去打一二十只怪）。
    """
    s = ocr.normalize(blob or "")
    if not s:
        return None
    segs = []
    for m in RE_TASK_HEAD.finditer(s):
        seg = s[m.end(): m.end() + 80]
        seg = re.split(r"\(?可接\)?|完成奖励|奖励[:：]|接受任务|放弃任务|当前任务|新任务|【", seg)[0]
        segs.append(seg)
    if segs:
        task = "|".join(segs)
    elif "可接" in s and any(k in s for k in KILL_WORDS):
        # OCR 只截到后半段、丢了「任务:」头时，仍按可接击杀任务处理
        task = re.split(r"\(?可接\)?|完成奖励|接受任务|【", s[:120])[0]
    else:
        return None
    if not any(k in task for k in KILL_WORDS):
        return None
    m = RE_KILL_NUM.search(task)
    return _task_count(m.group(1)) if m else KILL_TASK_UNKNOWN


def parse_secret_trial_offer(blob):
    """「新任务:通过秘境试炼(可接)」→ True；当前任务/非试炼任务不算。"""
    s = ocr.normalize(blob or "")
    if "秘境试炼" not in s:
        return False
    for m in RE_TASK_HEAD.finditer(s):
        seg = s[m.end(): m.end() + 80]
        if "秘境试炼" in seg and "可接" in seg:
            return True
    # OCR 偶尔丢「新任务:」头：只要试炼附近出现「可接」且不是「当前任务」就算
    idx = s.find("秘境试炼")
    if idx >= 0 and "可接" in s[idx:idx + 40]:
        if "当前任务" not in s[max(0, idx - 40):idx]:
            return True
    return False


def parse_side_task_offer(blob):
    """「另遇【XX】…新任务:上交…」→ True（用户 2026-11-23 补识别）。

    探索/状态页刷出的支线任务（九黎祭司上交雷击木、天罡残魂、佛骨使者采集等）
    不带「(可接)」标记，旧的 _accept_offered_task 全部漏掉，落到「状态回复未识别」。
    状态页脚菜单常驻「【接受任务】」，所以必须锚定「另遇」+ 任务描述，
    不能只看菜单文字，否则每轮都会重发「接受任务」。
    """
    s = ocr.normalize(blob or "")
    if "另遇" not in s:
        return False
    return any(k in s for k in ("新任务", "新任", "接受任务", "上交", "采集"))


def parse_task_list_offer(blob):
    """新版「任务清单」里的可选任务 → 任务名；没有可接任务返回 None。

    2026-12-04 实机回复使用「任务#1可选／可选任务#1穿戴护腕」，
    不再带旧解析器认识的「新任务」或「可接」标记。
    """
    s = ocr.normalize(blob or "")
    if "任务清单" not in s or "可选" not in s:
        return None
    # 任务详述里的「可选穿戴护腕【NPC】」边界最清楚，优先使用。
    m = re.search(r"可选(?!任务#)([^【】@#]{1,20})【", s)
    if not m:
        m = re.search(r"可选任务#\d+([^【】@#]{1,20})", s)
    if not m:
        return None
    name = re.sub(r"^(?:可选)+", "", m.group(1))
    name = re.split(r"(?:按任务|任务清单|进行中任务|提交任务|探索地点|搜索资源)", name)[0]
    return name.strip(":：") or None


# ---- 上交材料类任务（用户 2026-11-26 秘境面板实测样本）----
# 【神兵使】上交百炼玄铁×30（0/30）
# 背包【百炼玄铁】95/30，发送【提交物品】上交；不够或不想做可【放弃任务】
# 用户要求「能做的任务都做掉」：背包够就自动发「提交物品」，不够不发「放弃任务」。
RE_TURNIN_NEED = re.compile(r"上交([^【】()\[\]×x*:：,;\s]{1,12})[×x*](\d{1,4})")
RE_TURNIN_BAG = re.compile(r"背包[【\[]?([^】\]\d\s,;:：]{1,12})[】\]]?(\d{1,6})/(\d{1,6})")


def parse_turnin_task(blob):
    """秘境「上交材料×N」面板 → {'item','need','have'}；不是上交任务返回 None。

    have 只取背包行里同名材料的持有量；OCR 常只截到任务行，读不到就给 None，
    调用方不提交、保留任务等下一轮，绝不按「没有」猜。
    """
    s = ocr.normalize(blob or "")
    if "上交" not in s:
        return None
    m = RE_TURNIN_NEED.search(s)
    if not m:
        return None
    need = _num(m.group(2))
    item = _clean_material(m.group(1))
    if not need or not item:
        return None
    out = {"item": item, "need": need, "have": None}
    for bm in RE_TURNIN_BAG.finditer(s):
        if _clean_material(bm.group(1)) == item:
            out["have"] = _num(bm.group(2))
            break
    return out


def parse_secret_trial_challenge(blob):
    """当前任务「通过秘境试炼(0/1)」→ True（用户 2026-11-23 要自动挑战）。

    只认「发送【秘境试炼】开始挑战」或「当前任务…秘境试炼(0/1)」；
    「新任务:通过秘境试炼(可接)」是待接任务，由 parse_secret_trial_offer 处理，
    这里不能抢，否则会发挑战而不是「接受任务」。
    """
    s = ocr.normalize(blob or "")
    if "秘境试炼" not in s:
        return False
    if "开始挑战" in s:
        return True
    m = re.search(r"当前任务[:：]?(.{0,60})", s)
    return bool(m and "秘境试炼" in m.group(1) and re.search(r"0\s*/\s*1", m.group(1)))


def has_win(b):
    return any(k in b for k in ("战斗胜利", "你击败了", "倒下了", "镇魂之战胜利"))


RE_CJK_CHAR = re.compile(r"[\u4e00-\u9fff]")
DEFAULT_MENTIONS = ("@sky",)        # 没配 reply_mentions 时按旧锚点挑块


def _mention_verdict(txt, mentions):
    """「@某人…」行 → ('mine' | 'other' | 'unknown', 称呼原文)。

    2026-11-23 17:15 实机事故：机器人给每个玩家都回「@<他的昵称>」，群里同时有
    「@好运气 神界秘境…」和「@龙霸天 ❌ 只能沿路线…」两块。旧逻辑只按「@ 开头」
    或「机器人昵称行」切块，根本不看 @ 的是谁 —— 我们自己那条还没到时，就把
    好运气那块神界面板读成自己的状态 → 「界域校正 → 神界」→ 之后整轮跑错界。

    判定：
      mine    —— 以配置的我的称呼开头（允许粘连内容：@sky需要【秘境通行令】）；
      other   —— @ 后面是完整中文名却不是我的 → 明确是别人的任务，必须丢掉；
      unknown —— @ 后的名字被 OCR 读成英文/数字（@8、@8ky），认不出是谁，
                 按老逻辑当自己的（宁可读到，也不要因为糊字全线读空）。
    """
    s = ocr.normalize(txt or "").lstrip()
    if not s.startswith("@"):
        return None, ""
    for n in mentions or ():
        want = ocr.normalize(n)
        if not want.startswith("@"):
            want = "@" + want
        # 2026-12-19（飞龙在天2）：同一个微信号在不同群的昵称可能差一个纯数字后缀
        # （@飞龙在天 / @飞龙在天2），两个方向都按本机认；带中文后缀的（@飞龙在天徒弟）仍是别人。
        cands = [want]
        base = re.sub(r"\d+$", "", want)
        if base != want and len(base) > 2:
            cands.append(base)
        for cand in cands:
            if not s.startswith(cand):
                continue
            rest = s[len(cand):]
            # 称呼后面紧跟英文时算别人（@龙霸天x）
            if rest and rest[0].isascii() and rest[0].isalpha():
                continue
            # 纯数字后缀视为同号另一个群昵称；数字后面再跟英文的仍是别人
            tail = re.sub(r"^\d+", "", rest) if rest[:1].isdigit() else rest
            if tail and tail[0].isascii() and tail[0].isalnum():
                continue
            # 整行只多出 1~4 个汉字（@飞龙在天徒弟）→ 别人的昵称；
            # 后面粘着游戏正文（@sky需要【秘境通行令】…）仍算本机
            if re.fullmatch(r"[\u4e00-\u9fff]{1,4}", tail.strip()):
                continue
            return "mine", want
    name = s[1:]
    if len(name) >= 2 and RE_CJK_CHAR.search(name):
        return "other", name
    return "unknown", name


def _reply_blocks(lines, mentions=None, from_names=None):
    """把消息区切成回复块：[{parts, owner, named, mention}]，owner 见 _mention_verdict。

    右侧（x > 0.55*宽）是自己发的指令气泡：既是块尾也是扫描终点，永不算回复。
    没配 reply_mentions 时用 DEFAULT_MENTIONS 判「谁是我」（只为挑块，不做剔除）。

    2026-12-01：左侧区域还有游戏发的事件卡（不是微信消息气泡、没有机器人昵称行、
    没有 @ 锚点），里面有界域/地点/探索次数/任务等核心状态（截图里的「九尾狐外秘境」
    「妖王城(10)」「本地探索:3/3」就是这种卡）。旧逻辑 cur=None 时直接跳过，导致
    卡片整块丢失 → reply_blob 为空 → 秘境流程瞎转。
    现在把 cur=None 的左侧孤立文字也收集成 owner="orphan" 的块，供上层 fallback。
    """
    w = max(((l.x + l.w) for l in lines), default=1) or 1
    left = 0.55 * w
    from_names = tuple(from_names or ())
    names = tuple(mentions or DEFAULT_MENTIONS)
    blocks = []
    cur = None
    orphan_parts = []
    for l in lines:
        if l.x > left:
            cur = None                      # 右侧气泡截断当前块
            # orphan 遇到右侧气泡也该断 —— 卡片和自己发的气泡在视觉上也不是同一块
            if orphan_parts:
                blocks.append({"parts": orphan_parts, "owner": "orphan",
                               "named": False, "mention": ""})
                orphan_parts = []
            continue
        txt = l.text.strip()
        if from_names and any(n in l.text for n in from_names):
            cur = {"parts": [], "owner": None, "named": True, "mention": ""}
            blocks.append(cur)
            # orphan 遇到新气泡块也断（先 orphan 块，再气泡块）
            if orphan_parts:
                blocks.append({"parts": orphan_parts, "owner": "orphan",
                               "named": False, "mention": ""})
                orphan_parts = []
            continue
        if txt.startswith("@"):
            verdict, name = _mention_verdict(txt, names)
            if cur is not None and cur["named"] and not cur["mention"]:
                # 昵称行下面紧跟的 @ 行是这一块的「@谁」，与旧逻辑一致不计入正文
                cur["mention"], cur["owner"] = txt, verdict
                continue
            cur = {"parts": [txt], "owner": verdict, "named": False, "mention": txt}
            blocks.append(cur)
            if orphan_parts:
                blocks.append({"parts": orphan_parts, "owner": "orphan",
                               "named": False, "mention": ""})
                orphan_parts = []
            continue
        if cur is not None:
            cur["parts"].append(l.text)
        else:
            # 左侧孤立文字行 —— 很可能是游戏事件卡
            orphan_parts.append(l.text)
    if orphan_parts:
        blocks.append({"parts": orphan_parts, "owner": "orphan",
                       "named": False, "mention": ""})
    return blocks


def _looks_like_reply(block):
    """块里至少有 2 个汉字或 1 个数字，才像游戏文本（挡掉标题栏的「<」「••」之类）。"""
    s = "".join(block["parts"])
    return len(RE_CJK_CHAR.findall(s)) >= 2 or any(ch.isdigit() for ch in s)


def _reply_block_info(lines, mentions=None, from_names=None):
    """(回复正文, 被跳过的别人的称呼)。第二个值只用于日志诊断。

    2026-12-01 重写 fallback 顺序：reply_from（机器人昵称子串匹配）比 reply_mentions
    （我的群昵称）更可靠 —— 因为机器人昵称是硬锚点（配置的 from_names 必须是独有的），
    而 reply_mentions 很容易配错或漏配（见之前的 @sky vs @龙霸天徒弟 king 问题）。

    识别优先级（从严格到宽松）：
      1) owner=mine/unknown —— reply_mentions 配得准，@ 到我了
      2) named=True 且无 mention —— 机器人没 @ 任何人的气泡回复
      3) named=True 不管 owner —— reply_from 命中过就是机器人发的，
         即使 mention 被判 other（reply_mentions 配错的典型场景）
      4) orphan 块 —— 左侧孤立文字（事件卡、无昵称无 @ 的游戏卡）
      5) 全空
    """
    if not lines:
        return "", ""
    blocks = _reply_blocks(lines, mentions, from_names)
    if not blocks:
        return "", ""
    if not mentions:
        # 没配「我的称呼」：分不出谁是谁，退回旧行为 —— 先认 @sky，没有就收最后一块。
        # orphan 是 2026-12-01 新增的兜底块，没有「我的称呼」时无法确认归属，
        # 不参与这里的「随便收最后一块」，保持旧语义（读不到就不当回复）。
        mine = [b for b in blocks if b["owner"] == "mine"]
        rest = [b for b in blocks if b["owner"] != "orphan"]
        if not mine and not rest:
            return "", ""
        pick = mine[-1] if mine else rest[-1]
        return "".join(ocr.normalize(t) for t in pick["parts"]), ""
    ok = [b for b in blocks if b["owner"] in ("mine", "unknown")]
    if not ok:
        # 机器人不 @ 人的块（没 mention 行）仍可认，别因为没 @ 就全读空
        ok = [b for b in blocks
              if b["named"] and not b["mention"] and _looks_like_reply(b)]
    if not ok:
        # 2026-12-01 named 兜底：reply_from 命中（机器人昵称子串匹配）是比
        # reply_mentions 更硬的锚点。只救「没判出是谁」（owner=None/unknown）的块；
        # 明确 @ 了别人（owner=other）的块不能收 —— 机器人给每个玩家都回面板，
        # 把我们自己那条没到时，会把好运气的神界面板读成自己的（界域跑错）。
        named = [b for b in blocks
                 if b["named"] and b["owner"] != "other" and _looks_like_reply(b)]
        if named:
            return "".join(ocr.normalize(t) for t in named[-1]["parts"]), "named-fallback"
    if not ok:
        # 事件卡兜底：左侧孤立文字（无机器人昵称、无 @、纯游戏画的卡）。
        # 只认带数字的卡（探索 0/3、妖王城(10)…）：纯文字片段多是标题栏/UI，
        # 误收会把聊天区其它文字当状态。
        orphans = [b for b in blocks
                   if b["owner"] == "orphan" and _looks_like_reply(b)
                   and any(ch.isdigit() for ch in "".join(b["parts"]))]
        if orphans:
            return "".join(ocr.normalize(t) for t in orphans[-1]["parts"]), "orphan-fallback"
    if not ok:
        other = [b for b in blocks if b["owner"] == "other"]
        return "", (other[-1]["mention"] if other else "")
    pick = ok[-1]
    return "".join(ocr.normalize(t) for t in pick["parts"]), ""


def _reply_block(lines, mentions=None, from_names=None):
    """最后一条**发给我**的机器人回复块；别人的任务一律不读。

    识别顺序（2026-11-23 05:30 定）：
      1) 配置的机器人昵称（mission.reply_from，如「黑神话」）—— 机器人改 @ 谁都不影响；
      2) 配置的「我的称呼」（mission.reply_mentions，如 @龙霸天）；
      3) 都没命中就认任意左侧以 @ 开头的行（机器人突然改称呼也能读到）。
    配了 my_names 之后，@ 到别人的块（@好运气）会被整块丢掉 —— 否则会把自己的
    界域/地点读成别人的，跟着跑错秘境。右侧气泡永远不参与。
    """
    return _reply_block_info(lines, mentions, from_names)[0]


# 挑战镇魂的三种打法（控制台「挑战镇魂」下拉，用户 2026-11-22 23:45：要自己配）：
#   all  = 按清单循环重复打，忽略「打过了」，永不放弃传送阵（反复刷金币/阵灵）
#   once = 清单里每个只打一遍，打完就放弃传送阵
#   fill = 先打清单里点名的，再补打 2~10 里没打过的
ZHENHUN_MODES = {
    "all": (True, True),      # (zhenhun_all, targets_only)
    "once": (False, True),
    "fill": (False, False),
}
ZHENHUN_MODE_LABELS = {
    "all": "循环重复打",
    "once": "每个只打一遍",
    "fill": "打完清单再补 2~10",
}


def clean_zhenhun_targets(raw):
    """把控制台/配置里的镇魂编号规范成 1~10 的去重列表（保序、忽略空项）。

    字符串按逗号/空格/顿号切分，所以「1 3 6」「1,3,6」「1、3、6」都认；
    出现 0、11、abc 这类非法值直接抛 ValueError，让前端提示而不是静默丢弃。
    """
    if isinstance(raw, str):
        raw = re.split(r"[\s,，、;；/]+", raw)
    out = []
    for x in raw or []:
        s = str(x).strip()
        if not s:
            continue
        if not re.fullmatch(r"\d{1,2}", s) or not 1 <= int(s) <= 10:
            raise ValueError("镇魂编号只能是 1~10：%r" % s)
        n = int(s)
        if n not in out:
            out.append(n)
    return out


def clean_reply_mentions(raw):
    """把控制台/配置里的「我的群昵称」规范成 ['@龙霸天', ...]（去重保序）。

    用户 2026-11-23 17:50：改成控制台可配。允许写不带 @ 的「龙霸天」，也认
    逗号/顿号/空格分隔的字符串；每一项必须是单个称呼（微信昵称里的空格读不出，
    会被切成两个，所以不许带空格）。空串/空列表返回 []，由调用方当成「撤销覆盖」。
    非法值抛 ValueError，前端直接提示，绝不写坏状态。
    """
    if isinstance(raw, str):
        raw = [raw]
    out = []
    for x in raw or []:
        if x is None:
            continue
        raw_s = str(x).strip()
        if not raw_s:
            continue
        # 用户 2026-12-19：同一微信号在不同群昵称不同（@飞龙在天 / @飞龙在天2），
        # 控制台里会把两个称呼连着写（@飞龙在天2@飞龙在天），按 @ 也切开当成两个称呼。
        parts = [p for p in re.split(r"[\s,，、;；/@＠]+", raw_s) if p]
        if not parts:
            raise ValueError("称呼不能只有 @：%r" % x)
        for s in parts:
            if len(s) > 24:
                raise ValueError("称呼太长（最多 24 字）：%r" % s[:24])
            name = "@" + s
            if name not in out:
                out.append(name)
    return out


class Mission:
    def __init__(self, cfg):
        self.cfg = cfg
        raw = cfg.raw.get("mission") or {}
        self.realm_order = [str(r) for r in raw.get("realms", ["神界", "龙界"])]
        self.enter_names = {str(k): str(v) for k, v in (raw.get("enter_names") or {}).items()}
        self.buy_pass_command = str(raw.get("buy_pass_command", "金币购买#33"))
        # 回复块识别（2026-11-23 05:30）：机器人昵称 / @我 的昵称，任一命中即可；
        # 都不配就认任意左侧 @ 行（机器人改称呼也不用改代码）
        # 2026-11-23 17:20 用户：必须看清 @ 的是谁 —— 群里机器人给每个人都回
        # 「@<他昵称>」，只看「@ 开头」会把别人的神界秘境读成自己的，整轮跑错界。
        # reply_mentions 就是「本机这个微信号在群里的昵称」，配了之后 @ 别人的块全丢。
        self.reply_from = [str(x) for x in (raw.get("reply_from") or []) if str(x).strip()]
        # config 基线（控制台覆盖按它回退），见 _apply_cfg_override
        try:
            self._cfg_reply_mentions = clean_reply_mentions(raw.get("reply_mentions"))
        except ValueError:
            self._cfg_reply_mentions = []
        self.reply_mentions = list(self._cfg_reply_mentions)
        self._reply_foreign = ""            # reply_blob 发现「只读到别人的」时记在这里
        self._foreign_logged = ""           # 同一个称呼只提醒一次，别刷日志
        # 买令前查背包的指令；config 不配 / 置空即回退到 2026-11-20 的旧流程
        self.bag_check_command = str(raw.get("bag_check_command") or "").strip()
        # 买令次数不设上限（用户 2026-11-23：背包#秘境能查有没有令，买不买全由
        # 背包持有量决定，一天进 6 界就可能买 6 张）。0 = 不限；>0 才按该值封顶。
        self.pass_daily_max = int(raw.get("pass_daily_max", 0) or 0)
        # 「今日秘境X」/「进入秘境#X」连续多少轮读不出或进不去就停机，
        # 防 22:34 那种每 40 秒一轮反复发「秘境」的死循环
        self.max_realm_fail = max(2, int(raw.get("max_realm_fail_rounds", 3) or 3))
        self._realm_fail_streak = 0
        # 连续多少轮「秘境」读不到任何回复就停机（2026-11-23 凌晨空转 494 次后加）
        self.max_empty_reply = max(2, int(raw.get("max_empty_reply_rounds", 5) or 5))
        self._empty_streak = 0
        # 2026-11-23 用户：异常不再停机，改为在秘境场景内逐个试动作自愈。
        # no_halt_recovery=false 可回退到旧「连续失败/读不出就停机」行为。
        self.no_halt_recovery = raw.get("no_halt_recovery", True) is not False
        self.recovery_gap = max(5, int(raw.get("recovery_gap_sec", 20) or 20))
        # 自愈探针顺序严格按用户列的：秘境→探索地点→接受任务→进入传送阵→挑战镇魂→秘境试炼
        # 秘境场景回复不会串到别的活动，所以每个动作发完只看「秘境」状态是否推进。
        self.recovery_actions = [
            ("秘境", _accept_status),
            ("探索地点", _accept_explore),
            ("接受任务", _accept_any),
            ("进入传送阵", _accept_hall),
            ("挑战镇魂", _accept_battle),
            ("秘境试炼", _accept_any),
        ]
        self._recovery_busy = False
        self._recovery_rounds = 0
        # 每轮进入流程里「因回复提示缺通行令而补买」只允许一次，防重复扣金币
        self._pass_retry = False
        # 用户 2026-11-22：要打 4 只以上怪物的可接任务一律不接，直接探索地点。
        # 数量读不出（OCR 抖动）也按不接处理，避免接了直接开战；
        # kill_task_unknown_skip: false 可放宽回「读不出就接」的旧行为。
        self.kill_task_accept_max = max(0, int(raw.get("kill_task_accept_max", 3) or 3))
        self.kill_task_unknown_skip = raw.get("kill_task_unknown_skip", True) is not False
        # 2026-11-22 23:4x 用户：每个任务都不能放弃，探索刷出的可接任务一律接受。
        # 置 false 回退到旧的「大击杀任务/秘境试炼跳过」规则。
        self.accept_all_tasks = raw.get("accept_all_tasks", False) is True
        # 2026-11-26 用户：秘境里「【NPC】上交材料×N」的任务，背包够就自动发
        # 「提交物品」；不够也不发「放弃任务」（能做的都做掉）。置 false 关闭。
        self.turnin_auto = raw.get("turnin_auto", True) is not False
        # 2026-12-05 用户：每点强制探索 3 次，不再受旧的 4 次配置或分母学习影响。
        self.max_explores = REQUIRED_EXPLORES
        try:
            self.targets = clean_zhenhun_targets(raw.get("targets") or [1, 9, 10]) or [1]
        except ValueError:
            self.targets = [1]
        # 2026-11-22 用户：镇魂只打 targets 里点名的（1、3）；
        # 默认 false 保留旧行为（打完 targets 再补打 2~10）。
        self.targets_only = raw.get("targets_only", False) is True
        # 2026-11-22 23:35 用户：进传送阵必须挑战镇魂，1~10 全部依次循环挑战，
        # 忽略 targets/targets_done，永不因「打过了」就放弃传送阵（镇魂可重复打拿奖励）。
        # 默认 false 保留上面的 targets_only 旧规则。
        self.zhenhun_all = raw.get("zhenhun_all", False) is True
        # config 基线先留一份：控制台覆盖清空时要能退回这里
        self._cfg_targets = list(self.targets)
        self._cfg_mode = (self.zhenhun_all, self.targets_only)
        self.route = [int(x) for x in (raw.get("route") or [])]
        self._route_degraded = False
        self._travel_target = None
        self._travel_tries = 0
        self.state_path = os.path.join(cfg.state_dir, "mission.json")
        self.stop_flag = threading.Event()
        # 全局停止广播：本线程启动时记 epoch，之后任何实例点停止使 epoch 变大，
        # send_wait / _sleep 立即退场（旧版只认自己的内存 Event，跨实例无效）
        self._stop_epoch = scheduler.current_stop_epoch(cfg)
        self.thread = None
        self.logs = collections.deque(maxlen=300)
        self.data = self._load()
        # 控制台「挑战镇魂」保存的覆盖优先于 config.yaml（改完不用重启就生效，
        # 重启后也不丢）；没有覆盖就沿用配置里的 targets/zhenhun_all/targets_only
        self._apply_cfg_override()
        self._phase = "待命"
        self._error = None
        self._running = False
        self._finished = False
        self._finished_reason = None
        self._loc = None
        self._explores = None
        # 2026-12-03：当前地点突变复核。12-02 22:46 人在 7 号点，状态块却读出
        # 「地点18」（早上 09:06 去过 18 的旧回复被当成当前），于是按路线表发了
        # 18 的下一站 16，路线被带偏。现在位置突然变了、又不是刚发往的目的地时，
        # 先不探索也不换点，下一轮再读到同一个新点才接受（_loc_suspect）。
        self._loc_suspect = None
        self._lock = threading.Lock()
        # 控制台改「挑战镇魂」时在 webui 线程写 mission.json，与秘境线程的
        # _save() 错开（tmp 文件名带线程号，os.replace 原子，最后写赢）
        self._cfg_lock = threading.Lock()

    # ---- 状态持久化 ----

    def _load(self):
        base = {"realm_index": 0, "targets_done": [], "realms": {}}
        if os.path.exists(self.state_path):
            try:
                with open(self.state_path, encoding="utf-8") as fh:
                    data = json.load(fh)
                # JSON 会把 int 键序列化成字符串，加载后必须转回来，
                # 否则新写入的 int 键会和新旧键混在一起（sort 或比对全乱）
                for r in data.get("realms", {}).values():
                    for field in ("counts", "visited", "edges"):
                        obj = r.get(field)
                        if isinstance(obj, dict):
                            r[field] = {int(k) if str(k).isdigit() else k: v for k, v in obj.items()}
                base.update(data)
                # 旧版全局 targets_done 迁移到当前界域的按界域记录（2026-11-20 改按界域记镇魂进度）
                legacy = base.pop("targets_done", None)
                if legacy:
                    idx = min(int(base.get("realm_index", 0)), len(self.realm_order) - 1)
                    rs = base.setdefault("realms", {}).setdefault(self.realm_order[idx], {})
                    rs["targets_done"] = legacy
            except Exception:
                pass
        return base

    def _save(self):
        # tmp 带线程号：控制台保存「挑战镇魂」与秘境线程保存进度可能同时发生
        tmp = "%s.%d.tmp" % (self.state_path, threading.get_ident())
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, ensure_ascii=False, indent=2)
        try:
            os.replace(tmp, self.state_path)
        except OSError:
            # 原子替换被拒（沙箱/杀软/文件被占用）时降级直写：秘境线程不能因为
            # 写状态失败整轮抛「未预期异常」（2026-11-26 实测 PermissionError）。
            with open(self.state_path, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, ensure_ascii=False, indent=2)
            try:
                os.remove(tmp)
            except OSError:
                pass

    def current_realm(self):
        idx = min(self.data["realm_index"], len(self.realm_order) - 1)
        return self.realm_order[idx]

    def enter_name(self, realm=None):
        """「进入秘境#X界」用的界域全名（太古龙界/九尾妖界），其余与短名相同。"""
        realm = realm or self.current_realm()
        return self.enter_names.get(realm, realm)

    def realm_state(self, name=None):
        name = name or self.current_realm()
        return self.data["realms"].setdefault(name, {"counts": {}, "edges": {}, "visited": {}, "last_loc": None})

    def _explore_limit(self):
        """每点固定探索 3 次；旧配置和状态分母都不能改变这个门槛。"""
        return REQUIRED_EXPLORES

    def _exploration_done(self):
        """当前点是否允许换点：明确探索满 3 次，或今天收到探尽回执。"""
        loc = self._loc
        if not loc:
            return False
        if self._explores is not None and self._explores >= REQUIRED_EXPLORES:
            return True
        exhausted = (self.realm_state().get("exhausted") or {}).get(str(loc[1]))
        return exhausted == datetime.now().strftime("%Y-%m-%d")

    # ---- 当日界域台账（每界每天只能进一次）----

    def today_realms(self):
        day = time.strftime("%Y-%m-%d")
        rec = self.data.get("realm_today") or {}
        if rec.get("day") != day:
            rec = {"day": day, "entered": [], "blocked": []}
            self.data["realm_today"] = rec
        rec.setdefault("entered", [])
        rec.setdefault("blocked", [])
        return rec

    def today_progress_snapshot(self):
        """当前界今天的探索程度（来自「今日秘境X」播种的 counts）。

        counts 是进入该界时读到的 20 点 × 每点已探索几次；
        离开/换界时会被清空，所以控制台读到 0 点是正常的「还没播种」。
        """
        rs = self.realm_state()
        counts = {}
        for k, v in (rs.get("counts") or {}).items():
            try:
                counts[int(k)] = int(v)
            except (TypeError, ValueError):
                continue
        per = max(1, self._explore_limit())
        pts = len(counts)
        return {"realm": self.current_realm(), "points": pts,
                "done": sum(1 for c in counts.values() if c >= per),
                "explores": sum(counts.values()), "max_explores": pts * per,
                "seeded": bool(rs.get("seeded"))}

    def _progress_desc(self, prog):
        """探索程度一行话：已探索 3/20 点（共 7/60 次，还差 17 点）。"""
        if not prog:
            return "读不到探索分布"
        left = max(0, prog["points"] - prog["done"])
        txt = "已探索 %d/%d 点（共 %d/%d 次" % (
            prog["done"], prog["points"], prog["explores"], prog["max_explores"])
        return txt + ("，还差 %d 点）" % left if left else "，全部⭐）")

    def read_today_now(self):
        """控制台「查今日探索」：发「今日秘境X」，重读并刷新今天的探索程度。"""
        if not self._running or self.stop_flag.is_set():
            return None
        name = self.current_realm()
        try:
            b = self.send_wait("今日秘境#%s" % name, accept=_accept_today,
                               allow_stale=True)
        except Exception as exc:
            self.log("查今日探索程度失败：%s（跳过）" % exc, "warn")
            return None
        if not b:
            self.log("查今日探索程度：今日秘境%s 没读到回复" % name, "warn")
            return None
        counts = parse_today(b)
        rs = self.realm_state()
        # 2026-12-12 用户报「秘境出错」：窗口没找到时读到的是消息区残留的别界回执
        # （例如已离开的妖界 20 个 0），旧版直接 update 把今天已探索的计数抹成 0。
        # 回执里印了界域名却不是当前界、或 20 个点全 0 而本地已有非 0 记录 → 只记日志不落盘。
        got_realm = parse_realm(b)
        all_zero = not any(int(c or 0) for c in counts.values())
        if got_realm and got_realm != name:
            self.log("查今日探索程度：回执是 %s 不是 %s（残留回复），不更新计数"
                     % (got_realm, name), "warn")
            return None
        if all_zero and any(int(c or 0) for c in (rs.get("counts") or {}).values()):
            self.log("查今日探索程度：%s 回执全 0 且今天已有探索记录（多为离开该界后的残留），"
                     "保留已记录计数" % name, "warn")
            return None
        rs["counts"].update(counts)
        rs["seeded"] = True
        rs["seed_date"] = datetime.now().strftime("%Y-%m-%d")
        self._save()
        prog = today_progress(b, self._explore_limit())
        self.log("%s 今日探索程度：%s" % (name, self._progress_desc(prog)), "win")
        return prog

    # ---- 镇魂掉落记账（用户 2026-11-24：统计阵灵打了多少个）----

    def _drop_key(self, drop):
        """去重签名：同一天 + 同一 BOSS + 同种阵灵 + 同额金币 = 同一场战报。

        战报会在消息区停留，后续每次「秘境」状态回复都能再读到一遍，
        不去重会把一场胜利记成几十个阵灵。
        """
        return "%s|%s|%s|%s" % (time.strftime("%Y-%m-%d"), drop.get("boss"),
                                drop.get("kind"), drop.get("gold"))

    def _note_drops(self, blob, src="状态"):
        """从任意回复里扫镇魂/扫荡掉落，新出现的写 zhenling.jsonl。"""
        drops = parse_zhenling_drops(blob)
        if not drops:
            return []
        seen = self.data.get("drop_sigs")
        if not isinstance(seen, list):
            seen = []
        seen_set = set(seen)
        fresh = []
        for d in drops:
            key = self._drop_key(d)
            if key in seen_set:
                continue
            seen_set.add(key)
            seen.append(key)
            fresh.append(d)
            scheduler.record_ledger(self.cfg, "zhenling", event="drop",
                                    boss=d.get("boss") or "", kind=d.get("kind"),
                                    n=int(d.get("n") or 1), gold=int(d.get("gold") or 0),
                                    **{"from": src})
        if not fresh:
            return []
        self.data["drop_sigs"] = seen[-400:]
        self._save()
        for d in fresh:
            self.log("掉落阵灵 %s×%d%s（%s）" %
                     (d.get("kind"), int(d.get("n") or 1),
                      "，金币 %s" % format(int(d["gold"]), ",") if d.get("gold") else "",
                      d.get("boss") or "扫荡"), "win")
        return fresh

    def _read_gain(self, tag=""):
        """发「今日秘境收益」查今天秘境收益（用户 2026-11-23 05:23 给的指令）。

        回复格式还没有真实样本，抽到多少存多少，原文一起存进 mission.json，
        控制台「今日收益」卡片直接显示。读不到只 warn 一次、不重试 ——
        这条是附加查询，绝不能因为它把秘境推进卡住或刷屏。
        """
        self._phase = "查今日收益"
        try:
            b = self.send_wait("今日秘境收益", timeout=20, accept=_accept_gain,
                               allow_stale=True)
        except Exception as exc:          # 窗口/授权/白名单异常都不能拖垮主流程
            self.log("查今日收益失败：%s（跳过）" % exc, "warn")
            b = ""
        self._phase = "运行中"
        if not b:
            self.log("「今日秘境收益」没读到回复（%s），跳过这条查询" % (tag or "手动"), "warn")
            return None
        info = parse_gain(b)
        info.update(day=time.strftime("%Y-%m-%d"), at=time.time(), tag=tag or "手动")
        info["summary"] = gain_summary(info)
        self.data["gain"] = info
        self._save()
        # 当天多次查询是「当日累计值」不是增量，台账里按天取最后一条汇总
        scheduler.record_ledger(self.cfg, "gain", event="gain", day=info["day"],
                                gold=info.get("gold"), exp=info.get("exp"),
                                items=info.get("items") or [], tag=info["tag"])
        self.log("今日秘境收益（%s）：%s" % (info["tag"], info["summary"]), "win")
        return info

    def read_gain_now(self):
        """控制台「查今日收益」按钮：在后台线程里跑一次查询（发送较慢）。"""
        if not self._running or self.stop_flag.is_set():
            return None
        try:
            return self._read_gain("控制台手动")
        except (act.ActError, MissionError) as exc:
            self.log("查今日收益失败：%s" % exc, "error")
            return None

    def _mark_entered(self, name):
        """只有「进入秘境#X」回复确认成功才记，宁可漏记也不误记。"""
        rec = self.today_realms()
        if name not in rec["entered"]:
            rec["entered"].append(name)
        if name in rec["blocked"]:
            rec["blocked"].remove(name)
        self._save()

    def _mark_unavailable(self, name, reason):
        rec = self.today_realms()
        if name not in rec["blocked"]:
            rec["blocked"].append(name)
            self.log("记录：%s 今日不可再进（%s）" % (name, reason), "warn")
        self._save()

    def _all_realms_done(self):
        rec = self.today_realms()
        taken = set(rec["entered"]) | set(rec["blocked"])
        return all(name in taken for name in self.realm_order)

    def _stop_all_realms_done(self):
        # 全部界今天都进过/进不去 → 收工前把今天的收益存下来（用户 2026-11-23）
        self._read_gain("今日全部结束")
        # 全部界结束时再查一次升级阵法：明天的界域顺序按缺的材料走（用户 2026-11-22）
        self._check_zhenfa("all")
        self._finished = True
        self._finished_reason = "realm_blocked"
        rec = self.today_realms()
        # 2026-12-12 用户报「Mac端秘境出错」：今日 6 个界都进过是正常收工，不是错误态。
        # 旧版这里写 _phase="出错" + _error，控制台任务状态一直飘红「出错」，
        # 界面看起来像任务崩了，实际只是当天界域跑完。
        msg = ("今日 %d 个界域均已进入或不可再进（已进入：%s），"
               "今日收工，明日 0 点后自动重置" %
               (len(self.realm_order), "、".join(rec["entered"]) or "—"))
        self._phase = "已完成：今日界域均已进入或不可再进，明日 0 点后自动重置"
        self.log(msg, "win")

    def _advance_realm(self, reason):
        """切到下一个今天还没进过、也没被拦下的界；全满则停机。

        用户 2026-11-22：优先去「升级阵法」回复点名的界——阵法材料只在特定秘境出，
        先按 zhenfa_priority 挑，挑不到再按 realms 顺序轮换。
        """
        rec = self.today_realms()
        taken = set(rec["entered"]) | set(rec["blocked"])
        scores = (self.data.get("zhenfa_need") or {}).get("scores") or {}
        for name in self._priority_realms():
            if name in taken or name == self.current_realm():
                continue
            why = "阵法还缺 %d 件材料" % scores[name] if scores.get(name) else "阵法点名"
            self.log("按阵法材料需求优先去 %s（%s；%s）" % (name, why, reason), "warn")
            return self._go_realm(name, reason)
        n = len(self.realm_order)
        for step in range(1, n):
            idx = (self.data["realm_index"] + step) % n
            name = self.realm_order[idx]
            if name in taken:
                continue
            return self._go_realm(name, reason)
        self._stop_all_realms_done()
        return False

    def _go_realm(self, name, reason):
        self.data["realm_index"] = self.realm_order.index(name)
        rs = self.realm_state(name)
        rs["counts"] = {}
        rs["exhausted"] = {}
        rs["seeded"] = False
        self._save()
        self.log("切换界域 → %s（%s）" % (name, reason), "warn")
        return True

    # ---- 升级阵法：查缺的材料在哪个秘境（用户 2026-11-22）----

    def _zhenfa_slots(self):
        """要查的阵法槽位：config zhenfa.upgrade_slots（与「阵法升级」任务共用），默认 1~10。"""
        sec = self.cfg.raw.get("zhenfa") or {}
        slots = sec.get("upgrade_slots") or list(range(1, 11))
        out = []
        for x in slots:
            try:
                n = int(x)
            except (TypeError, ValueError):
                continue
            if n not in out:
                out.append(n)
        return out or list(range(1, 11))

    def _priority_realms(self):
        """上次「升级阵法」点名要去、且确实在配置界域里的界（跨天保留）。"""
        order = self.data.get("zhenfa_priority") or []
        return [str(r) for r in order if str(r) in self.realm_order]

    def _check_zhenfa(self, tag):
        """探索完一个界 / 全部界结束时，逐件发「升级阵法#N」查缺哪个秘境的材料。

        回复里点名的界域记进 mission.json（zhenfa_need 明细 + zhenfa_priority 优先
        顺序），下一轮 _advance_realm 会优先去这些界。同一 tag 当天只查一次，
        读不到界域就当没需求，绝不影响原有轮换。
        """
        raw = self.cfg.raw.get("mission") or {}
        # 只在 config 明确开启时查（mission.zhenfa_check: true）；
        # 单测/精简配置不配就不发，免得每个离开用例多出 10 条指令
        if raw.get("zhenfa_check") is not True:
            return []
        day = time.strftime("%Y-%m-%d")
        rec = dict(self.data.get("zhenfa_need") or {})
        if rec.get("day") != day:
            rec = {"day": day, "checked": [], "slots": [], "realms": []}
        checked = list(rec.get("checked") or [])
        if tag in checked:
            return list(rec.get("realms") or [])
        try:
            slots = self._zhenfa_slots()
            self._phase = "查阵法材料"
            tag_name = "全部界结束" if tag == "all" else tag.replace("realm:", "")
            self.log("%s → 逐件发升级阵法查缺哪个秘境（%d 件：%s）" %
                     (tag_name, len(slots), "、".join("#%d" % s for s in slots)))
            out, items = [], []
            for slot in slots:
                if self.stop_flag.is_set():
                    break
                b = self.send_wait("升级阵法#%d" % slot, timeout=20, accept=_accept_zhenfa)
                got = parse_zhenfa_needs(b, self.realm_order)
                realms = [r for r in self.realm_order
                          if r in {x for it in got for x in it["realms"]}]
                if not realms:
                    realms = parse_zhenfa_realms(b, self.realm_order)
                out.append({"slot": slot, "ok": bool(b), "realms": realms,
                            "items": got, "reply": (b or "")[:120]})
                items.extend(got)
                if realms:
                    self.log("升级阵法#%d → 需要前往 %s" % (slot, "、".join(realms)))
                elif got:
                    self.log("升级阵法#%d → 缺 %s" %
                             (slot, "、".join(x["material"] for x in got)))
                elif b:
                    self.log("升级阵法#%d → %s" % (slot, (b or "")[:50]))
                self._sleep(1)
            merged = merge_zhenfa_needs(items, self.realm_order)
            # 有了逐材料的「→哪个界」，就按「该界能补多少缺口」排序；
            # 只读到界域名（旧格式）则沿用配置顺序
            need = rank_zhenfa_realms(merged, self.realm_order)
            if not need:
                need = list(rec.get("realms") or [])
                for s in out:
                    for r in s["realms"]:
                        if r not in need:
                            need.append(r)
            scores = {}
            for it in merged:
                for r in it["realms"]:
                    scores[r] = scores.get(r, 0) + it["short"]
            rec.update(day=day, slots=out, materials=merged, realms=need,
                       scores=scores, updated=time.time())
            rec["checked"] = checked + [tag]
            self.data["zhenfa_need"] = rec
            if need:
                # 跨天保留：明天/下一轮优先去这些界
                self.data["zhenfa_priority"] = need
            self._save()
            for it in merged:
                if it["realms"]:
                    where = "、".join(it["realms"])
                elif it.get("source"):
                    where = "需%s（不参与秘境优先）" % it["source"]
                else:
                    where = "界域未读到"
                more = "，%d 件阵法合计" % it["arrays"] if it.get("arrays", 1) > 1 else ""
                self.log("阵法材料 %s 现有 %d/%d（缺 %d%s）→ %s" %
                         (it["material"], it["have"], it["need"], it["short"], more, where),
                         "warn" if it["short"] else "info")
            if need:
                tip = "、".join("%s(缺%d)" % (r, scores.get(r, 0)) if scores.get(r) else r
                               for r in need)
                self.log("阵法材料需求界域：%s（下次进入优先）" % tip, "win")
            else:
                self.log("升级阵法回复里没读到界域需求，界域顺序不变")
            self._phase = "运行中"
            return need
        except Exception as exc:      # 查阵法绝不能拖垮探索主流程
            self.log("查升级阵法失败：%r（不影响探索）" % (exc,), "warn")
            self._phase = "运行中"
            return []

    def log(self, msg, level="info"):
        line = "[%s] %s" % (datetime.now().strftime("%H:%M:%S"), msg)
        self.logs.append(line)
        log_path = os.path.join(self.cfg.state_dir, "mission.log")
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        try:
            scheduler.record(self.cfg, "mission", level=level, detail=msg)
        except Exception:
            pass

    # ---- 对外控制 ----

    def start(self):
        # 「停止→马上启动」：上一次 stop 的线程可能还在收尾（send_wait 最长 15 秒），
        # 直接判 is_alive 会返回 False，页面看起来像「启动没生效」。
        # 只有已经被点过停止（stop_flag set）时才等它退场，正常启动不受影响。
        th = self.thread
        if th and th.is_alive() and self.stop_flag.is_set():
            th.join(timeout=12)
        with self._lock:
            if self.thread and self.thread.is_alive():
                return False
            self.stop_flag.clear()
            self._stop_epoch = scheduler.current_stop_epoch(self.cfg)
            self._error = None
            self._finished = False
            self._finished_reason = None
            self._realm_fail_streak = 0
            self._empty_streak = 0
            self._running = True
            self.realm_state()["no_pending_task"] = False
            self.thread = threading.Thread(target=self._run, name="mijing-mission", daemon=True)
            self.thread.start()
            return True

    def reset_today(self, clear_entered=False):
        """复位今日界域台账：清掉 blocked（默认保留 entered），允许再进这些界。

        2026-12-16：误判会把界域记进 blocked，凑齐 6 界就假报「今日全部做完」，
        而「重启秘境」只清 _finished、台账还在，一起来立刻又收工。这里连台账
        一起清，不用重启整个控制台服务。clear_entered=True 时连已进入的界也清
        （会重新尝试进今天已经打过的界，通常不用）。
        """
        rec = self.today_realms()
        dropped = list(rec.get("blocked") or [])
        rec["blocked"] = []
        if clear_entered:
            dropped += list(rec.get("entered") or [])
            rec["entered"] = []
        self._finished = False
        self._finished_reason = None
        self._error = None
        self._realm_fail_streak = 0
        self._phase = "已复位：今日界域台账已清空"
        self._save()
        self.log("今日界域台账已复位（清掉：%s；保留已进入：%s）" %
                 ("、".join(dropped) or "无",
                  "、".join(rec.get("entered") or []) or "无"), "win")
        return {"ok": True, "cleared": dropped,
                "entered": list(rec.get("entered") or [])}

    def stop(self, timeout=8.0):
        """置停止标志并等线程退场，返回是否真的停了。

        2026-11-23 用户：「控制台停止按钮不起作用」。根因是旧版把 stop()
        丢进后台线程就返回，页面立刻显示「已停止」、可线程还在「发指令+读回复」
        事务里继续操作微信，点了跟没点一样。改成同步等待（默认 8 秒，与
        send_wait 的 15 秒超时错开），并在超时未退时如实标「正在收尾」，
        让页面和实际状态一致。
        """
        self.stop_flag.set()
        with self._lock:
            self._running = False
        if self._phase not in ("已完成", "出错"):
            self._phase = "已停止"
        th = self.thread
        if th and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=max(0.0, float(timeout)))
            if th.is_alive():
                self._phase = "正在收尾（等当前动作结束）"
                return False
        return True

    def snapshot(self):
        with self._lock:
            running = self._running
        loc = self._loc
        return {
            "running": running,
            "phase": self._phase,
            "realm": self.current_realm(),
            "location": "%s(%s)" % (loc[0], loc[1]) if loc else "—",
            "explores": self._explores,
            "targets": [{"n": t, "done": t in (self.realm_state().get("targets_done") or [])} for t in self.targets],
            "zhenhun": self.zhenhun_cfg(),
            # 只认这些 @ 称呼的回复（控制台可直接改，配置里也能配）
            "reply": self.reply_cfg(),
            "realms": self.realm_order,
            "realm_index": self.data["realm_index"],
            "entered_today": list(self.today_realms()["entered"]),
            "blocked_today": list(self.today_realms()["blocked"]),
            "zhenfa_realms": list((self.data.get("zhenfa_need") or {}).get("realms") or []),
            "zhenfa_materials": list((self.data.get("zhenfa_need") or {}).get("materials") or []),
            "zhenfa_priority": self._priority_realms(),
            "today": self.today_progress_snapshot(),
            "gain": dict(self.data.get("gain") or {}),
            "error": self._error,
            "logs": list(self.logs)[-60:],
        }

    # ---- 底层：读回复 / 发指令 ----

    def _locate(self):
        """找微信窗口；Dock 还原会抢前台，也纳入轮转锁，不和别的事务交错。"""
        with act.SEND_LOCK:
            return self._locate_unlocked()

    def _locate_unlocked(self):
        try:
            return capture.find_window(self.cfg)
        except capture.WindowNotFound:
            if not self.cfg.window.get("restore_if_minimized", True):
                raise
            win = self._restore_window(capture.owner_aliases(self.cfg))
            if win is None:
                raise
            return win

    def _restore_window(self, aliases):
        """微信窗口不在屏时尽力拉回前台：先激活 App + 取消最小化，再试 Dock 还原。
        与 scheduler._prepare_unlocked 对齐——旧逻辑只在屏外有孪生窗口时试一次 Dock，
        窗口彻底消失（关到托盘 / 切到未枚举的 Space）就直接放弃，掉进 _run 的 10 秒
        空转循环、期间一条消息都不发。这里多轮还原 + 短重试，能自己恢复就不等用户。"""
        win = None
        for _attempt in (0, 1):
            ok, msg = capture.reveal_window(aliases)
            self.log("微信不在屏幕上，激活还原：%s" % msg, "warn")
            for _ in range(4):
                time.sleep(0.5)
                try:
                    win = capture.find_window(self.cfg)
                    break
                except capture.WindowNotFound:
                    continue
            if win is not None:
                break
            if capture.find_offscreen_twin(aliases) is not None:
                continue
            # 窗口整个消失（点关闭 / 藏进托盘）：走 Dock 还原，最多每分钟一次
            now = time.time()
            if now - float(getattr(self, "_last_dock_restore", 0) or 0) < 60:
                break
            self._last_dock_restore = now
            ok, msg = capture.restore_via_dock(aliases)
            self.log("微信窗口消失，Dock 还原：%s" % msg, "warn")
            for _ in range(4):
                time.sleep(0.5)
                try:
                    win = capture.find_window(self.cfg)
                    break
                except capture.WindowNotFound:
                    continue
            if win is not None:
                break
        return win

    def reply_blob(self):
        win = self._locate()
        try:
            img = capture.capture(win)
        except capture.CaptureError:
            # locate 后窗口 id 可能瞬间失效（关窗 / 切 Space），刷新一次再截，
            # 降低 could not create image from window 导致的空转不发消息
            win = self._locate()
            img = capture.capture(win)
        lines = ocr.recognize(capture.crop_ratio(img, self.cfg.region("messages")))
        blob, foreign = _reply_block_info(lines, self.reply_mentions or None,
                                          self.reply_from or None)
        # 只在「读不到我的回复、但读到了别人的」时留痕，供 send_wait 超时后写日志
        self._reply_foreign = foreign
        return blob

    def _scrolled_reply_blob(self):
        """长回复顶部被顶出可视区（只读到页脚按钮行）时：消息区往上滚再读一次。

        2026-12-19（好运气/飞龙在天2）：Windows 小窗口里「秘境」状态面板比消息区高，
        微信自动滚到底 → 顶部 @我 / 界域 / 地点 / 本地探索 被顶出可视区，OCR 只剩
        「【提交任务】…【离开秘境】58」，accept 永不命中，一路「状态回复未识别」。
        """
        try:
            win = self._locate()
            lines = scheduler.scrolled_reply_lines(self.cfg, win)
            if not lines:
                return ""
            blob, foreign = _reply_block_info(lines, self.reply_mentions or None,
                                              self.reply_from or None)
            if foreign:
                self._reply_foreign = foreign
            return blob
        except Exception:
            return ""

    def _scrolled_reply_blob_deep(self):
        """滚得更深再读一次：新排版状态页更高，单次上翻（CLIPPED_SCROLL_UP）可能
        只看到「界域/地点」看不到「本地探索」，深翻一屏才能补全底部字段。"""
        try:
            win = self._locate()
            up = scheduler.CLIPPED_SCROLL_UP * 2
            lines = scheduler.scrolled_reply_lines(
                self.cfg, win, up=up, down=up + scheduler.CLIPPED_SCROLL_DOWN)
            if not lines:
                return ""
            blob, foreign = _reply_block_info(lines, self.reply_mentions or None,
                                              self.reply_from or None)
            if foreign:
                self._reply_foreign = foreign
            return blob
        except Exception:
            return ""

    def _complete_status(self, b):
        """状态页被窗口裁断时滚动补读：把本次读到的和往上滚读到的拼起来。

        补全后返回拼接文本；补不齐原样返回 b（上层照旧走「状态回复未识别」）。
        """
        if not status_page_incomplete(b):
            return b
        parts = [ocr.normalize(b or "")]
        for reader in (self._scrolled_reply_blob, self._scrolled_reply_blob_deep):
            try:
                up = reader()
            except Exception:
                up = ""
            if not up:
                continue
            merged = "".join(parts) + ocr.normalize(up)
            if not status_page_incomplete(merged):
                self.log("状态页被窗口截断，滚动补读后已拼全（地点 %s，本地探索 %s）"
                         % (parse_location(merged), parse_explores(merged)))
                return merged
            parts.append(ocr.normalize(up))
        return b

    def _screen_black(self):
        """锁屏/显示器休眠时窗口截图全黑，OCR 全空，要当成可恢复的等待而不是故障。

        AppKit 用 importlib 取：Windows 端共用同一份 mission.py，直接 import 会让
        「Windows 包不得含 macOS 框架」的守门测试失败（非 darwin 上 ImportError 被
        下面的 except 吞掉，仍返回 False）。
        """
        try:
            importlib = __import__("importlib")
            appkit = importlib.import_module("AppKit")

            win = self._locate()
            img = capture.capture(win)
            rep = appkit.NSBitmapImageRep.alloc().initWithCGImage_(img)
            if rep is None:
                return False
            for i in range(0, rep.pixelsWide(), 80):
                for j in range(0, rep.pixelsHigh(), 80):
                    c = rep.colorAtX_y_(i, j)
                    if (c.redComponent() + c.greenComponent() + c.blueComponent()) > 0.15:
                        return False
            return True
        except Exception:
            return False

    def _type(self, text):
        # 买令 / 查背包指令由 config 指定，动态放行；其余指令过 SAFE_RE 白名单
        dynamic = (self.buy_pass_command, self.bag_check_command)
        if text not in dynamic and not SAFE_RE.match(ocr.normalize(text)):
            raise MissionError("指令 %r 不在白名单，拒绝发送" % text)
        win, img, scale = scheduler.prepare(self.cfg, None)
        # 发送前校验当前会话是不是目标群；不在就切回默认群再重验（与定时任务
        # 同一套闸门）。切不过去仍抛 GuardError 拒绝发送，绝不把指令发错群。
        scheduler._ensure_chat(self.cfg, win, None, img)
        act.type_into_composer(self.cfg, win, scale, text)
        self.log("已发送：%s" % text)

    def send_wait(self, text, timeout=15, accept=None, allow_stale=False,
                  stale_after=5.0):
        """发指令并等机器人回我：返回最后一条 @sky 回复块，超时/被刷掉返回空串。

        2026-12-06 用户：等回复期间不能再独占全局发送锁 —— 秘境每条指令都要等
        十几秒，若整段等待都持锁，世界boss/争霸等定时任务会被一直堵在门外。
        现在锁只包住「读 pre + 打字确认发出」，发出后立即让出；等待期间别的任务
        插进来发的是右侧气泡（不参与回复块），它们自己的回复由 accept 过滤掉。

        allow_stale：给「幂等查询」用（秘境状态 / 今日秘境 / 秘境地图）。这类回复
        在状态没变时**逐字相同**，只按「文本变没变」判断会把真回复当成没回复：
        2026-11-23 凌晨就是这样卡了 4 小时、发了 494 次「秘境」却没推进 ——
        pre 和 new 都是「地点：九黎寨 本地探索 0/3」，new != pre 永远为假。
        开启后：等满 stale_after 秒仍读到同样的文本，就认定「回复就是这条」、
        按当前状态继续，并留一条日志。战斗/探索/前往类指令别开（会把上一场的
        结果当成这一场的）。
        """
        if self.stop_flag.is_set():
            return ""
        # 另一个实例点了停止（磁盘广播）也要立刻停手——旧版只看自己的内存 flag，
        # 同机残留实例点停止时本线程照发，用户两端都看到「按钮不起作用」
        if self._global_stopped():
            return ""
        # 全局发送锁：与定时循环（世界boss等）串行，读 pre 也要在锁内，
        # 否则可能把对方刚发的消息误当成本次回复。只锁发送这一段，等回复时让出。
        act.SEND_LOCK.acquire()
        try:
            pre = self.reply_blob()
            try:
                self._type(text)
            except (act.ActError, MissionError) as exc:
                self.log("发送 %r 失败：%s" % (text, exc), "error")
                raise
        finally:
            act.SEND_LOCK.release()
        accept = accept or _accept_any
        sent_at = time.time()
        deadline = sent_at + timeout
        stale = ""
        scrolled = False       # 本次是否已做过「往上滚看长回复」兜底
        while time.time() < deadline and not self.stop_flag.is_set() \
                and not self._global_stopped():
            time.sleep(0.6)
            new = self.reply_blob()
            if (not new or not accept(new)) and not scrolled \
                    and time.time() - sent_at >= scheduler.CLIPPED_SCROLL_AFTER:
                scrolled = True
                up = self._scrolled_reply_blob()
                if up and accept(up):
                    new = up
            if not new or not accept(new):
                continue
            # 2026-12-01：「秘境战斗未结束…出手」每次都一字不差，new != pre 会把它
            # 当没回复一直等到超时。它本身就是「战斗还在、请出手」的指令性回执，
            # 对秘境技能指令直接返回（同文也认），交给 fight 继续放技能。
            if text.startswith("秘境#") and (
                    "秘境战斗未结束" in new or "请先完成秘境" in new):
                scheduler._note_group_reply(self.cfg)
                return new
            if new != pre:
                scheduler._note_group_reply(self.cfg)
                self._note_mijing_busy(new, text)
                return new
            # 与上次逐字相同：先记着，给机器人留够回复时间再用它
            stale = new
            if allow_stale and time.time() - sent_at >= stale_after:
                self.log("「%s」回复与上次完全相同（状态没变），按当前状态继续" % text)
                scheduler._note_group_reply(self.cfg)
                self._note_mijing_busy(new, text)
                return new
        # 超时：allow_stale 的幂等查询退回「最后读到的那条」，其余仍返回空
        if stale and allow_stale:
            scheduler._note_group_reply(self.cfg)
            self._note_mijing_busy(stale, text)
            return stale
        self._log_foreign_once()
        # 2026-12-11 用户：机器人异常/自动回复失效时不切群。把秘境等任务的
        # 「连续无有效回复」也接入群沉默计时，满 silent_switch_after_sec 就切下一个群。
        try:
            scheduler._note_group_silent(self.cfg, what=text)
        except Exception:
            pass
        return ""

    def _note_mijing_busy(self, blob, text):
        """任何指令被打回「秘境战斗未结束」时记一笔，主循环下一轮直接出手。

        2026-12-18 实机（飞龙在天2）：战斗中的状态页 OCR 读不出「战斗进行中」，
        主循环只会反复发「秘境 / 探索地点 / 搜索资源」，每条都被这条回执挡回，
        聊天停在「❌ 秘境战斗未结束」，一条技能都不发。回执本身比状态页可靠，
        记下来让主循环跳过状态查询、直接进 fight。
        """
        if not blob or str(text).startswith("秘境#"):
            return
        if "秘境战斗未结束" not in blob and "请先完成秘境" not in blob:
            return
        self.data["mijing_busy_at"] = time.time()
        self._save()
        self.log("指令「%s」被「秘境战斗未结束」挡回，下一轮直接出手" % text, "warn")

    def _log_foreign_once(self):
        """超时且只读到别人的回复时留一条日志：能直接看出是不是「我的称呼」配错了。

        2026-11-23 17:15 的「界域校正 → 神界」就是读了好运气那块面板；修好之后
        这种情况会读空，日志里必须能看见到底读到了谁，否则只能靠猜。
        """
        name = getattr(self, "_reply_foreign", "") or ""
        if not name or name == getattr(self, "_foreign_logged", ""):
            return
        self._foreign_logged = name
        self.log("消息区只读到 %s 的回复，不是发给我（%s）的，已跳过"
                 % (name, "、".join(self.reply_mentions) or "未配置"),
                 "warn")

    def _global_stopped(self):
        """任意实例点过停止（epoch 比本线程启动时新）就返回 True。"""
        try:
            return scheduler.global_stopped(self.cfg, self._stop_epoch)
        except Exception:
            return False

    def _sleep(self, secs):
        end = time.time() + max(1.0, float(secs))
        while time.time() < end and not self.stop_flag.is_set() \
                and not self._global_stopped():
            # 2026-11-23 22:51 实测 ValueError: sleep length must be non-negative：
            # 系统校时/唤醒会让两次 time.time() 之间跳变，end-now 变成负数。
            # 夹到 0 起步，别让一个时钟抖动把自愈循环打断成「未预期异常」。
            time.sleep(max(0.0, min(10.0, end - time.time())))

    # ---- 主循环 ----

    def _run(self):
        try:
            self._phase = "运行中"
            consecutive_errors = 0
            while not self.stop_flag.is_set() and not self._global_stopped() \
                    and not self._finished:
                # 今日所有界都已进过 / 连续多轮读不出状态：直接停，绝不再刷「秘境」
                if self._all_realms_done():
                    self._stop_all_realms_done()
                    break
                if self._realm_fail_streak >= self.max_realm_fail:
                    if self._recovery_cycle(
                            "连续 %d 轮界域状态读不出/进不去" % self._realm_fail_streak):
                        continue
                    self._finished = True
                    self._finished_reason = "realm_blocked"
                    self._error = ("连续 %d 轮界域状态读不出/进不去，已停止发指令，"
                                   "避免一直发「秘境」刷屏；请核对会话后手动重启" %
                                   self._realm_fail_streak)
                    self._phase = "出错"
                    self.log(self._error, "error")
                    break
                # 秘境任务 24 小时可做（用户 2026-11-19），不设静默时段
                try:
                    # 2026-12-14：摘星楼爬塔期间秘境整体暂停，不再只挡 fight()。
                    # 实测第 4/7 层两次卡死：秘境的探索/赶路/镇魂指令与摘星同群
                    # 交织，把摘星回执刷出消息区，摘星连续 3 轮读不到回执只能
                    # miss_pause 停手。这里每轮开头让路，摘星收工（或标记到期）
                    # 后自动恢复；fight() 入口的既有检查保留作双保险。
                    if scheduler.zhaixing_active(self.cfg):
                        self._phase = "等待摘星楼"
                        self.stop_flag.wait(20)
                        continue
                    # 2026-12-18：任何指令被「秘境战斗未结束」挡回（见 send_wait 的
                    # _note_mijing_busy）就说明确实还在战斗里。状态页可能读不出战斗行，
                    # 这时别再查状态，直接出手；标记只触发一次，后续挡回会重新记。
                    busy_at = float(self.data.get("mijing_busy_at") or 0)
                    if busy_at and time.time() - busy_at < 300:
                        self.data.pop("mijing_busy_at", None)
                        self._save()
                        self.log("收到「秘境战斗未结束」回执，跳过状态查询直接出手", "warn")
                        self._phase = "战斗"
                        self.fight()
                        continue
                    self._seed_counts()
                    if self._finished:
                        break
                    self._step()
                    consecutive_errors = 0
                except (capture.WindowNotFound, capture.PermissionLikelyMissing, capture.CaptureError) as exc:
                    self.log("窗口/权限异常：%s，10 秒后重试" % exc, "warn")
                    self._phase = "等待窗口"
                    self._sleep(10)
                except safety.WeChatLoggedOut as exc:
                    # 微信退出登录/停在登录窗：不要走自愈轮询（6 个动作全部 GuardError 刷屏），
                    # 直接等待重新登录，调度循环同样已挂起
                    self.log("等待微信重新登录：%s" % exc, "error")
                    self._phase = "等待微信登录"
                    consecutive_errors = 0
                    self._sleep(60)
                except safety.GuardError as exc:
                    if self._screen_black():
                        self.log("屏幕锁定或休眠，10 秒后重试", "warn")
                        self._phase = "等待屏幕"
                        self._sleep(10)
                        continue
                    consecutive_errors += 1
                    self.log("会话校验失败：%s" % exc, "error")
                    if consecutive_errors >= 5:
                        if self._recovery_cycle("连续会话校验失败：%s" % exc):
                            consecutive_errors = 0
                            continue
                        self._error = str(exc)
                        self._phase = "已停止（当前会话不是目标群，切回后重新启动）"
                        break
                    self._phase = "重试中（会话校验失败）"
                    self._sleep(8)
                except (act.ActError, MissionError) as exc:
                    consecutive_errors += 1
                    self.log("动作失败：%s" % exc, "error")
                    if consecutive_errors >= 5:
                        if self._recovery_cycle("连续动作失败：%s" % exc):
                            consecutive_errors = 0
                            continue
                        self._error = str(exc)
                        self._phase = "已停止（连续动作失败）"
                        break
                    self._phase = "重试中（动作失败）"
                    self._sleep(8)
                self._save()
            if self._finished:
                if self._finished_reason == "realms":
                    self._phase = "已完成：所有界域探索完成"
                elif not self._phase.startswith(("出错", "已停止", "已完成")):
                    self._phase = "已停止（今日界域均已进入或状态读不出）"
            elif self.stop_flag.is_set():
                self._phase = "已停止"
        except Exception as exc:
            import traceback

            self.log("未预期异常：%r\n%s" % (exc, traceback.format_exc()), "error")
            self._error = repr(exc)
            self._phase = "出错"
        finally:
            with self._lock:
                self._running = False

    # ---- 自愈轮询（2026-11-23 用户：异常不停机，逐个试秘境内动作）----
    # 触发：读不出状态 / 进不去 / 连续失败等原「停机」点。
    # 逻辑：按 recovery_actions 顺序逐个发指令，每个都查一次「秘境」状态；
    # 只要状态能推进（拿到有效地点/探索数）就复位回正常 _step 流程。
    # 6 个动作全试完仍无进展，睡 recovery_gap 秒再来一轮，永不设 _finished。
    # 秘境场景回复不会串到别的活动，所以这些动作放心试、试错无害。
    STATUS_PROGRESS_HINTS = (
        "传送阵", "遭遇", "灵材", "发现资源", "遇见故人", "新任务",
        "任务已完成", "途中不能探索", "预计到达", "不在秘境", "战斗进行中",
    )

    def _status_advanced(self, b):
        """「秘境」状态回复是否可作为有效状态继续推进。"""
        if not b or not _accept_status(b):
            return False
        if parse_location(b) and parse_explores(b) is not None:
            return True
        return any(k in b for k in self.STATUS_PROGRESS_HINTS)

    def _send_recovery_action(self, cmd, accept):
        """发出一个自愈探针指令。挑战镇魂按当前目标编号，其余原样发。"""
        if cmd == "挑战镇魂":
            target = self._next_zhenhun() if self.zhenhun_all else (
                (self.targets or [1])[0])
            return self.send_wait("挑战镇魂#%d" % target, accept=accept)
        return self.send_wait(cmd, accept=accept, allow_stale=(cmd == "秘境"))

    def _recovery_cycle(self, reason):
        """异常后逐个试秘境内动作，靠状态推进自愈；本方法永不写 _finished/出错。"""
        if not self.no_halt_recovery:
            return False
        if self._recovery_busy:
            return True
        self._recovery_busy = True
        self._realm_fail_streak = 0
        self._empty_streak = 0
        self._error = None
        try:
            names = "→".join(name for name, _ in self.recovery_actions)
            self.log("自愈启动（%s）：逐个试 %s，不再停机" % (reason, names), "warn")
            for name, accept in self.recovery_actions:
                if self.stop_flag.is_set() or self._global_stopped():
                    break
                self._phase = "自愈尝试：%s" % name
                try:
                    self._send_recovery_action(name, accept)
                    st = self.send_wait("秘境", accept=_accept_status, allow_stale=True, timeout=10)
                except Exception as exc:      # 单个动作异常不影响下一动作
                    self.log("自愈动作「%s」异常：%r，继续下一个" % (name, exc), "warn")
                    continue
                st = self._complete_status(st)
                if self._status_advanced(st):
                    self.log("自愈成功：「%s」后状态已恢复，回到正常流程" % name, "win")
                    self._phase = "运行中"
                    self._deliver_status(st)
                    return True
                self.log("自愈动作「%s」后状态未推进，继续下一个" % name, "warn")
            self._recovery_rounds += 1
            self.log("自愈第 %d 轮 6 个动作都未推进状态，%d 秒后再来一轮（不停机）" %
                     (self._recovery_rounds, self.recovery_gap), "warn")
            self._phase = "自愈中（等待下一轮）"
            self._sleep(self.recovery_gap)
            return True
        finally:
            self._recovery_busy = False

    def _step(self):
        # 「秘境」是幂等状态查询：状态没变时机器人逐字回同样的话，必须允许复用
        # （2026-11-23 凌晨卡死 4 小时的根因，见 send_wait 的 allow_stale 说明）
        b = self.send_wait("秘境", accept=_accept_status, allow_stale=True, timeout=10)
        if not b:
            # 读不到回复：旧逻辑累计到上限就停机；新逻辑转自愈轮询，永不停机。
            self._empty_streak += 1
            self.log("发「秘境」没读到状态回复（%d/%d）"
                     % (self._empty_streak, self.max_empty_reply), "warn")
            if self._empty_streak >= self.max_empty_reply:
                if self._recovery_cycle("连续 %d 次发「秘境」读不到回复" % self.max_empty_reply):
                    return
                self._finished = True
                self._finished_reason = "no_reply"
                self._error = ("连续 %d 次发「秘境」都读不到回复，已停机；"
                               "请确认微信窗口可见、机器人在线后手动重启秘境"
                               % self._empty_streak)
                self._phase = "已停止（读不到秘境回复）"
                self.log(self._error, "error")
            return
        self._empty_streak = 0
        self._deliver_status(b)

    def _deliver_status(self, b):
        """把一份有效的「秘境」状态回复分派到具体动作（从 _step 拆出，供自愈复用）。"""
        b = self._complete_status(b)
        # 状态页常驻上一场镇魂战报：顺手记阵灵掉落（同签名只记一次，用户 2026-11-24）
        try:
            self._note_drops(b, "状态")
        except Exception as exc:       # 记账失败绝不能影响秘境推进
            self.log("阵灵记账失败：%s" % exc, "warn")
        # 「你当前不在秘境中」（通行令用完/手动离开/被踢出）：
        # 自动买通行令重新进入（用户 2026-11-20），买不到才停
        if "不在秘境" in b:
            # 每轮都判「不在秘境」说明重进一直没生效，累计到上限就停机，
            # 避免整晚重复「秘境 → 进入秘境」刷屏
            self._realm_fail_streak += 1
            self._enter_realm()
            return
        # 战败传送后状态页不再是战斗，也要先回血；血 >0 才恢复正常分派。
        if self.data.get("dead") and not self._recover_dead():
            return
        actual = parse_realm(b)
        if actual and actual != self.current_realm():
            if actual in self.realm_order:
                self._switch_realm(actual, "状态回复显示实际界域")
                return
            self.log("实际界域 %s 不在配置 %r，按用户手动游玩处理" % (actual, self.realm_order), "warn")
        # 2026-12-04 用户：超过 5 只怪的秘境任务直接逃跑放弃，不再连战打满
        big = parse_big_kill_progress(b)
        if big:
            self._flee_big_kill_task(big)
            return
        if ("战斗进行中" in b or "秘境战斗未结束" in b
                or ("遭遇" in b and "敌方" in b)):
            # 2026-12-02 用户：状态页明确「战斗进行中，【秘境#a/q/w/e】」时，
            # 上一轮技能回执没读到触发的 2 分钟静默必须解除，否则主循环只会
            # 每 10 秒发一次「秘境」、一条技能都不发，战斗原地卡住。
            # 战斗还在是比「技能没回执」更硬的信号，以它为准继续出手。
            if float(self.data.get("fight_quiet_until") or 0) > time.time():
                self.data.pop("fight_quiet_until", None)
                self._save()
                self.log("状态显示战斗进行中，解除技能静默，继续出手", "warn")
            self._phase = "战斗"
            self.fight()
            return
        # 2026-11-22 23:4x：每个任务都不能放弃，状态页刷出的可接任务直接接。
        if self._accept_offered_task(b):
            return
        # 已接的「上交材料×N」任务：背包够就提交（用户 2026-11-26）
        if self._submit_turnin(b):
            return
        if self._challenge_secret_trial(b):
            return
        # 「遇见故人」事件：接受任务，别跳过（用户 2026-11-20）。
        # 状态页脚菜单常驻「接受任务」字样，只能锚定「遇见故人」。
        # 同一 (界域,地点,探索数) 10 分钟内只接受一次，防提示常驻时刷屏；
        # 超 10 分钟提示还在（可能上一条没被收到）就重发一次
        if "遇见故人" in b:
            if not self.accept_all_tasks and self._skip_kill_task(b):
                # 回退规则：故人给的「打 N 只怪」任务按旧上限跳过
                return
            loc = parse_location(b)
            n = parse_explores(b)
            key = "%s|%s|%s" % (self.current_realm(), loc[1] if loc else "?", n)
            rs = self.realm_state()
            prev = rs.get("friend_accepted") or {}
            if prev.get("key") != key or time.time() - float(prev.get("at", 0)) > 600:
                self._phase = "接受故人任务"
                self.send_wait("接受任务")
                rs["friend_accepted"] = {"key": key, "at": time.time()}
                rs["no_pending_task"] = False
                self.log("遇见故人，已接受任务")
            return
        # 状态回复里「任务已完成」是历史任务留下的常驻行。2026-11-29 用户反馈
        # 「有任务完成也不提交」：旧实现提交一次就永久闭闸，多个任务先后完成时
        # 后面的永远交不了。改成按回执开关：提交成功保持开闸（下一个完成的
        # 任务还能交）；「没有可提交」（常驻历史行的正常回执）才闭闸防刷屏。
        # 2026-11-29 用户截图：秘境试炼完成的文案是「试炼已过，发送【提交任务】
        # 交差，不可再挑战」，没有「任务已完成」字样，单独识别；这是刚完成的
        # 新鲜信号，强制开闸交一次（否则之前因「没有可提交」闭着就漏交了）。
        trial_done = "试炼已过" in b
        # 采集类任务完成（如「采集阴阳阵砂×10（10/10）所需已采齐」）也要强制开闸，
        # 否则之前因「没有可提交」闭闸后，采集完成永远交不了（2026-12-04 用户）。
        prog = parse_task_progress(b)
        if trial_done or "任务已完成" in b or prog:
            rs = self.realm_state()
            now = time.time()
            fresh = False
            if trial_done and now > float(rs.get("trial_cooldown_until") or 0):
                fresh = True  # 新鲜完成信号，强制开闸交一次
            if prog:
                # 同一 (界域,地点,进度) 10 分钟内只强制开闸一次，防状态页常驻刷屏
                loc = parse_location(b)
                key = "%s|%s|%s/%s" % (self.current_realm(),
                                       loc[1] if loc else "?", prog[0], prog[1])
                prev = rs.get("gather_done") or {}
                if prev.get("key") != key or now - float(prev.get("at", 0)) > 600:
                    fresh = True
                    rs["gather_done"] = {"key": key, "at": now}
            if fresh:
                rs["no_pending_task"] = False
            if not rs.get("no_pending_task"):
                self._phase = "提交任务"
                reply = self.send_wait("提交任务", accept=_accept_submit)
                if reply and "没有可提交" not in reply and not _is_status_page(reply):
                    # 提交成功：闸保持打开，下一个完成的任务继续交
                    self.log("已发送「提交任务」：%s" % reply[:40])
                else:
                    # 「没有可提交」（常驻历史行的正常回执）或回执读不出 →
                    # 闭闸防刷屏；接受新任务时自动重新打开。
                    # 试炼状态残留时每轮都会强开闸，加 10 分钟冷却防反复白发
                    rs["no_pending_task"] = True
                    if trial_done:
                        rs["trial_cooldown_until"] = time.time() + 600
                    self.log("没有可提交的任务（回执：%s），忽略常驻「任务已完成」行"
                             % ((reply or "空")[:30]))
                return
        # 状态页直接回「没有可提交的秘境任务」：把提交闸关上就行，继续走后面的
        # 流程；旧实现没有这个分支，会落到末尾「状态回复未识别」白睡 20 秒
        # （2026-12-04 实机 13:25 复现，回执还把 @龙霸天 识别成 @kingx）。
        if "没有可提交" in b:
            self.realm_state()["no_pending_task"] = True
            return
        # 采集任务目的地提示：只在已抵达时发「搜索资源」；未抵达交还主流程，
        # 由攻略路线带着走、每站照常探索（2026-12-05：旧版每轮抢跑赶路，
        # 提示常驻期间沿途站点全不探索，一天跑不完一界）。
        if self._gather_task_step(b):
            return
        # 状态回复里也会常驻「发现超远距传送阵，【进入传送阵】」，
        # 不只在探索事件里出现，这里直接进（镇魂 BOSS 都在传送阵后面）
        if "传送阵" in b and "进入传送阵" in b:
            self._phase = "发现传送阵"
            self._hall(b)
            return
        if "发现资源" in b and "搜索资源" in b:
            self._phase = "采集资源"
            self.send_wait("搜索资源")
            return
        secs = parse_travel_secs(b)
        if "途中不能探索" in b or "预计到达" in b:
            self._phase = "赶路中"
            # 赶路这几分钟原本空等：请调度器插一轮世界boss（2026-11-23）。
            # 只置标志，真正执行仍走调度器的后台线程与去重，不会和秘境抢发送锁。
            scheduler.request_worldboss_from_mission("秘境状态赶路")
            self._sleep(secs + 15 if secs else 300)
            return
        loc = parse_location(b)
        n = parse_explores(b)
        if loc and n is not None:
            # 位置突变复核：上一次在 A，这次突然读成 B，而 B 又不是刚发往的
            # 目的地（赶路到达），大概率是读到了旧状态块 / 别人的回复。
            # 直接相信会按路线表取 B 的下一站发出去（12-02 22:46 在 7 却发
            # 前往#16）。第一轮只记候选并退出，下一轮读到同一个 B 才接受。
            prev = self._loc[1] if self._loc else None
            if prev is not None and loc[1] != prev and loc[1] != self._travel_target:
                if self._loc_suspect != loc[1]:
                    self._loc_suspect = loc[1]
                    self.log("地点 %02d→%02d 突变（上次前往目标 %s），先复核状态再按路线走"
                             % (prev, loc[1],
                                self._travel_target if self._travel_target else "无"), "warn")
                    return
                self.log("地点 %02d 连续两轮读到，确认换点" % loc[1])
            self._loc_suspect = None
            self._sync_location(loc, n)
            # 状态里探索数可能还没到上限，但该地点今天已被判定「反复搜寻、无新发现」，
            # 就不用再发「探索地点」，直接换地点（2026-11-23）。
            exhausted = (self.realm_state().get("exhausted") or {}).get(
                str(loc[1])) == datetime.now().strftime("%Y-%m-%d")
            limit = self._explore_limit()
            if n < limit and not exhausted:
                self._explore()
            else:
                nxt = self._route_next()
                if nxt is not None:
                    if n < limit:
                        self.log("地点%s 收到探尽回执，视为探索 3/3，按路线前往#%02d"
                                 % (loc[1], nxt))
                    else:
                        self.log("地点%s 探索 %d/%d 已满，按路线前往#%02d"
                                 % (loc[1], n, limit, nxt))
                self._move()
        elif b:
            self.log("状态回复未识别：%s" % b[:60], "warn")
            self._sleep(20)

    def _accept_offered_task(self, blob):
        """一律接受可接任务（击杀/秘境试炼/故人/其他新任务），不再跳过或放弃。

        返回 True 表示该回复已处理。同一 (界域,地点,探索数) 10 分钟内只发一次，
        避免状态页常驻「接受任务」提示时刷屏。
        """
        if not self.accept_all_tasks:
            return False
        list_offer = parse_task_list_offer(blob)
        offered = (
            parse_kill_task(blob) is not None
            or parse_secret_trial_offer(blob)
            or parse_side_task_offer(blob)
            or list_offer is not None
            or "遇见故人" in blob
            or ("新任务" in blob and "可接" in blob)
        )
        if not offered:
            return False
        rs = self.realm_state()
        loc = parse_location(blob)
        ex = parse_explores(blob)
        key = "%s|%s|%s" % (self.current_realm(), loc[1] if loc else "?", ex)
        day = datetime.now().strftime("%Y-%m-%d")
        if list_offer:
            key += "|" + list_offer
            reject_key = "%s|%s" % (self.current_realm(), list_offer)
            rejected = rs.get("task_rejected") or {}
            if (rejected.get("day") == day
                    and reject_key in (rejected.get("keys") or [])):
                # 常驻清单不能吞掉主流程；等任务完成信号触发提交。
                return False
        prev = rs.get("task_accepted") or {}
        if prev.get("key") == key and time.time() - float(prev.get("at", 0)) < 600:
            return True
        rs["task_accepted"] = {"key": key, "at": time.time()}
        rs["no_pending_task"] = False
        self._phase = "接受任务"
        reply = self.send_wait("接受任务")
        if (list_offer and reply and "不能添加任务" in reply
                and ("已经完成" in reply or "正在进行中" in reply)):
            rejected = rs.get("task_rejected") or {}
            if rejected.get("day") != day:
                rejected = {"day": day, "keys": []}
            if reject_key not in rejected["keys"]:
                rejected["keys"].append(reject_key)
            rs["task_rejected"] = rejected
            self._save()
            # 回执无法区分「已接未完成」和「今日已完成」：先尝试提交一次；
            # 没有可提交就保留任务，后续完成信号仍会打提交闸。
            self._phase = "提交任务"
            submit = self.send_wait("提交任务", accept=_accept_submit)
            if submit and "没有可提交" not in submit and not _is_status_page(submit):
                self.log("任务 %s 已存在，已提交：%s" % (list_offer, submit[:40]))
            else:
                self.log("任务 %s 已接或今日已完成，当天不再重复接取，等待完成信号"
                         % list_offer, "warn")
            return True
        self.log("接受任务（所有任务都不放弃）")
        return True

    def _submit_turnin(self, blob):
        """秘境「上交材料×N」任务：背包够就发「提交物品」，不够保留、不放弃。

        用户 2026-11-26 贴的面板：
          【神兵使】上交百炼玄铁×30（0/30）
          背包【百炼玄铁】95/30，发送【提交物品】上交；不够或不想做可【放弃任务】
        背包读不出/不够都不发指令（也不发「放弃任务」），让主流程继续探索/换点；
        同一 (界域,地点,材料×数量) 10 分钟只提交一次，防提示常驻时刷屏。
        """
        if not self.turnin_auto:
            return False
        task = parse_turnin_task(blob)
        if not task:
            return False
        have, need = task.get("have"), task["need"]
        tag = "%s×%d" % (task["item"], need)
        if have is None:
            self.log("上交任务 %s：背包数量读不出，本轮不提交（任务保留）" % tag, "warn")
            return False
        if have < need:
            self.log("上交任务 %s：背包只有 %d，不够，保留任务不放弃" % (tag, have), "warn")
            return False
        loc = parse_location(blob)
        key = "%s|%s|%s" % (self.current_realm(), loc[1] if loc else "?", tag)
        rs = self.realm_state()
        prev = rs.get("turnin_submitted") or {}
        if prev.get("key") == key and time.time() - float(prev.get("at", 0)) < 600:
            # 刚提交过：不重发，但也不能吞掉主流程（否则面板文字还在时原地卡 10 分钟）
            return False
        rs["turnin_submitted"] = {"key": key, "at": time.time()}
        rs["no_pending_task"] = False
        self._phase = "提交物品"
        self.send_wait("提交物品", accept=_accept_submit)
        self.log("上交任务 %s：背包 %d ≥ %d，已发送「提交物品」" % (tag, have, need))
        return True

    def _must_gather_task(self, blob):
        """是否「必做」采集任务（北冥寒珠等）。关键词可用 config mission.must_gather 覆盖。"""
        sec = getattr(self.cfg, "mission", None) or {}
        keys = sec.get("must_gather") or MUST_GATHER_DEFAULT
        return any(k in (blob or "") for k in keys)

    def _must_gather_travel(self, hint, blob):
        """必做采集任务：沿路线一站站赶到目的地（用户 2026-12-13）。

        游戏不允许跳站（「只能沿路线前往下一站」）：
        - 回复里带「路线1-2-6-…」时解析并缓存，按顺序发「前往#下一站」；
        - 还没有路线时先试「前往#目的地」，被拒的回执里就带路线，下一轮起逐站走。
        防死循环：20 秒一发；连续 4 次地点没变化（没走动）冷却 10 分钟交还探索。
        """
        rs = self.realm_state()
        key = "%s|%s|%02d" % (self.current_realm(), hint["place"], hint["no"])
        st = rs.get("must_gather") or {}
        now = time.time()
        if st.get("key") != key:
            st = {"key": key, "fails": 0, "at": 0, "cooldown": 0, "last_no": None}
            rs["must_gather"] = st
        route = parse_route(blob) or rs.get("route") or self.route
        if route:
            rs["route"] = route
        if now < float(st.get("cooldown") or 0):
            return False
        if now - float(st.get("at") or 0) < 20:
            self._phase = "必做采集：赶路中"
            self._sleep(10)
            return True
        loc = parse_location(blob)
        here = loc[1] if loc else None
        if here is not None and here == st.get("last_no"):
            st["fails"] = int(st.get("fails") or 0) + 1
        else:
            st["fails"] = 0
        st["last_no"] = here
        if int(st.get("fails") or 0) >= 4:
            st["cooldown"] = now + 600
            st["fails"] = 0
            st["at"] = now
            self._save()
            self.log("必做采集【%s】赶路无进展，冷却 10 分钟交还探索" % hint["place"], "warn")
            return False
        target = int(hint["no"])
        nxt = target
        if route and here in route and target in route and here != target:
            nxt = self._route_step_toward(here, target)
        st["at"] = now
        self._save()
        self._phase = "必做采集：前往【%s】（%02d）" % (hint["place"], target)
        self.log("必做采集：当前 %s，发「前往#%02d」（目标 %02d）" % (here, nxt, target))
        self._travel_target = nxt
        b = self.send_wait("前往#%02d" % nxt, accept=_accept_travel)
        # 赶路要 3~6 分钟，等按到达时间睡过去；不然 20 秒后地点还没变就
        # 被当成「赶路无进展」连记 4 次失败，直接进 10 分钟冷却（2026-12-19）。
        secs = parse_travel_secs(b) if b else None
        if secs and "只能沿路线" not in (b or ""):
            scheduler.request_worldboss_from_mission("秘境必做采集前往#%02d 赶路" % nxt)
            self._sleep(secs + 15)
        else:
            self._sleep(20)
        return True

    def _gather_task_step(self, blob):
        """采集任务顺路完成：只在已抵达目的地时发「搜索资源」。

        2026-12-05 用户：旧实现每轮抢跑发「前往#下一站」，主流程的探索/换点被
        永久挤掉——沿途站点只赶路不探索（青丘山停在 2/3、18/19 一整天 0 次），
        一天连一界都跑不完。现在不在目的地时直接交还主流程：按攻略路线走、
        每站照常探索补满，端点折返，顺路就会经过采集目的地。
        - 已在目的地：发「搜索资源」，45 秒内不重复（提示在状态页常驻）；
          连续 4 次提示仍在就先放一边，10 分钟内回正常探索/换点。
        """
        hint = parse_task_travel_hint(blob)
        if not hint or "搜索资源" not in blob:
            return False
        loc = parse_location(blob)
        here = loc[1] if loc else None
        if here != hint["no"]:
            # 2026-12-13 用户：北冥寒珠等必做采集任务要主动赶路过去做；
            # 其余采集任务仍不额外发「前往#N」，交还主流程按路线探索前进，
            # 否则采集提示常驻期间沿途所有点都不会再探索。
            if self._must_gather_task(blob):
                return self._must_gather_travel(hint, blob)
            return False
        rs = self.realm_state()
        key = "%s|%s|%02d" % (self.current_realm(), hint["place"], hint["no"])
        st = rs.get("gather_hint") or {}
        if st.get("key") != key:
            st = {"key": key, "tries": 0, "at": 0}
            rs["gather_hint"] = st
        now = time.time()
        last = float(st.get("at") or 0)
        if now - last < 45:
            self._phase = "采集任务（等待回执）"
            self._sleep(30)
            return True
        if int(st.get("tries") or 0) >= 4:
            if now - last < 600:
                return False
            st["tries"] = 0
        st["tries"] = int(st.get("tries") or 0) + 1
        st["at"] = now
        self._save()
        self._phase = "采集任务：搜索资源"
        self.log("已在【%s】，发送「搜索资源」采集任务材料" % hint["place"])
        self.send_wait("搜索资源", accept=_accept_resource)
        return True

    def _challenge_secret_trial(self, blob):
        """当前任务是「通过秘境试炼(0/1)」→ 发「秘境试炼」开始挑战。

        用户 2026-11-23：这条指令以前一直发不出去（连白名单都没放行），现在补上。
        同一 (界域,地点,探索数) 10 分钟内只发一次；发过之后即使提示常驻也
        **不再吞掉主流程**（return False 让探索/换点继续），避免又卡在原地。
        """
        if not self.accept_all_tasks or not parse_secret_trial_challenge(blob):
            return False
        rs = self.realm_state()
        loc = parse_location(blob)
        ex = parse_explores(blob)
        key = "%s|%s|%s" % (self.current_realm(), loc[1] if loc else "?", ex)
        prev = rs.get("trial_challenged") or {}
        if prev.get("key") == key and time.time() - float(prev.get("at", 0)) < 600:
            return False
        rs["trial_challenged"] = {"key": key, "at": time.time()}
        rs["no_pending_task"] = False
        self._phase = "挑战秘境试炼"
        self.send_wait("秘境试炼")
        self.log("当前任务是秘境试炼，已发送「秘境试炼」开始挑战")
        return True

    def _skip_kill_task(self, blob):
        """命中「打 N 只怪」的可接任务 → 不接，直接再探索一次地点。

        返回 True 表示这个回复已处理，调用方不要再发「接受任务」。
        同一 (界域, 地点, 探索数, 数量) 10 分钟内只补发一次「探索地点」：
        任务提示会在状态页常驻，不去重会把「探索地点」刷成死循环。
        """
        n = parse_kill_task(blob)
        if n is None:
            return False
        if n == KILL_TASK_UNKNOWN:
            if not self.kill_task_unknown_skip:
                return False
            reason = "击杀数量读不出"
        elif n <= self.kill_task_accept_max:
            return False
        else:
            reason = "需击杀 %d 只怪（可接上限 %d）" % (n, self.kill_task_accept_max)
        rs = self.realm_state()
        loc = parse_location(blob)
        ex = parse_explores(blob)
        key = "%s|%s|%s|%s" % (self.current_realm(), loc[1] if loc else "?", ex, n)
        prev = rs.get("kill_task_skipped") or {}
        if prev.get("key") == key and time.time() - float(prev.get("at", 0)) < 600:
            self.log("跳过击杀任务（%s）：本轮已处理，不再补发指令" % reason)
            return True
        rs["kill_task_skipped"] = {"key": key, "at": time.time()}
        self._phase = "跳过击杀任务"
        self.log("不接击杀任务（%s），直接探索地点" % reason, "warn")
        self.send_wait("探索地点", accept=_accept_explore)
        return True

    def _explore(self):
        self._phase = "探索中"
        b = self.send_wait("探索地点", accept=_accept_explore)
        if not b:
            return
        # 2026-11-23 用户：「此地已经被你反复搜寻，暂时没有新的发现」= 此地已探尽，
        # 该去下一个地点了。以前这句被当成「没回复」→ 原地反复发「探索地点」死循环。
        # 处理：把当前地点记为「今日已探尽」，再前往下一个地点；后续状态里即便
        # 探索数还没到 max，也不会再对这个地点发「探索地点」。
        if "反复搜寻" in b or "没有新的发现" in b:
            loc = self._loc
            if loc:
                rs = self.realm_state()
                rs.setdefault("exhausted", {})[str(loc[1])] = datetime.now().strftime("%Y-%m-%d")
                rs["counts"][loc[1]] = max(self._explore_limit(),
                                           int(rs["counts"].get(loc[1]) or 0))
                self._explores = rs["counts"][loc[1]]
                self._save()
            self.log("此地已被反复搜寻、暂无新发现 → 前往下一个地点", "warn")
            self._phase = "此地已探尽，换地点"
            self._move()
            return
        # 「换地点」交给下一轮「秘境」状态统一判定：探索回复常同时带任务/
        # 资源提示，在这里直接 _move 会吞掉接任务去重，也可能绕过 3 次检查。
        if "传送阵" in b:
            self._phase = "发现传送阵"
            self._hall(b)
        elif "遭遇" in b:
            self._phase = "战斗"
            self.fight()
        elif "灵材" in b or "发现资源" in b:
            self._phase = "采集资源"
            self.send_wait("搜索资源", accept=_accept_resource)
        elif self._accept_offered_task(b):
            # 2026-11-22 23:4x：一律接任务，不再跳过或放弃
            return
        elif self._challenge_secret_trial(b):
            # 2026-11-23：当前任务是试炼时发「秘境试炼」开始挑战
            return
        elif self._skip_kill_task(b):
            # 回退规则：要打很多怪物的任务不接，_skip_kill_task 已补发「探索地点」
            return
        elif "新任务" in b and "完成地点探索" in b:
            self._phase = "接受任务"
            self.send_wait("接受任务")
            self.realm_state()["no_pending_task"] = False
        elif "遇见故人" in b:
            self._phase = "接受故人任务"
            self.send_wait("接受任务")
            self.realm_state()["no_pending_task"] = False

    def _skill_ready(self):
        b = self.send_wait("技能", accept=_accept_skill)
        if not b:
            return {}
        # 用户 2026-11-25：面板里 cd:HH:MM:SS 的真实到点时间同步进共用池，
        # 让世界boss也知道秘境刚放过哪些技能（反之亦然）。
        scheduler._apply_shared_skill_board(self.cfg, b)
        return scheduler.parse_skill_board(b)

    def _skill_ready_or_all(self):
        """「技能」面板读不出时四个技能都按可尝试处理。

        用户 2026-12-04：面板 OCR 残缺/「技能」无回复时不能只剩 a 能发，
        q/w/e 也要能出手；真在冷却的由共用池挡住，放空的会写回池子。
        """
        return self._skill_ready() or {k: True for k in SKILL_ORDER}

    def _hp_now(self):
        """查一次「状态」拿 (当前血量, 上限)；读不出返回 None。"""
        b = self.send_wait("状态", accept=_accept_hp)
        return scheduler.parse_hp(b or "")

    def _maybe_heal(self, hp_hint=None):
        """血量低于阈值先回血（用户 2026-11-20：「状态」查血量，「回血」回血）。

        回血有冷却：发过一次记 heal_cast（存 mission.json 跨战斗保留），冷却内
        不查也不重发；「状态」读不出血量就不回血，不影响战斗。
        2026-11-27：回血回执带「技能冷却：07:29:00」（墙钟到点），按它记冷却，
        别按本地固定 600 秒——游戏冷却更长时会被反复拒绝，短时又会白等。
        2026-12-18：技能回复已带双方血量；低血时直接用回复里的我方气血回血，
        不再插入「状态」查询，避免串回复或额外等待导致未及时回血。
        """
        raw = self.cfg.raw.get("mission") or {}
        heal_below = float(raw.get("heal_below_ratio", 0.5) or 0.5)
        heal_cd = int(raw.get("heal_cd_sec", 600) or 600)
        if time.time() < float(self.data.get("heal_cast") or 0):
            return
        if hp_hint:
            hp = hp_hint
        else:
            b = self.send_wait("状态", accept=_accept_hp)
            hp = scheduler.parse_hp(b or "")
        if hp:
            self._hp_max = hp[1]       # 战斗回执只有当前气血时，用它判断是否低于 50%
        if not hp or hp[0] >= hp[1] * heal_below:
            return
        rb = self.send_wait("回血", accept=_accept_heal)
        until = scheduler.parse_heal_cd_at(rb or "")
        self.data["heal_cast"] = until or (time.time() + heal_cd)
        self._save()
        self.log("血量 %d/%d 低于阈值，已发「回血」%s"
                 % (hp[0], hp[1],
                    "（冷却到 %s）" % time.strftime("%H:%M", time.localtime(until))
                    if until else ""))

    def _recover_dead(self):
        """战败后先恢复血量；True=已恢复，False=本轮停手等待。"""
        hp = self._hp_now()
        if not hp or hp[0] <= 0:
            self._maybe_heal()
            self.log("气血 0（战败被传送回），本场不发技能，等回血", "warn")
            # 可中断等待：回血冷却期间不刷状态，也不转去探索/赶路。
            self.stop_flag.wait(90)
            return False
        self.data.pop("dead", None)
        self._save()
        self.log("气血恢复到 %d/%d，继续战斗" % hp)
        return True

    def _flee_big_kill_task(self, prog):
        """击杀任务超过 5 只：按用户 2026-12-04 规则直接秘境逃跑放弃。"""
        last = float(self.data.get("flee_kill_at") or 0)
        self.log("任务进度 %d/%d（需击杀 %d 只，超过 %d 只），按用户规则发「秘境逃跑」"
                 % (prog[0], prog[1], prog[1], FLEE_KILL_TOTAL), "warn")
        if time.time() - last > 30:      # 逃生失败时别每轮刷屏
            self.data["flee_kill_at"] = time.time()
            self._save()
            try:
                self.send_wait("秘境逃跑", accept=_accept_any)
            except Exception as exc:
                self.log("发送「秘境逃跑」失败：%s" % exc, "warn")
        self._sleep(5)

    def fight(self, max_hits=12):
        # 用户 2026-11-26：摘星楼进行中，秘境不发技能（摘星/秘境/世界boss 同一组
        # 技能共用冷却），等摘星收工（阵亡回血打完本层）再打，避免抢冷却白等。
        # 用可中断的等待挡住主循环空转；点了停止立刻退出。
        if scheduler.zhaixing_active(self.cfg):
            self.log("摘星楼进行中，本场秘境不发技能")
            self.stop_flag.wait(120)
            return None
        # 上一场战败后先确认血量；读不出或仍为 0 都只回血，不发技能。
        if self.data.get("dead") and not self._recover_dead():
            return "died"
        # 连续几条技能都没回复（多半技能全在冷却/人已倒地）：静默 2 分钟，
        # 否则主循环每轮都会重新进 fight 再连发三条。
        if time.time() < float(self.data.get("fight_quiet_until") or 0):
            return None
        misses = 0
        skill_uses = 0       # 本轮已发技能数，满 4 个就重查一次「技能」冷却
        total_hits = 0       # 连战总出手数（击杀任务会连打多只，防无限刷）
        # 血量低先回血（回血有冷却，一场战斗最多试一次）
        self._maybe_heal()
        # 面板是静态数值，开局查一次即可；放空的技能本场不再放
        ready = self._skill_ready_or_all()
        # 跨战斗冷却走秘境+世界boss共用池（用户 2026-11-25）：技能放空
        # （CD 中不回复）后写进共用池，下一场战斗与世界boss都避开它。
        for _ in range(max_hits):
            if self.stop_flag.is_set():
                return None
            # 2026-12-14：连战循环内也要让路摘星楼——入口检查后才开打的战斗，
            # 摘星 active 时继续出手会抢共用冷却、把摘星回执刷出消息区。
            if scheduler.zhaixing_active(self.cfg):
                self.log("摘星楼进行中，中断本场秘境连战")
                return None
            if total_hits >= 80:
                self.log("连战已出手 80 次，先回主循环重新读状态", "warn")
                return None
            # 2026-12-02 用户：打完四个技能就发「技能」看冷却，好了继续放；
            # 不要用过一次 q/w/e 就整场再也不放。
            if skill_uses >= 4:
                ready = self._skill_ready_or_all()
                skill_uses = 0
            now = time.time()
            shared_ready, _ = scheduler._shared_skills_ready(
                self.cfg, [k for k, v in ready.items() if v], now=now)
            usable = {k: v for k, v in ready.items()
                      if k == "a" or k in shared_ready}
            key = pick_skill(usable)
            # a 也标记本轮已用，否则永远优先 a，轮不到 q/w/e；
            # 全部不可用或冷却时 pick_skill 仍保留免费 a 兜底。
            ready[key] = False
            b = self.send_wait("秘境#%s" % key, accept=_accept_battle)
            skill_uses += 1
            total_hits += 1
            if not b:
                if key != "a":
                    scheduler._mark_shared_skill_cd(self.cfg, [key], now=now)
                misses += 1
                if misses >= 3:
                    self.data["fight_quiet_until"] = time.time() + 120
                    self._save()
                    return None
                continue
            misses = 0
            # 2026-12-01 用户：「秘境战斗未结束。发送【秘境#a/q/w/e】出手」= 战斗还在
            # 继续，要接着放技能：不计 miss、不静默、不退出，直接进入下一击。
            # 仍在 for range(max_hits) 内，不会无限刷。
            big = parse_big_kill_progress(b)
            if big:
                self._flee_big_kill_task(big)
                return "fled"
            if "秘境战斗未结束" in b or "请先完成秘境" in b:
                continue
            if _battle_dead(b):
                self.data["dead"] = True
                self.data["dead_at"] = time.time()
                self._save()
                self.log("秘境战败：气血 0，被传送回，停手等回血", "warn")
                self._maybe_heal()       # 当场状态确认并回血，不等下一次战斗
                return "died"
            realm_hp = _battle_realm_hp(b)
            if realm_hp:
                current, maximum = realm_hp
                maximum = maximum or getattr(self, "_hp_max", 0)
                if maximum and current < maximum * 0.5:
                    self._maybe_heal((current, maximum))   # 直接按战斗回复回血，再发下一技能
            if has_win(b):
                self.log("战斗胜利")
                try:
                    self._note_drops(b, "战斗")
                except Exception as exc:      # 记账失败不影响战斗流程
                    self.log("阵灵记账失败：%s" % exc, "warn")
                # 2026-12-02 用户：击杀类任务（任务进度 15/20）打完一只就立刻
                # 打下一只，直到够数，不退回主循环等下一轮。同一条回执里已带
                # 「⚠️ 遭遇【守关凶物】/ 敌方气血」，说明下一只已经接上。
                prog = parse_task_progress_any(b)
                if prog and prog[0] < prog[1] and ("遭遇" in b or "敌方气血" in b):
                    self.log("任务进度 %d/%d 未完成，立刻继续打下一只" % prog)
                    misses = 0
                    ready = self._skill_ready_or_all()   # 打下一只前先刷新冷却
                    skill_uses = 0
                    continue
                return "won"
            if "敌方剩余" in b:
                rem = parse_remain(b)
                if rem is not None and rem <= 0:
                    return "won"
            elif "造成" not in b:
                return None
        return None

    # ---- 挑战镇魂配置（控制台可改，用户 2026-11-22 23:45）----

    def zhenhun_mode(self):
        """当前打法：all（循环重复）/ once（各打一遍）/ fill（再补 2~10）。"""
        if self.zhenhun_all:
            return "all"
        return "once" if self.targets_only else "fill"

    @staticmethod
    def _mode_flags(mode):
        try:
            return ZHENHUN_MODES[str(mode)]
        except KeyError:
            raise ValueError("未知的镇魂打法：%r（可选 %s）"
                             % (mode, " / ".join(ZHENHUN_MODES)))

    def _apply_cfg_override(self):
        """把控制台存的覆盖叠到 config 读出的值上；存了非法值就当没配，不炸运行。

        每次都从 config 基线重算，所以网页上把清单清空保存就能干净地回退配置，
        不会残留上一次的覆盖值。
        """
        self.targets = list(self._cfg_targets)
        self.zhenhun_all, self.targets_only = self._cfg_mode
        ov = self.data.get("cfg_override") or {}
        try:
            tgt = clean_zhenhun_targets(ov.get("zhenhun_targets"))
        except ValueError:
            tgt = []
        if tgt:
            self.targets = tgt
        mode = ov.get("zhenhun_mode")
        if mode in ZHENHUN_MODES:
            self.zhenhun_all, self.targets_only = ZHENHUN_MODES[mode]
        # 回复归属（2026-11-23 17:50 用户：做成可配置）：只认这些 @ 称呼的块
        self.reply_mentions = list(self._cfg_reply_mentions)
        try:
            mentions = clean_reply_mentions(ov.get("reply_mentions"))
        except ValueError:
            mentions = []
        if mentions:
            self.reply_mentions = mentions

    def reply_cfg(self):
        """控制台「回复识别」用的快照：生效称呼、来源、机器人昵称。"""
        ov = self.data.get("cfg_override") or {}
        return {
            "mentions": list(self.reply_mentions),
            "source": "ui" if ov.get("reply_mentions") else "config",
            "defaults": list(self._cfg_reply_mentions),
            "from": list(self.reply_from),
        }

    def set_reply_cfg(self, mentions):
        """控制台保存「只认 @ 我的哪些称呼」：立刻生效并写进 mission.json。

        mentions 为空（空串/空列表）= 撤销覆盖、回退 config.yaml；非法值抛
        ValueError 由前端提示。改完不用重启秘境，下一块回复就按新称呼归属。
        """
        clean = clean_reply_mentions(mentions)
        with self._cfg_lock:
            ov = dict(self.data.get("cfg_override") or {})
            if clean:
                ov["reply_mentions"] = clean
            else:
                ov.pop("reply_mentions", None)
            if ov:
                self.data["cfg_override"] = ov
            else:
                self.data.pop("cfg_override", None)
            self._apply_cfg_override()
            self._save()
            out = self.reply_cfg()
        self._foreign_logged = ""       # 换了称呼，之前提醒过的名字要能再提醒一次
        return out

    def zhenhun_cfg(self):
        """控制台卡片/表单用的快照：生效清单、打法、游标、哪一项来自 UI 覆盖。"""
        ov = self.data.get("cfg_override") or {}
        rs = self.realm_state()
        mode = self.zhenhun_mode()
        return {
            "targets": list(self.targets),
            "mode": mode,
            "mode_label": ZHENHUN_MODE_LABELS.get(mode, ""),
            "modes": [{"key": k, "label": ZHENHUN_MODE_LABELS[k]} for k in ZHENHUN_MODES],
            "cursor": int(rs.get("zhenhun_cursor", 0) or 0),
            "done": list(rs.get("targets_done") or []),
            "targets_source": "ui" if ov.get("zhenhun_targets") else "config",
            "mode_source": "ui" if ov.get("zhenhun_mode") in ZHENHUN_MODES else "config",
        }

    def set_zhenhun_cfg(self, targets=None, mode=None):
        """控制台「挑战镇魂」保存：立刻对运行中的秘境生效，并写进 mission.json。

        targets/mode 传 None = 该项不动；传空列表 / 空串 = 撤销该项覆盖，
        回退 config.yaml。编号非法或打法未知抛 ValueError（前端直接提示）。
        """
        clean_tgt = None
        if targets is not None:
            clean_tgt = clean_zhenhun_targets(targets)
        if mode not in (None, ""):
            self._mode_flags(mode)          # 先校验，避免只写进去一半
        with self._cfg_lock:
            ov = dict(self.data.get("cfg_override") or {})
            if targets is not None:
                if clean_tgt:
                    ov["zhenhun_targets"] = clean_tgt
                else:
                    ov.pop("zhenhun_targets", None)
            if mode is not None:
                if mode:
                    ov["zhenhun_mode"] = mode
                else:
                    ov.pop("zhenhun_mode", None)
            if ov:
                self.data["cfg_override"] = ov
            else:
                self.data.pop("cfg_override", None)
            self._apply_cfg_override()
            self._save()
            out = self.zhenhun_cfg()
        self.log("挑战镇魂配置已更新：%s（%s）"
                 % ("、".join(str(t) for t in out["targets"]), out["mode_label"]), "warn")
        return out

    def _next_zhenhun(self):
        """全打模式：按 targets 列表依次循环（当前 1/3/6），返回本次编号并推进游标。

        游标存的是列表索引，放在当前界域状态里（换界重置），打完一轮回到第一个。
        这三个镇魂可重复打，打过也照打，靠游标轮转反复刷奖励。
        """
        cycle = self.targets or [1]
        rs = self.realm_state()
        idx = int(rs.get("zhenhun_cursor", 0) or 0)
        target = cycle[idx % len(cycle)]
        rs["zhenhun_cursor"] = (idx + 1) % len(cycle)
        return target

    def _hall(self, blob=None):
        rs = self.realm_state()
        # 2026-11-29 用户：游戏回复「❌ 此处没有启动的传送阵」= 当前地点传送阵
        # 未激活。状态页常驻「发现超远距传送阵，【进入传送阵】」提示会每轮触发
        # 进阵尝试，按地点记住被拒，同地点不再反复白发，换地点自动重试。
        loc = parse_location(blob or "") or self._loc
        num = loc[1] if loc else None
        if num is not None and rs.get("hall_missing_loc") == num:
            self.log("地点%d传送阵未启动已记住，本轮跳过" % num)
            return
        entered = False
        b = self.send_wait("进入传送阵", accept=_accept_hall)
        if not b or any(k in b for k in ("无法", "不可", "失败", "没有启动", "此处没有")):
            # 2026-11-29 用户反馈进阵没打镇魂：把游戏原话记下来才能区分
            # 「附近没有传送阵（超远距常驻提示）」还是别的拒绝原因
            self.log("传送阵入口未确认（回复：%s），仍按用户规则挑战镇魂"
                     % ((b or "空")[:60]), "warn")
        else:
            entered = True
        # 用户 2026-11-22 23:43：进阵必打镇魂，按 targets 列表循环，忽略 done，
        # 永不因「打过了」放弃传送阵（镇魂可重复打，金币/阵灵奖励）。
        # 清单与打法现在可以在控制台秘境页自己配（set_zhenhun_cfg）：清单存在
        # mission.json → cfg_override，优先级高于 config.yaml，改完立即生效。
        # 三种打法的差异：all 循环重复打；once 各打一遍就放弃；
        # fill 打完清单再补 2~10。
        if self.zhenhun_all:
            target = self._next_zhenhun()
        else:
            # 镇魂进度按界域记（每界各有一套镇魂殿），换界后从头挑战
            done = set(self.realm_state().get("targets_done") or [])
            order = [t for t in self.targets if t not in done]
            if not self.targets_only:
                order += [n for n in range(1, 11) if n not in done and n not in self.targets]
            if not order:
                self.send_wait("放弃传送阵")
                return
            target = order[0]
        self._phase = "挑战镇魂#%d" % target
        b = self.send_wait("挑战镇魂#%d" % target, accept=_accept_battle)
        if not b:
            # 用户 2026-11-29：没收到回复=没触发战斗（阵外/冷却等），等下轮；
            # 若进阵也没被确认，把该地点记入节流，避免状态轮询每轮白发两条
            if not entered and num is not None:
                rs["hall_missing_loc"] = num
            self.log("镇魂#%d 未触发战斗，等状态重查" % target, "warn")
            return
        if any(k in b for k in ("无法", "不可", "失败")):
            if entered:
                # 已确认在阵内：明确不可打才跳过该编号，换下一个（用户 2026-11-20）
                self.realm_state().setdefault("targets_done", []).append(target)
                self._save()
                self.log("镇魂#%d 无法挑战，跳过换下一个" % target, "warn")
            else:
                # 未确认进阵时的被拒不标记已打（否则真镇魂会永久错过）
                if num is not None:
                    rs["hall_missing_loc"] = num
                self.log("未确认进阵，镇魂#%d 被拒（回复：%s），不标记已打"
                         % (target, (b or "空")[:40]), "warn")
            return
        if self.fight() == "won":
            rs = self.realm_state()
            if target not in rs.get("targets_done", []):
                rs.setdefault("targets_done", []).append(target)
            self.log("镇魂#%d 挑战成功" % target, "win")
            self._save()

    def _route_next(self):
        """攻略路线：始终正向走下一站；走到最后一站就回到第一站继续。

        2026-12-19 用户：不回退，走完整条路径。以前到端点折返（4→8 往回走），
        现在 4→1 从头继续走完整条路线。
        """
        return self._route_neighbor(self._loc[1] if self._loc else None)[0]

    def _route_dir(self):
        """当前行走方向：1 正向、-1 反向。"""
        return 1 if int(self.realm_state().get("route_dir") or 1) >= 0 else -1

    def _flip_route_dir(self):
        rs = self.realm_state()
        rs["route_dir"] = -self._route_dir()
        # 折返时给「反复搜寻」的点一次重试机会，别让它当天被永久跳过
        rs["exhausted"] = {}
        self._save()

    def _route_neighbor(self, cur):
        """返回 (下一站, 是否走完一轮到末站)。只读，不反方向。"""
        if self._route_degraded or not self.route or cur not in self.route:
            return None, False
        if len(self.route) < 2:
            return None, False
        idx = self.route.index(cur)
        if idx + 1 < len(self.route):
            return self.route[idx + 1], False
        return self.route[0], True

    def _route_step_toward(self, here, target):
        """闭环路线上去 target 较近方向的下一站（必做采集赶路用）。"""
        route = self.route
        if not route or here not in route or target not in route or here == target:
            return None
        n = len(route)
        i, t = route.index(here), route.index(target)
        fwd = (t - i) % n
        if fwd <= n - fwd:
            return route[(i + 1) % n]
        return route[(i - 1) % n]

    def _move(self):
        # 所有换点入口的最后闸门：少于 3 次、次数未知且没有探尽回执时一律禁走。
        if not self._exploration_done():
            loc = self._loc[1] if self._loc else "未知"
            n = self._explores if self._explores is not None else "未知"
            self.log("地点%s 探索次数 %s/3，且未收到探尽回执，禁止换点" % (loc, n), "warn")
            return
        rs = self.realm_state()
        cur = self._loc[1] if self._loc else None
        nxt, at_end = self._route_neighbor(cur)
        if at_end:
            # 到路线端点：查今日秘境，全部⭐才离开；否则折返继续走，
            # 让中途没探满的点在回程补上（2026-12-04 用户确认）。
            self._phase = "核查探索进度"
            b = self.send_wait("今日秘境#%s" % self.current_realm(),
                               accept=_accept_today, allow_stale=True)
            if b and "当前不在该界" in b:
                self.log("今日秘境显示不在 %s，等待界域校正" % self.current_realm(), "warn")
                return
            if b and _today_all_done(b, self._explore_limit()):
                self.log("%s 全部探索完成（全⭐），离开切换界域" % self.current_realm(), "win")
                self._leave_realm()
                return
            # 2026-12-19 用户：不回退，走完整条路径——到 4 号后回到 1 号继续正向走。
            if nxt is None:
                return
            self.log("路线走完一轮，从 #%02d 继续（不回退）" % nxt)
        if nxt is None:
            # 当前点不在路线里：只能回退到按地图选点的旧逻辑
            self._phase = "查看地图"
            b = self.send_wait("秘境地图", timeout=35, accept=_accept_map, allow_stale=True)
            if not b:
                self.log("地图回复未等到，下一轮重试", "warn")
                return
            parsed = parse_map(b)
            self.log("地图已收到，解析出可到达：%s" % (parsed or "空"))
            cur = self._loc[1] if self._loc else None
            if cur:
                edges = rs["edges"].setdefault(cur, [])
                for num, _, _ in parsed:
                    if num not in edges:
                        edges.append(num)
            nxt = self._choose_next(b, rs)
            if nxt is None:
                if parsed:
                    self._leave_realm()
                else:
                    self.log("地图没读到可去地点（完整）：%s" % b, "warn")
                return
        # 同一目标连续多次没成行（机器人吞指令/拒绝），放弃路线改看地图
        if nxt == self._travel_target:
            self._travel_tries += 1
        else:
            self._travel_target = nxt
            self._travel_tries = 0
        if self._travel_tries >= 3:
            self.log("前往#%d 连续 %d 次未成行，路线降级为地图选点" % (nxt, self._travel_tries), "warn")
            # 降级从下一轮看地图开始；本轮仍要发送，计数清零避免进程内永久自锁。
            self._route_degraded = True
            self._travel_tries = 0
            self._travel_target = None
        self._sleep(3)  # 机器人刚发完上一条回复，缓一下再发，避免下一条指令被吞
        self._phase = "前往 #%d" % nxt
        b = self.send_wait("前往#%02d" % nxt, accept=_accept_travel)
        if b:
            self._travel_tries = 0
        # 赶路一般要 3~6 分钟，路上查状态只会刷屏；按预计到达时间睡过去再回来。
        # 2026-11-23：这段空等用来插一轮世界boss（只置标志，走调度器后台线程，
        # 与秘境共用发送锁串行；若 boss 正在跑则去重跳过，不会并发两轮）。
        scheduler.request_worldboss_from_mission("秘境前往#%02d 赶路" % nxt)
        secs = parse_travel_secs(b) if b else None
        self._sleep(secs + 15 if secs else 300)

    def _choose_next(self, b, rs):
        neigh = parse_map(b)
        if not neigh:
            return None
        counts = rs["counts"]
        limit = self._explore_limit()
        fresh = [(n, d) for n, _, d in neigh if counts.get(n, 0) < limit]
        if fresh:
            fresh.sort(key=lambda t: t[1])
            return fresh[0][0]
        path = self._bfs(rs, self._loc[1]) if self._loc else None
        if path:
            return path[0]
        vis = rs["visited"]
        n, _, d = min(neigh, key=lambda t: (vis.get(t[0], 0), t[2]))
        if vis.get(n, 0) >= 4:
            return None
        return n

    def _bfs(self, rs, start):
        edges, counts = rs["edges"], rs["counts"]
        q = deque([start])
        parent = {start: None}
        goal = None
        while q:
            node = q.popleft()
            if counts.get(node, 0) < self._explore_limit() and node != start:
                goal = node
                break
            for nb in edges.get(node, []):
                if nb not in parent:
                    parent[nb] = node
                    q.append(nb)
        if goal is None:
            return None
        path = []
        while goal != start:
            path.append(goal)
            goal = parent[goal]
        return path[::-1]

    def _sync_location(self, loc, n):
        rs = self.realm_state()
        num = loc[1]
        rs["counts"][num] = n
        if rs.get("last_loc") != num:
            rs["visited"][num] = rs["visited"].get(num, 0) + 1
            rs["last_loc"] = num
            rs["hall_missing_loc"] = None  # 换地点后传送阵状态未知，重新允许进阵
        self._loc = loc
        self._explores = n

    def _detect_realm(self):
        b = self.send_wait("秘境", accept=_accept_status)
        b = self._complete_status(b) if b else b
        r = parse_realm(b) if b else None
        if r:
            self.log("探测到实际界域：%s" % r)
        return r

    def _switch_realm(self, name, reason):
        """校正界域：重置该界域计数，等下一轮 _seed_counts 重读今日秘境。"""
        idx = self.realm_order.index(name)
        if idx == self.data["realm_index"]:
            return False
        self.data["realm_index"] = idx
        rs = self.realm_state(name)
        rs["counts"] = {}
        rs["exhausted"] = {}
        rs["seeded"] = False
        self._save()
        self.log("界域校正 → %s（%s）" % (name, reason), "warn")
        return True

    def _seed_counts(self):
        rs = self.realm_state()
        today = datetime.now().strftime("%Y-%m-%d")
        # 今日秘境是每日记录：跨天必须重读，否则 counts/exhausted 还是昨天的
        if rs.get("seeded") and rs.get("seed_date") == today:
            return
        new_day = bool(rs.get("seed_date")) and rs.get("seed_date") != today
        name = self.current_realm()
        b = self.send_wait("今日秘境#%s" % name, accept=_accept_today,
                           allow_stale=True)
        if (b and any(k in b for k in REALM_UNAVAILABLE)
                and len(parse_today(b)) < 18):
            # 完整 20 点列表是真实探索记录，页脚说明里的「仅可进入一次」不算拒绝
            # 今天这个界已进过 / 已离开：游戏不会再给本界记录。
            # 只试一次状态查询校正到实际所在界；校不出来就记台账换界，
            # 绝不再「下轮重试」——22:34~22:41 每 40 秒刷一轮「秘境」就是这个死循环
            self._realm_fail_streak += 1
            self.log("今日秘境显示不在 %s（失败 %d/%d），探测实际界域" %
                     (name, self._realm_fail_streak, self.max_realm_fail), "warn")
            actual = self._detect_realm()
            if actual and actual != name and actual in self.realm_order:
                self._realm_fail_streak = 0
                self._switch_realm(actual, "今日秘境显示不在 %s" % name)
                return
            self.log("未探测到可校正的界域", "warn")
            if self._realm_fail_streak >= 2:
                self._mark_unavailable(name, "今日秘境显示不在该界且状态探测不到界域")
                self._advance_realm("跳过今日不可再进的界域")
            return
        if not b:
            # 回复读不到时不能 seeded=True（否则下一轮 _step 又发一条「秘境」）
            self._realm_fail_streak += 1
            self.log("今日秘境%s 回复读不到（失败 %d/%d），本轮停手" %
                     (name, self._realm_fail_streak, self.max_realm_fail), "warn")
            return
        counts = parse_today(b)
        if new_day:
            rs["counts"] = dict(counts)   # 新的一天以今日秘境为准，丢掉昨天的
            rs["exhausted"] = {}
        else:
            rs["counts"].update(counts)
        rs["seeded"] = True
        rs["seed_date"] = today
        self._realm_fail_streak = 0
        prog = today_progress(b, self._explore_limit())
        if _today_all_done(b, self._explore_limit()):
            streak = self.data.get("entry_leave_streak", 0) + 1
            self.data["entry_leave_streak"] = streak
            self._save()
            self.log("%s 探索分布：%s（全部⭐，%s）"
                     % (name, counts, self._progress_desc(prog)))
            if streak >= len(self.realm_order):
                self._finished = True
                self._finished_reason = "realms"
                self.log("所有界域连续 %d 次全⭐，探索完成，任务结束" % streak, "win")
                return
            self.log("离开切换下一界域（连续 %d 次全⭐）" % streak, "win")
            self._leave_realm()
            return
        self.data["entry_leave_streak"] = 0
        self._save()
        self.log("%s 探索分布：%s（%s）"
                 % (name, counts or "未读到", self._progress_desc(prog)))

    def _read_bag_pass(self):
        """发「背包#秘境」读持有量；读不到再读一次，仍读不到返回 None（调用方必须停手）。"""
        self._phase = "查背包通行令"
        for attempt in range(2):
            bag = self.send_wait(self.bag_check_command, timeout=20, accept=_accept_bag)
            has = parse_bag_pass(bag)
            if has is not None:
                return has
            if attempt == 0:
                self.log("背包回复读不到，5 秒后再读一次", "warn")
                self._sleep(5)
        return None

    def _enter_realm(self):
        """「你当前不在秘境中」：先查背包，有通行令就直接用；缺了才买 1 张。

        用户 2026-11-21：通行令只留一个，买过 2 张还在买就是没查背包、
        且把同时段「个人西行履历」错当成买令回复。所以：
        1) 买前必发 bag_check_command（背包#秘境），有令就跳过购买；
        2) 背包回复读不出 / 买令回复不像「购买成功」一律停手，绝不猜、绝不重试；
        3) pass_daily_max 只作异常兜底，正常由背包持有量控制。
        用户 2026-11-22：背包里没有令（回「金币商店购买【秘境通行令】（1000万）」）
        → 直接发 金币购买#33 买 1 张，再进入今天还没进过的界。
        进入成功会清空该界探索记录，重置计数重新播种。
        """
        # 今日界域台账：全进过就停机，当前界进不去就换下一个没进过的界，
        # 不再对着同一个界反复查背包/买令/进入（22:35 死循环）
        if self._all_realms_done():
            self._stop_all_realms_done()
            return
        # 2026-11-25：当前界「今天已进过」或「进不去」都不能再重进。
        # 旧代码只看 blocked，若这一界只记在 entered（如探索完离开、或启动时
        # 已在该界），就会反复「进入秘境#当前界」被游戏以「每天一次」拒绝，
        # 白耗通行令并卡住整个秘境任务（10:38~10:41 神界卡死）。
        taken = set(self.today_realms()["entered"]) | set(self.today_realms()["blocked"])
        if self.current_realm() in taken:
            if not self._advance_realm("当前界今日已进过，改试下一界"):
                return
        self._pass_retry = True
        # 今日买令台账：即便本轮不买也先建好，控制台能看到「今日已买 0 张」
        day = time.strftime("%Y-%m-%d")
        if (self.data.get("pass_bought") or {}).get("day") != day:
            self.data["pass_bought"] = {"day": day, "count": 0}
            self._save()

        if self.bag_check_command:
            has = self._read_bag_pass()
            if has is None:
                # 读不到背包 → 不买（防重复扣金币），绝不猜「有令」；
                # 回退模式停机、自愈模式继续尝试。
                self._pass_fail("背包回复读不到")
                return
            if has > 0:
                self.log("背包已有秘境通行令 ×%d，本次不买，直接消耗进秘境" % has)
                self._sleep(2)
                self._enter_with_pass()
                return
            self.log("背包里没有秘境通行令，补买 1 张（缺了才买）")

        if not self._buy_pass_once():
            return
        self._sleep(3)
        self._enter_with_pass()

    def _pass_fail(self, msg):
        """买令/背包读不出时的统一处理：绝不重复买（正确性），回退模式停机、自愈模式只记日志。

        用户 2026-11-23 要求异常不停机，但「读不到就不买」是防重复扣金币的
        正确性判断，任何模式都保留；区别只在失败后是否把任务置于出错停机态。
        """
        if self.no_halt_recovery:
            self.log(msg + "；本轮不买（防重复扣金币），继续尝试其它动作", "warn")
            self._phase = "自愈中（买令受阻）"
        else:
            self._error = msg
            self._phase = "出错"
            self.log(msg, "error")

    def _buy_pass_once(self):
        """发 buy_pass_command 买 1 张通行令；成功 True，其余一律停手 False。

        买令是最容易重复扣金币的地方：读不到回复 / 回复不像成功一律停，
        绝不重试（2026-11-21 一次买 2 张的教训）。
        次数不设上限（pass_daily_max=0）：买不买全由背包持有量决定；
        仅当显式配了 pass_daily_max>0 才按日上限封顶（可回退）。
        """
        day = time.strftime("%Y-%m-%d")
        used = self.data.get("pass_bought") or {}
        if used.get("day") != day:
            used = self.data["pass_bought"] = {"day": day, "count": 0}
        if self.pass_daily_max > 0 and int(used.get("count") or 0) >= self.pass_daily_max:
            self._pass_fail("今日已买 %d 张通行令（达上限 %d）" % (
                used["count"], self.pass_daily_max))
            return False
        self._phase = "购买通行令"
        b = self.send_wait(self.buy_pass_command, accept=_accept_buy_pass)
        if not b:
            self._pass_fail("买通行令回复读不到")
            return False
        if any(k in b for k in ("不足", "没有", "失败", "无法")):
            self._pass_fail("买通行令失败：%s" % b[:80])
            return False
        if not any(k in b for k in ("购买成功", "通行令")):
            self._pass_fail("买令回复不像购买成功：%s" % b[:80])
            return False
        used["count"] = int(used.get("count") or 0) + 1
        self._save()
        # 金币商店购买台账：秘境通行令 1000 万/张（指令默认 金币购买#33）。
        scheduler.record_ledger(self.cfg, "goldshop", event="buy", item="秘境通行令",
                                qty=1, gold=10000000, cmd=self.buy_pass_command)
        if self.pass_daily_max > 0:
            self.log("已购买通行令（今日 %d/%d）：%s" % (
                used["count"], self.pass_daily_max, b[:60]))
        else:
            self.log("已购买通行令（今日第 %d 张，不限次数）：%s" % (used["count"], b[:60]))
        return True

    def _send_enter(self):
        """发「进入秘境#X」；回「请先骑乘坐骑」就骑一次再重发。"""
        b = self.send_wait("进入秘境#%s" % self.enter_name(), accept=_accept_enter)
        if b and "坐骑" in b:
            self.send_wait("骑乘#1")
            self._sleep(3)
            b = self.send_wait("进入秘境#%s" % self.enter_name(), accept=_accept_enter)
        return b

    def _retry_enter_after_buy(self, name, reply):
        """进入失败但回复在说「缺通行令」→ 补买 1 张再进一次。

        用户 2026-11-22：背包判断出错（把 1000万 当 1000 张）时直接进不去，
        旧逻辑一路停机把整个秘境任务拖死。这里只在回复明确指向缺令时补买，
        且每轮最多补一次；今日已进过（REALM_UNAVAILABLE）绝不买，避免白扣金币。
        """
        if not self._pass_retry or not is_pass_short(reply):
            return False
        self._pass_retry = False
        self.log("%s 提示缺通行令（%s），先查背包再决定是否补买" %
                 (name, (reply or "")[:40]), "warn")
        # 补买前必查背包：缺令回复可能是上一条指令串台，背包里其实还有令，
        # 直接买就会白扣 1000 万金币（用户 2026-11-21「绝不重复买」红线）。
        if self.bag_check_command:
            has = self._read_bag_pass()
            if has is None:
                self._pass_fail("补买前查背包读不到")
                return True
            if has > 0:
                self.log("背包已有秘境通行令 ×%d，缺令回复判为串台，本次不买直接重进" % has)
                self._sleep(2)
                self._enter_with_pass()
                return True
        if not self._buy_pass_once():
            return True
        self._sleep(3)
        self._enter_with_pass()
        return True

    def _enter_fail(self, name, why, reply):
        """进入失败：累计 streak + 记不可进台账（保留正确性）；回退模式停机、自愈模式继续。"""
        self._realm_fail_streak += 1
        msg = ("进入 %s 失败（%s）：%s" % (name, why, (reply or "")[:60]))
        if self.no_halt_recovery:
            self.log(msg + "；累计失败，继续尝试其它动作（不停机）", "warn")
        else:
            self._error = msg + "；已停止重进，避免刷屏/重复耗令"
            self._phase = "出错"
            self.log(self._error, "error")
        # 只有明确的今日拒绝词才把该界记入今日 blocked；状态页 / 串台回复
        # 只走自愈重试，不污染今日界域台账——否则「没做完」会被凑齐 6 界、
        # 误报成「今日全部做完」（2026-12-16 神界/巫界事故）。
        if not _is_role_status_page(reply) and \
                any(k in (reply or "") for k in REALM_DAILY_REFUSED):
            self._mark_unavailable(name, why)

    def _enter_with_pass(self):
        """手里有令（背包里已有的或刚买到的）→ 进当前界；坐骑提示只补一次。

        必须拿到「确认进入成功」的回复才记账、才继续探索。游戏每界每天只能进一次，
        当日已进过的界会回「今日已进/不可再进」，旧逻辑把它当成功就陷入
        「进入 → 今日秘境不在该界 → 探测 → 再进入」的无限刷屏。
        """
        name = self.current_realm()
        self._phase = "进入 %s" % name
        b2 = self._send_enter()
        ok, why = classify_enter_reply(b2)
        if not ok:
            # 回复在说「缺通行令」→ 补买 1 张再进一次（每轮最多一次）
            if self._retry_enter_after_buy(name, b2):
                return
            self._enter_fail(name, why, b2)
            return
        rs = self.realm_state()
        rs["counts"] = {}
        rs["exhausted"] = {}
        rs["seeded"] = False
        self._realm_fail_streak = 0
        self._mark_entered(name)
        self.log("已重新进入 %s，恢复探索（今日已进入：%s）" %
                 (name, "、".join(self.today_realms()["entered"])))

    def _leave_realm(self):
        """探索完成：离开 → 进入下一个今天还没进过的界（用户 2026-11-21）。

        台账保证不会绕回今天已进过的界重复进；进入回复没确认成功就停机，
        不再发「今日秘境/秘境/进入秘境」循环试探。
        """
        self._phase = "离开秘境"
        left = self.current_realm()
        # 2026-11-25 用户：每界每天只能进一次，离开后当天不能再进。
        # 能走到「离开」说明这一界今天确实进过（哪怕是启动时就已经在里面、
        # 没走过「进入确认」）。必须在发「离开秘境」之前就把 left 记进
        # entered：否则像 10:37 那样离开动作发完就被停止/中断，台账仍是空的，
        # 定时重启后 _enter_realm 以为这界没进过 → 反复「进入秘境#神界」被游戏
        # 拒绝、白耗通行令（10:38~10:41 通行令 103→102）。
        self._mark_entered(left)
        self.send_wait("离开秘境")
        self._sleep(3)
        # 用户 2026-11-23：界探索完用「今日秘境收益」看今天赚了多少（附加查询，
        # 读不到只 warn，不影响后面查阵法/进下一界）
        self._read_gain("离开%s" % left)
        # 用户 2026-11-22：这个界探索完了 → 先查升级阵法缺哪个秘境的材料，
        # 后面的 _advance_realm 就会优先去点名的界
        self._check_zhenfa("realm:%s" % left)
        if not self._advance_realm("探索完成，离开切换下一界域"):
            return
        name = self.current_realm()
        self._phase = "进入 %s" % name
        self._pass_retry = True
        b = self._send_enter()
        ok, why = classify_enter_reply(b)
        if not ok:
            if self._retry_enter_after_buy(name, b):
                return
            self._enter_fail(name, why, b)
            return
        self._realm_fail_streak = 0
        self._mark_entered(name)
        self._seed_counts()
